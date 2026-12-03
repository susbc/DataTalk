"""
权值初始化与重平衡模块
管理 Neo4j CONNECTS 关系的权重分配
"""
from typing import Any, Dict, List

from loguru import logger
from neo4j.exceptions import Neo4jError

from core.metadata.snapshot import canonical_json, sha256_text
from core.observability.instrumentation import measure_join_learning

JOIN_LEARNING_VERSION = "1.0"


def normalize_relationships(neo4j_client) -> int:
    """
    规范化所有 CONNECTS 关系的权重
    对同一对表 (from_table -> to_table) 之间的多条关系，平分权重

    例：A->B 有 3 条关系，每条 weight = 1/3

    Returns:
        int: 更新的关系数量
    """
    # 1. 查询所有 CONNECTS 关系（含 database_id，分组按库隔离）
    result = neo4j_client.execute_query("""
        MATCH (from:Table)-[r:CONNECTS]->(to:Table)
        RETURN from.database_id as from_db_id, from.name as from_table,
               to.database_id as to_db_id, to.name as to_table,
               r.from_column as from_column, r.to_column as to_column,
               r.weight as current_weight, r.occurrence_count as occurrence_count,
               r.source as source, id(r) as rel_id
    """)

    if not result:
        logger.info("没有需要规范化的 CONNECTS 关系")
        return 0

    # 2. 按 (源库, 源表, 目标库, 目标表) 分组
    table_pairs: Dict[tuple, List[Dict]] = {}
    for row in result:
        key = (row.get('from_db_id'), row['from_table'], row.get('to_db_id'), row['to_table'])
        if key not in table_pairs:
            table_pairs[key] = []
        table_pairs[key].append(row)

    # 3. 对每组平分权重
    updated_count = 0
    for (from_db_id, from_table, to_db_id, to_table), rels in table_pairs.items():
        n = len(rels)
        if n == 0:
            continue
        weight = 1.0 / n
        for rel in rels:
            neo4j_client._execute_write(
                """
                MATCH ()-[r:CONNECTS]->()
                WHERE id(r) = $rel_id
                SET r.weight = $weight
                """,
                {"rel_id": rel['rel_id'], "weight": weight}
            )
            updated_count += 1

    logger.info(f"权值规范化完成：{updated_count} 条关系已更新，共 {len(table_pairs)} 个表对")
    return updated_count


def _apply_history_joins(history_joins: List[Dict], neo4j_client,
                         eta: float = 0.1) -> Dict[str, int]:
    """原权重算法；调用方负责提供事务适配器与批次幂等。"""
    stats = {"updated": 0, "created": 0, "unchanged": 0}

    for join_info in history_joins:
        from_table = join_info.get("left_table", "")
        to_table = join_info.get("right_table", "")
        from_column = join_info.get("from_column", "")
        to_column = join_info.get("to_column", "")
        join_type = join_info.get("join_type", "LEFT JOIN")

        if not (from_table and to_table and from_column and to_column):
            continue

        # 历史 JOIN 不携带数据库信息：每端确定性匹配唯一一张同名表
        #（database_id 最小者），避免跨库串挂或一对多扩散
        pick_from = neo4j_client.execute_query(
            """
            MATCH (from:Table {name: $from_table})
            RETURN from.database_id as database_id
            ORDER BY from.database_id
            LIMIT 1
            """,
            {"from_table": from_table}
        )
        pick_to = neo4j_client.execute_query(
            """
            MATCH (to:Table {name: $to_table})
            RETURN to.database_id as database_id
            ORDER BY to.database_id
            LIMIT 1
            """,
            {"to_table": to_table}
        )
        from_db_id = pick_from[0]["database_id"] if pick_from else None
        to_db_id = pick_to[0]["database_id"] if pick_to else None

        # 检查该关系是否已存在
        existing = neo4j_client.execute_query(
            """
            MATCH (from:Table {name: $from_table})-[r:CONNECTS {
                from_column: $from_column, to_column: $to_column
            }]->(to:Table {name: $to_table})
            WHERE ($from_db_id IS NULL OR from.database_id = $from_db_id)
              AND ($to_db_id IS NULL OR to.database_id = $to_db_id)
            RETURN r.weight as weight, r.occurrence_count as occurrence_count,
                   r.join_type as join_type
            ORDER BY from.database_id, to.database_id
            LIMIT 1
            """,
            {
                "from_table": from_table,
                "to_table": to_table,
                "from_column": from_column,
                "to_column": to_column,
                "from_db_id": from_db_id,
                "to_db_id": to_db_id,
            }
        )

        if existing and len(existing) > 0:
            # 关系已存在：平滑增加权重
            old_weight = existing[0].get("weight", 1.0)
            old_count = existing[0].get("occurrence_count", 1)
            new_weight = old_weight * (1 - eta) + eta
            new_count = old_count + 1

            neo4j_client._execute_write(
                """
                MATCH (from:Table {name: $from_table})-[r:CONNECTS {
                    from_column: $from_column, to_column: $to_column
                }]->(to:Table {name: $to_table})
                WHERE ($from_db_id IS NULL OR from.database_id = $from_db_id)
                  AND ($to_db_id IS NULL OR to.database_id = $to_db_id)
                SET r.weight = $new_weight,
                    r.occurrence_count = $new_count,
                    r.source = 'history_extracted',
                    r.updated_at = datetime()
                """,
                {
                    "from_table": from_table,
                    "to_table": to_table,
                    "from_column": from_column,
                    "to_column": to_column,
                    "from_db_id": from_db_id,
                    "to_db_id": to_db_id,
                    "new_weight": min(new_weight, 1.0),
                    "new_count": new_count
                }
            )
            stats["updated"] += 1
            logger.debug(f"更新关系权重: {from_table}.{from_column} -> {to_table}.{to_column}, "
                        f"{old_weight:.3f} -> {new_weight:.3f}")
        else:
            # 新关系：获取当前表对的关系数
            pair_count_result = neo4j_client.execute_query(
                """
                MATCH (f:Table {name: $from_table})-[:CONNECTS]->(:Table {name: $to_table})
                WHERE ($from_db_id IS NULL OR f.database_id = $from_db_id)
                RETURN count(*) as count
                """,
                {"from_table": from_table, "to_table": to_table, "from_db_id": from_db_id}
            )
            existing_count = pair_count_result[0]["count"] if pair_count_result else 0
            new_weight = 1.0 / (existing_count + 1)

            # 收缩已有关系的权重
            if existing_count > 0:
                neo4j_client._execute_write(
                    """
                    MATCH (from:Table {name: $from_table})-[r:CONNECTS]->(to:Table {name: $to_table})
                    WHERE ($from_db_id IS NULL OR from.database_id = $from_db_id)
                      AND ($to_db_id IS NULL OR to.database_id = $to_db_id)
                    SET r.weight = r.weight * (1 - $new_weight)
                    """,
                    {"from_table": from_table, "to_table": to_table,
                     "from_db_id": from_db_id, "to_db_id": to_db_id,
                     "new_weight": new_weight}
                )

            # 创建新关系（端点按确定性选择的数据库限定）
            neo4j_client._execute_write(
                """
                MATCH (from:Table {name: $from_table, database_id: $from_db_id})
                MATCH (to:Table {name: $to_table, database_id: $to_db_id})
                MERGE (from)-[r:CONNECTS {
                    from_column: $from_column, to_column: $to_column
                }]->(to)
                SET r.relationship_type = 'foreign_key',
                    r.join_type = $join_type,
                    r.weight = $new_weight,
                    r.occurrence_count = 1,
                    r.source = 'history_extracted',
                    r.updated_at = datetime()
                """,
                {
                    "from_table": from_table,
                    "to_table": to_table,
                    "from_db_id": from_db_id,
                    "to_db_id": to_db_id,
                    "from_column": from_column,
                    "to_column": to_column,
                    "join_type": join_type,
                    "new_weight": new_weight
                }
            )
            stats["created"] += 1
            logger.info(f"创建新关系: {from_table}.{from_column} -> {to_table}.{to_column}, "
                       f"weight={new_weight:.3f}")

    logger.info(f"权重重平衡完成：{stats}")
    return stats


class _TransactionClient:
    """让原算法在同一个 Neo4j 事务内读写，禁止逃逸到独立连接。"""

    def __init__(self, tx):
        self.tx = tx

    def execute_query(self, query: str, parameters: Dict | None = None,
                      raise_on_error: bool = True) -> List[Dict]:
        result = self.tx.run(query, parameters or {})
        return [record.data() for record in result]

    def _execute_write(self, query: str, parameters: Dict | None = None) -> List[Dict]:
        return self.execute_query(query, parameters)


def build_join_learning_event(
    history_joins: List[Dict], *, source_sql_id: str | None = None,
    sql_sha256: str | None = None, event_id: str | None = None,
) -> Dict[str, Any]:
    """以来源 SQL 身份幂等；JOIN Hash 只作内容审计，不承担自动去重身份。

    自动学习必须同时提供 source_sql_id 与完整 SQL SHA-256。显式 event_id
    由调用方承担去重边界；缺少稳定来源时不再从 JOIN 内容合成事件 ID。
    """
    normalized = sorted(
        ({
            "left_table": join.get("left_table", ""),
            "right_table": join.get("right_table", ""),
            "from_column": join.get("from_column", ""),
            "to_column": join.get("to_column", ""),
            "join_type": join.get("join_type", "LEFT JOIN"),
            "join_condition": join.get("join_condition"),
            "extra_condition": join.get("extra_condition"),
        } for join in history_joins),
        key=canonical_json,
    )
    join_hash = sha256_text(canonical_json(normalized))
    if event_id is None and (source_sql_id is None or sql_sha256 is None):
        raise ValueError("自动历史学习必须同时提供 source_sql_id 和完整 SQL 的 sql_sha256")
    if source_sql_id is not None and (
        not isinstance(source_sql_id, str) or not source_sql_id or len(source_sql_id) > 191
    ):
        raise ValueError("source_sql_id 必须是 1～191 字符的字符串")
    if sql_sha256 is not None and (
        not isinstance(sql_sha256, str) or len(sql_sha256) != 64
        or any(char not in "0123456789abcdef" for char in sql_sha256)
    ):
        raise ValueError("sql_sha256 必须是完整 SQL 的小写 SHA-256")
    resolved_event_id = event_id or sha256_text(canonical_json({
        "source_sql_id": source_sql_id, "sql_sha256": sql_sha256,
        "join_learning_version": JOIN_LEARNING_VERSION,
    }))
    if (not isinstance(resolved_event_id, str) or len(resolved_event_id) != 64
            or any(char not in "0123456789abcdef" for char in resolved_event_id)):
        raise ValueError("event_id 必须是小写 SHA-256")
    source_id = source_sql_id or f"explicit_event:{resolved_event_id}"
    # 显式 event_id 且未提供 SQL Hash 时，join_hash 仅是内容审计字段，不参与事件身份。
    content_hash = sql_sha256 or join_hash
    return {
        "event_id": resolved_event_id, "source_sql_id": source_id,
        "sql_sha256": content_hash, "join_content_hash": join_hash,
        "join_learning_version": JOIN_LEARNING_VERSION, "join_count": len(normalized),
        "identity_basis": (
            "source_sql_id+sql_sha256+algorithm_version"
            if event_id is None else "explicit_event_id"
        ),
    }


def _duplicate_stats(event_id: str) -> Dict[str, Any]:
    return {"updated": 0, "created": 0, "unchanged": 0, "duplicate": 1, "event_id": event_id}


@measure_join_learning
def rebalance_with_history(
    history_joins: List[Dict], neo4j_client, eta: float = 0.1, *,
    source_sql_id: str | None = None, sql_sha256: str | None = None,
    event_id: str | None = None,
) -> Dict[str, Any]:
    """以稳定事件 ID 幂等学习历史 JOIN；保留原手动触发及权重算法。

    批次标记和全部关系更新在一个事务内提交。重复批次不读取旧权重后再次
    计算，而是直接返回 duplicate，occurrence_count 保持不变。
    """
    if not 0 <= eta <= 1:
        raise ValueError("eta 必须位于 0～1")
    event = build_join_learning_event(
        history_joins, source_sql_id=source_sql_id, sql_sha256=sql_sha256, event_id=event_id,
    )

    def learn(tx):
        existing = [record.data() for record in tx.run(
            "MATCH (b:JoinLearningBatch {event_id:$event_id}) RETURN b.event_id AS event_id",
            {"event_id": event["event_id"]},
        )]
        if existing:
            return _duplicate_stats(event["event_id"])
        tx.run("""
            CREATE (b:JoinLearningBatch) SET b.event_id=$event_id,
                b.source_sql_id=$source_sql_id, b.sql_sha256=$sql_sha256,
                b.join_content_hash=$join_content_hash,
                b.join_learning_version=$join_learning_version,
                b.join_count=$join_count, b.identity_basis=$identity_basis,
                b.eta=$eta, b.batch_state='processing', b.created_at=datetime()
        """, {**event, "eta": eta}).consume()
        stats = _apply_history_joins(history_joins, _TransactionClient(tx), eta)
        tx.run("""
            MATCH (b:JoinLearningBatch {event_id:$event_id})
            SET b.batch_state='completed', b.updated_count=$updated,
                b.created_count=$created, b.unchanged_count=$unchanged,
                b.completed_at=datetime()
        """, {"event_id": event["event_id"], **stats}).consume()
        logger.info(
            "JOIN 学习批次完成：event_id={} updated={} created={}",
            event["event_id"], stats["updated"], stats["created"],
        )
        return {**stats, "duplicate": 0, "event_id": event["event_id"]}

    try:
        return neo4j_client.execute_write_transaction(learn)
    except Neo4jError as exc:
        # 并发创建由唯一约束串行化；失败方只在获胜批次已提交后返回 duplicate。
        if "ConstraintValidation" not in (exc.code or ""):
            raise
        existing = neo4j_client.execute_query(
            "MATCH (b:JoinLearningBatch {event_id:$event_id}) RETURN b.event_id AS event_id",
            {"event_id": event["event_id"]}, raise_on_error=True,
        )
        if existing:
            return _duplicate_stats(event["event_id"])
        raise
