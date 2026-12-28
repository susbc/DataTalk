"""统一元数据访问服务。

查询策略：
1. 实际数据库支持元数据查询时，优先查询实际数据库（LiveDB）。
2. Neo4j 负责表、字段、血缘和关联关系的图谱检索。
3. 未指定目标时可回退到 SQLite 元数据缓存。
4. 对每种来源标记 source、更新时间和完整性。
5. 如果元数据不完整，明确告诉用户；查询失败不能伪装成查询结果。

安全约束：
- 仅执行只读元数据查询，不执行业务 SQL。
- 禁止 DELETE/UPDATE/INSERT/DROP/ALTER 等写操作。
"""
from __future__ import annotations

from typing import Any, List, Optional

from loguru import logger

from core.live_db import parse_live_target
from core.knowledge.visibility import ACTIVE_JOIN, JOIN_KEY_TYPES, usable_join
from core.observability.instrumentation import measure_metadata_methods

from .models import (
    ColumnInfo,
    DatabaseInfo,
    GraphStats,
    LineageInfo,
    MetadataQueryResult,
    MetadataSource,
    RelationInfo,
    TableInfo,
    TableSchema,
    now_source,
)


def _graph_comment(row: dict) -> str | None:
    """与图谱检索、生成提示保持相同优先级；空白说明不能挡住补充的注释。"""
    for key in ("description", "comment"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


class MetadataServiceError(RuntimeError):
    """元数据查询失败。"""


@measure_metadata_methods(
    "list_databases", "list_tables", "get_table_schema", "search_tables", "search_columns",
    "get_table_relations", "get_table_lineage", "get_graph_statistics",
)
class MetadataService:
    """统一元数据服务。

    显式活体库目标只读取对应连接，指定知识库只读取该库在 Neo4j 中的元数据。
    """

    def __init__(
        self,
        *,
        neo4j_client: Any = None,
        db_client: Any = None,
        live_manager: Any = None,
        live_config_provider: Any = None,
    ):
        self.neo4j_client = neo4j_client
        self.db_client = db_client
        self.live_manager = live_manager
        # 可选：根据 database_connection_id 返回连接配置的回调
        self.live_config_provider = live_config_provider

    # ==================== 公共接口 ====================

    def list_databases(self) -> MetadataQueryResult:
        """列出数据库（知识库）。

        优先 Neo4j，因为当前 UI 的数据库选择即来自 Neo4j Database 节点。
        """
        if self._neo4j_available():
            try:
                rows = self.neo4j_client.execute_query(
                    """
                    MATCH (d:Database)
                    RETURN coalesce(d.database_id, d.id) AS database_id, d.name AS name,
                           d.db_type AS db_type, d.description AS description
                    ORDER BY d.name, database_id
                    """,
                    raise_on_error=True,
                )
                databases = [
                    DatabaseInfo(
                        database_id=str(row["database_id"]),
                        name=row.get("name") or "",
                        db_type=row.get("db_type"),
                        description=row.get("description"),
                        source_info=now_source(MetadataSource.NEO4J, is_complete=True),
                    )
                    for row in rows or []
                ]
                return MetadataQueryResult(
                    data=databases,
                    source_info=now_source(MetadataSource.NEO4J, is_complete=True),
                    message=f"Neo4j 知识图谱中共有 {len(databases)} 个数据库",
                )
            except Exception as exc:
                logger.warning("Neo4j 数据库列表查询失败 ({})", type(exc).__name__)

        return MetadataQueryResult(
            data=[],
            source_info=now_source(
                MetadataSource.UNKNOWN,
                is_complete=False,
                note="无可用元数据来源",
            ),
            message="当前无法获取数据库列表，请检查 Neo4j 或数据库连接",
        )

    def list_tables(
        self, database_id: Optional[str] = None, *, tenant_id: str | None = None,
    ) -> MetadataQueryResult:
        """列出表。

        显式活体库目标使用真实连接，图谱目标只使用 Neo4j。
        必须明确区分「实际数据库表」与「图谱已导入表」。
        """
        # 1. 尝试真实数据库
        live_result = self._try_live_list_tables(database_id, tenant_id=tenant_id)
        if live_result is not None:
            return live_result

        # 2. Neo4j
        if self._neo4j_available():
            try:
                if database_id is not None:
                    rows = self.neo4j_client.execute_query(
                        """
                        MATCH (d:Database)-[:HAS_TABLE|CONTAINS]->(t:Table)
                        WHERE coalesce(d.database_id, d.id) = $database_id
                          AND NOT coalesce(t.schema_retired, false)
                        WITH DISTINCT t
                        RETURN t.id AS id, t.name AS name, t.comment AS comment,
                               t.description AS description, t.data_grain AS data_grain,
                               t.partition_keys AS partition_keys
                        ORDER BY t.name, t.id
                        """,
                        {"database_id": database_id},
                        raise_on_error=True,
                    )
                else:
                    rows = self.neo4j_client.execute_query(
                        """
                        MATCH (t:Table)
                        WHERE NOT coalesce(t.schema_retired, false)
                        RETURN t.id AS id, t.name AS name, t.comment AS comment,
                               t.description AS description, t.data_grain AS data_grain,
                               t.partition_keys AS partition_keys
                        ORDER BY t.name, t.id
                        """,
                        raise_on_error=True,
                    )
                tables = [
                    TableInfo(
                        table_id=str(row.get("id") or row.get("name")),
                        name=row.get("name") or "",
                        database_id=database_id,
                        comment=_graph_comment(row),
                        data_grain=row.get("data_grain"),
                        partition_keys=list(row.get("partition_keys") or []),
                        source_info=now_source(MetadataSource.NEO4J, is_complete=True),
                    )
                    for row in rows or []
                ]
                return MetadataQueryResult(
                    data=tables,
                    source_info=now_source(
                        MetadataSource.NEO4J,
                        is_complete=True,
                        note="表示 Neo4j 知识图谱中已导入的表，不一定等于实际数据库全部表",
                    ),
                    message=f"Neo4j 知识图谱中已导入 {len(tables)} 张表",
                )
            except Exception as exc:
                logger.warning("Neo4j 表列表查询失败 ({})", type(exc).__name__)

        # 本地缓存没有知识库归属，不能为指定的图谱目标提供兜底数据。
        if database_id is not None:
            return MetadataQueryResult(
                data=[],
                source_info=now_source(MetadataSource.UNKNOWN, is_complete=False),
                message="无法读取所选知识库的表列表",
            )
        return self._sqlite_list_tables()

    def count_tables(self, database_id: Optional[str] = None) -> MetadataQueryResult:
        """统计表数量，明确标注来源与完整性。"""
        result = self.list_tables(database_id)
        count = len(result.data) if isinstance(result.data, list) else None
        return MetadataQueryResult(
            data=count,
            source_info=result.source_info,
            message=f"{result.message}；统计数量：{count}" if result.source_info.is_complete else result.message,
        )

    def get_table_schema(
        self, database_id: Optional[str], table_name: str, *, tenant_id: str | None = None,
    ) -> MetadataQueryResult:
        """获取表结构（表信息 + 字段列表）。"""
        if not table_name:
            raise ValueError("table_name 不能为空")

        # 1. 真实数据库
        live_result = self._try_live_table_schema(database_id, table_name, tenant_id=tenant_id)
        if live_result is not None:
            return live_result

        # 2. Neo4j
        if self._neo4j_available():
            try:
                # 在同一条查询中从选定节点读取列，避免按裸表 ID 再次匹配其他库的表。
                table_rows = self.neo4j_client.execute_query(
                    """
                    MATCH (t:Table {name: $table_name})
                    WHERE NOT coalesce(t.schema_retired, false) AND ($database_id IS NULL OR EXISTS {
                        MATCH (d:Database)-[:HAS_TABLE|CONTAINS]->(t)
                        WHERE coalesce(d.database_id, d.id) = $database_id
                    })
                    WITH t LIMIT 1
                    OPTIONAL MATCH (t)-[:HAS_COLUMN|CONTAINS]->(c:Column)
                    WHERE NOT coalesce(c.schema_retired, false)
                    WITH DISTINCT t, c ORDER BY c.ordinal_position
                    RETURN t.id AS id, t.name AS name, t.comment AS comment,
                           t.description AS description, t.data_grain AS data_grain,
                           t.partition_keys AS partition_keys,
                           collect(c{.id, .name, .data_type, .type, .comment, .description,
                                     .is_primary_key, .is_nullable, .is_partition_key,
                                     .ordinal_position}) AS columns
                    """,
                    {"table_name": table_name, "database_id": database_id},
                    raise_on_error=True,
                )
                if table_rows:
                    row = table_rows[0]
                    table = TableInfo(
                        table_id=str(row.get("id") or table_name),
                        name=row.get("name") or table_name,
                        database_id=database_id,
                        comment=_graph_comment(row),
                        data_grain=row.get("data_grain"),
                        partition_keys=list(row.get("partition_keys") or []),
                        source_info=now_source(MetadataSource.NEO4J, is_complete=True),
                    )
                    columns = self._neo4j_table_columns(row.get("columns") or [])
                    schema = TableSchema(
                        table=table,
                        columns=columns,
                        source_info=now_source(MetadataSource.NEO4J, is_complete=True),
                    )
                    return MetadataQueryResult(
                        data=schema,
                        source_info=schema.source_info,
                        message=f"表 {table_name} 共有 {len(columns)} 个字段（来源：Neo4j 图谱）",
                    )
                if database_id is not None:
                    return MetadataQueryResult(
                        data=None,
                        source_info=now_source(MetadataSource.NEO4J, is_complete=False),
                        message=f"所选知识库中未找到表 {table_name}",
                    )
            except Exception as exc:
                logger.warning("Neo4j 表结构查询失败 ({})", type(exc).__name__)

        if database_id is not None:
            return MetadataQueryResult(
                data=None,
                source_info=now_source(MetadataSource.UNKNOWN, is_complete=False),
                message="无法读取所选知识库的表结构",
            )
        return self._sqlite_table_schema(table_name)

    def search_tables(
        self, keyword: str, database_id: Optional[str] = None, limit: int = 10
    ) -> MetadataQueryResult:
        """按关键词搜索表。"""
        if self._neo4j_available():
            try:
                from core.lineage.queries import LineageQueryRepository

                repo = LineageQueryRepository(self.neo4j_client)
                rows = repo.search_tables([keyword], limit=limit, database_id=database_id)
                tables = [
                    TableInfo(
                        table_id=row["id"],
                        name=row.get("name") or "",
                        database_id=database_id,
                        comment=row.get("comment"),
                        data_grain=row.get("data_grain"),
                        partition_keys=list(row.get("partition_keys") or []),
                        source_info=now_source(MetadataSource.NEO4J, is_complete=False),
                    )
                    for row in rows or []
                ]
                return MetadataQueryResult(
                    data=tables,
                    source_info=now_source(MetadataSource.NEO4J, is_complete=False),
                    message=f"Neo4j 图谱中匹配到 {len(tables)} 张表",
                )
            except Exception as exc:
                logger.warning("Neo4j 表搜索失败 ({})", type(exc).__name__)
        return MetadataQueryResult(
            data=[],
            source_info=now_source(MetadataSource.UNKNOWN, is_complete=False),
            message="表搜索失败或元数据来源不可用",
        )

    def search_columns(
        self, keyword: str, database_id: Optional[str] = None, limit: int = 20,
        *, allowed_tables: list[str] | None = None,
    ) -> MetadataQueryResult:
        """搜索包含指定字段的表。"""
        if isinstance(database_id, str) and database_id.startswith("live:"):
            if allowed_tables is not None:
                raise ValueError("受限表字段搜索不支持活体库")
            return self._search_live_columns(database_id, keyword, limit)
        if self._neo4j_available():
            try:
                params = {"keyword": keyword, "database_id": database_id, "limit": int(limit)}
                table_filter = ""
                if allowed_tables is not None:
                    table_filter = " AND t.name IN $allowed_tables"
                    params["allowed_tables"] = allowed_tables
                rows = self.neo4j_client.execute_query(
                    """
                    MATCH (c:Column)<-[:HAS_COLUMN|CONTAINS]-(t:Table)
                    WHERE ($database_id IS NULL OR EXISTS {
                        MATCH (d:Database)-[:HAS_TABLE|CONTAINS]->(t)
                        WHERE coalesce(d.database_id, d.id) = $database_id
                    })
                      AND (toLower(c.name) CONTAINS toLower($keyword)
                           OR toLower(COALESCE(c.comment, '')) CONTAINS toLower($keyword))
                      AND NOT coalesce(t.schema_retired, false) AND NOT coalesce(c.schema_retired, false)
                    """ + table_filter + """
                    WITH DISTINCT t, c
                    RETURN c.id AS id, c.name AS name, c.data_type AS data_type,
                           c.type AS type, c.comment AS comment, c.description AS description,
                           t.name AS table_name
                    ORDER BY t.name, t.id, c.name, c.id
                    LIMIT $limit
                    """,
                    params,
                    raise_on_error=True,
                )
                columns = [
                    ColumnInfo(
                        column_id=str(row.get("id") or row.get("name")),
                        name=row.get("name") or "",
                        table_name=row.get("table_name"),
                        data_type=row.get("data_type") or row.get("type"),
                        comment=_graph_comment(row),
                        source_info=now_source(MetadataSource.NEO4J, is_complete=False),
                    )
                    for row in rows or []
                ]
                return MetadataQueryResult(
                    data=columns,
                    source_info=now_source(MetadataSource.NEO4J, is_complete=False),
                    message=f"Neo4j 图谱中匹配到 {len(columns)} 个字段",
                )
            except Exception as exc:
                logger.warning("Neo4j 字段搜索失败 ({})", type(exc).__name__)
        return MetadataQueryResult(
            data=[],
            source_info=now_source(MetadataSource.UNKNOWN, is_complete=False),
            message="字段搜索失败或元数据来源不可用",
        )

    def get_table_relations(self, table_name: str, *, database_id: str | int | None = None) -> MetadataQueryResult:
        """查询表的关联关系（Neo4j CONNECTS）。"""
        if self._neo4j_available():
            try:
                rows = self.neo4j_client.execute_query(
                    """
                    MATCH (t1:Table)-[r:CONNECTS]->(t2:Table)
                    WHERE (t1.name = $table_name OR t2.name = $table_name)
                      AND """ + ACTIVE_JOIN + """
                      AND ($db IS NULL OR all(node IN [t1, t2] WHERE EXISTS {
                          MATCH (d:Database)-[:CONTAINS|HAS_TABLE]->(node)
                          WHERE coalesce(d.database_id, d.id) = $db
                      }))
                      AND ($db IS NOT NULL OR NOT EXISTS {
                          MATCH (other:Table)
                          WHERE (other <> t1 AND other.name = t1.name) OR (other <> t2 AND other.name = t2.name)
                      })
                    RETURN t1.name AS from_table, t2.name AS to_table,
                           r.relationship_type AS relationship_type,
                           r.join_type AS join_type, r.from_column AS from_column,
                           r.to_column AS to_column, r.weight AS weight,
                           r.extra_condition AS extra_condition, r.source AS source,
                           """ + JOIN_KEY_TYPES + """
                    ORDER BY CASE WHEN r.source = 'manual_review' THEN 0 ELSE 1 END,
                             t1.name, t2.name, r.from_column, r.to_column, r.join_type,
                             r.relationship_type, r.weight, r.extra_condition
                    """,
                    {"table_name": table_name, "db": database_id},
                    raise_on_error=True,
                )
                relations = [
                    RelationInfo(
                        from_table=row.get("from_table") or "",
                        to_table=row.get("to_table") or "",
                        relationship_type=row.get("relationship_type"),
                        join_type=row.get("join_type"),
                        from_column=row.get("from_column"),
                        to_column=row.get("to_column"),
                        weight=row.get("weight"),
                        extra_condition=row.get("extra_condition"),
                        source_info=now_source(MetadataSource.NEO4J, is_complete=True),
                    )
                    for row in rows or [] if usable_join(row)
                ]
                message = (
                    f"Neo4j 图谱中发现 {len(relations)} 条关联关系"
                    if relations
                    else "当前知识图谱未发现该表的关联关系，不能凭空构造 JOIN 条件"
                )
                return MetadataQueryResult(
                    data=relations,
                    source_info=now_source(MetadataSource.NEO4J, is_complete=True),
                    message=message,
                )
            except Exception as exc:
                logger.warning("Neo4j 表关系查询失败 ({})", type(exc).__name__)
        return MetadataQueryResult(
            data=[],
            source_info=now_source(MetadataSource.UNKNOWN, is_complete=False),
            message="表关系查询失败或 Neo4j 不可用",
        )

    def permits_lineage_start(self, table_id: str, database_id: str, table_scopes: list[list[str]]) -> bool:
        """在所选图谱验证起点的 ID 或表名。遍历查询仍须对路径上的所有节点重新校验。"""
        if not self._neo4j_available():
            return False
        rows = self.neo4j_client.execute_query(
            """
            MATCH (d:Database)-[:CONTAINS|HAS_TABLE]->(t:Table {id: $id})
            WHERE coalesce(d.database_id, d.id) = $db
              AND NOT coalesce(t.schema_retired, false)
              AND all(grants IN $scopes WHERE t.id IN grants OR t.name IN grants)
            RETURN true AS allowed LIMIT 1
            """,
            {"id": table_id, "db": database_id, "scopes": table_scopes},
            raise_on_error=True,
        )
        return bool(rows and rows[0].get("allowed") is True)

    def get_table_lineage(
        self, table_id: str, direction: str = "upstream", depth: int = 3,
        *, database_id: str | int | None = None, table_scopes: list[list[str]] | None = None,
    ) -> MetadataQueryResult:
        """查询表级血缘。"""
        if self._neo4j_available():
            try:
                from core.lineage.queries import LineageQueryRepository

                repo = LineageQueryRepository(self.neo4j_client)
                query = repo.table_downstream if direction == "downstream" else repo.table_upstream
                rows = query(table_id, depth=depth, database_id=database_id, table_scopes=table_scopes)
                tables = [
                    TableInfo(
                        table_id=row["id"],
                        name=row.get("name") or "",
                        database_id=database_id,
                        comment=row.get("comment"),
                        source_info=now_source(MetadataSource.NEO4J, is_complete=False),
                    )
                    for row in rows or []
                ]
                lineage = LineageInfo(
                    table_id=table_id,
                    direction=direction,
                    depth=depth,
                    related_tables=tables,
                    source_info=now_source(MetadataSource.NEO4J, is_complete=False),
                )
                return MetadataQueryResult(
                    data=lineage,
                    source_info=lineage.source_info,
                    message=f"查询到 {len(tables)} 张{direction}表（深度 <= {depth}）",
                )
            except Exception as exc:
                logger.warning("Neo4j 血缘查询失败 ({})", type(exc).__name__)
        return MetadataQueryResult(
            data=LineageInfo(table_id=table_id, direction=direction, depth=depth),
            source_info=now_source(MetadataSource.UNKNOWN, is_complete=False),
            message="血缘查询失败或 Neo4j 不可用",
        )

    def get_graph_statistics(self) -> MetadataQueryResult:
        """图谱统计：明确这是 Neo4j 中的节点/边数量，不是实际数据库统计。"""
        if self._neo4j_available():
            try:
                rows = self.neo4j_client.execute_query(
                    """
                    OPTIONAL MATCH (d:Database)
                    WITH count(DISTINCT d) AS databases
                    OPTIONAL MATCH (t:Table)
                    WITH databases, count(DISTINCT t) AS tables
                    OPTIONAL MATCH (c:Column)
                    WITH databases, tables, count(DISTINCT c) AS columns
                    OPTIONAL MATCH (:Table)-[r:CONNECTS]->(:Table)
                    RETURN databases, tables, columns, count(DISTINCT r) AS relationships
                    """,
                    raise_on_error=True,
                )
                # 空图也应返回一条全零聚合记录。缺行或缺字段表示读取失败。
                row, = rows
                stats = GraphStats(
                    databases=int(row["databases"]),
                    tables=int(row["tables"]),
                    columns=int(row["columns"]),
                    relationships=int(row["relationships"]),
                    source_info=now_source(MetadataSource.NEO4J, is_complete=True),
                )
                return MetadataQueryResult(
                    data=stats,
                    source_info=stats.source_info,
                    message="Neo4j 知识图谱统计（不代表实际数据库全量对象数量）",
                )
            except Exception as exc:
                logger.warning("Neo4j 图谱统计失败 ({})", type(exc).__name__)
        return MetadataQueryResult(
            data=GraphStats(),
            source_info=now_source(MetadataSource.UNKNOWN, is_complete=False),
            message="图谱统计失败或 Neo4j 不可用",
        )

    # ==================== Neo4j 辅助 ====================

    def _neo4j_available(self) -> bool:
        return bool(
            self.neo4j_client and getattr(self.neo4j_client, "driver", None)
        )

    @staticmethod
    def _neo4j_table_columns(rows: list[dict]) -> List[ColumnInfo]:
        return [
            ColumnInfo(
                column_id=str(row.get("id") or row.get("name")),
                name=row.get("name") or "",
                data_type=row.get("data_type") or row.get("type"),
                comment=_graph_comment(row),
                is_primary_key=bool(row.get("is_primary_key")),
                is_nullable=row.get("is_nullable"),
                is_partition_key=bool(row.get("is_partition_key")),
                ordinal_position=row.get("ordinal_position"),
                source_info=now_source(MetadataSource.NEO4J, is_complete=True),
            )
            for row in rows
        ]

    # ==================== SQLite 缓存回退 ====================

    def _sqlite_list_tables(self) -> MetadataQueryResult:
        if not self.db_client:
            return MetadataQueryResult(
                data=[],
                source_info=now_source(MetadataSource.UNKNOWN, is_complete=False),
                message="无可用元数据来源",
            )
        try:
            tables = self.db_client.get_table_schema() or []
            result = [
                TableInfo(
                    table_id=str(t.get("table_name") or t.get("name")),
                    name=t.get("table_name") or t.get("name") or "",
                    comment=t.get("table_comment") or t.get("comment"),
                    source_info=now_source(MetadataSource.SQLITE_CACHE, is_complete=True),
                )
                for t in tables
            ]
            return MetadataQueryResult(
                data=result,
                source_info=now_source(
                    MetadataSource.SQLITE_CACHE,
                    is_complete=True,
                    note="SQLite 本地元数据缓存，可能与实际数据库或 Neo4j 图谱不一致",
                ),
                message=f"SQLite 缓存中共有 {len(result)} 张表",
            )
        except Exception as exc:
            logger.warning("SQLite 表列表查询失败 ({})", type(exc).__name__)
            return MetadataQueryResult(
                data=[],
                source_info=now_source(MetadataSource.UNKNOWN, is_complete=False),
                message="SQLite 缓存查询失败",
            )

    def _sqlite_table_schema(self, table_name: str) -> MetadataQueryResult:
        if not self.db_client:
            return MetadataQueryResult(
                data=None,
                source_info=now_source(MetadataSource.UNKNOWN, is_complete=False),
                message="无可用元数据来源",
            )
        try:
            columns = self.db_client.get_column_schema(table_name) or []
            table = TableInfo(
                table_id=table_name,
                name=table_name,
                source_info=now_source(MetadataSource.SQLITE_CACHE, is_complete=True),
            )
            column_infos = [
                ColumnInfo(
                    column_id=str(c.get("column_name") or c.get("name")),
                    name=c.get("column_name") or c.get("name") or "",
                    table_name=table_name,
                    data_type=c.get("column_type") or c.get("data_type") or c.get("type"),
                    comment=c.get("column_comment") or c.get("comment"),
                    is_primary_key=bool(c.get("is_primary_key")),
                    is_nullable=c.get("is_nullable"),
                    source_info=now_source(MetadataSource.SQLITE_CACHE, is_complete=True),
                )
                for c in columns
            ]
            schema = TableSchema(
                table=table,
                columns=column_infos,
                source_info=now_source(MetadataSource.SQLITE_CACHE, is_complete=True),
            )
            return MetadataQueryResult(
                data=schema,
                source_info=schema.source_info,
                message=f"SQLite 缓存中表 {table_name} 共有 {len(column_infos)} 个字段",
            )
        except Exception as exc:
            logger.warning("SQLite 表结构查询失败 ({})", type(exc).__name__)
            return MetadataQueryResult(
                data=None,
                source_info=now_source(MetadataSource.UNKNOWN, is_complete=False),
                message="SQLite 缓存查询失败",
            )

    # ==================== LiveDB 接口 ====================

    def permits_postgres(self, *, database_id: str, tenant_id: str) -> bool:
        return bool(self.live_manager and self.live_manager.require_postgres_scope(
            tenant_id=tenant_id, database_id=database_id,
        ))

    def _postgres_schema(self, tenant_id: str | None, *, table_name: str | None = None):
        if tenant_id is None or not self.permits_postgres(
            database_id="live:postgresql", tenant_id=tenant_id,
        ):
            raise MetadataServiceError("PostgreSQL 连接未配置或不在当前租户的授权范围")
        return self.live_manager.get_schema(
            "postgresql", max_tables=None, table_name=table_name,
            include_columns=table_name is not None, tenant_id=tenant_id,
        )

    def _legacy_live_schema(
        self, database_id: str, *, max_tables: int | None = None,
        table_name: str | None = None, include_columns: bool = True,
    ) -> dict:
        if self.live_manager is None or parse_live_target(database_id) is None:
            raise MetadataServiceError("活体数据库连接不可用")
        return self.live_manager.get_target_schema(
            database_id, max_tables=max_tables, table_name=table_name, include_columns=include_columns,
        )

    @staticmethod
    def _live_column(row: dict, source_info) -> ColumnInfo:
        name = row.get("column_name") or row.get("name") or ""
        return ColumnInfo(
            column_id=str(name), name=name, table_name=row.get("table_name") or row.get("table"),
            data_type=row.get("column_type") or row.get("data_type") or row.get("type"),
            comment=row.get("column_comment") or row.get("comment"),
            is_primary_key=bool(row.get("is_primary_key")), is_nullable=row.get("is_nullable"),
            source_info=source_info,
        )

    def _search_live_columns(self, database_id: str, keyword: str, limit: int) -> MetadataQueryResult:
        try:
            # Field-name search reflects columns on a bounded number of tables.
            schema = self._legacy_live_schema(database_id, max_tables=30)
            source = now_source(
                MetadataSource.LIVE_DB, is_complete=False, note="在所选活体数据库的前 30 张表中搜索字段",
            )
            columns = []
            pattern = keyword.casefold()
            for row in schema.get("columns") or []:
                column = self._live_column(row, source)
                if pattern in column.name.casefold() or pattern in (column.comment or "").casefold():
                    columns.append(column)
            columns = columns[:max(0, int(limit))]
            return MetadataQueryResult(data=columns, source_info=source, message=f"匹配到 {len(columns)} 个字段")
        except Exception as exc:
            logger.warning("活体库字段搜索失败 ({})", type(exc).__name__)
            return MetadataQueryResult(
                data=None, source_info=now_source(MetadataSource.LIVE_DB, is_complete=False),
                message="无法读取所选活体数据库的字段信息",
            )

    def _try_live_list_tables(
        self, database_id: Optional[str], *, tenant_id: str | None = None,
    ) -> Optional[MetadataQueryResult]:
        """返回活体库表列表；查询失败时保持来源及不完整标记。"""
        if not isinstance(database_id, str) or not database_id.startswith("live:"):
            return None
        try:
            if database_id == "live:postgresql":
                schema = self._postgres_schema(tenant_id)
            else:
                schema = self._legacy_live_schema(database_id, include_columns=False)
            tables = [
                TableInfo(
                    table_id=str(t.get("table_name") or t.get("name")),
                    name=t.get("table_name") or t.get("name") or "",
                    database_id=database_id,
                    comment=t.get("table_comment") or t.get("comment"),
                    source_info=now_source(MetadataSource.LIVE_DB, is_complete=True),
                )
                for t in schema.get("tables") or []
            ]
            return MetadataQueryResult(
                data=tables,
                source_info=now_source(
                    MetadataSource.LIVE_DB,
                    is_complete=True,
                    note="来自真实数据库连接反射，可视为该连接的当前实际表列表",
                ),
                message=f"真实数据库中共有 {len(tables)} 张表",
            )
        except Exception as exc:
            logger.warning("活体库表列表查询失败 ({})", type(exc).__name__)
            return MetadataQueryResult(
                data=None,
                source_info=now_source(MetadataSource.LIVE_DB, is_complete=False),
                message=f"真实数据库连接查询失败：{type(exc).__name__}",
            )

    def _try_live_table_schema(
        self, database_id: Optional[str], table_name: str, *, tenant_id: str | None = None,
    ) -> Optional[MetadataQueryResult]:
        if not isinstance(database_id, str) or not database_id.startswith("live:"):
            return None
        try:
            lookup_name = table_name
            if database_id == "live:postgresql":
                schema = self._postgres_schema(tenant_id, table_name=table_name)
            else:
                qualifier, _, lookup_name = table_name.rpartition(".")
                schema = self._legacy_live_schema(database_id, table_name=lookup_name)
                if qualifier and qualifier != schema.get("schema"):
                    raise MetadataServiceError("Schema 不在所选活体数据库的查询范围内")
            target_table = None
            for table in schema.get("tables") or []:
                if (table.get("table_name") or table.get("name")) == lookup_name:
                    target_table = table
                    break
            if target_table is None:
                return MetadataQueryResult(
                    data=None,
                    source_info=now_source(MetadataSource.LIVE_DB, is_complete=True),
                    message=f"真实数据库中未找到表 {table_name}",
                )
            source = now_source(MetadataSource.LIVE_DB, is_complete=True)
            columns = [
                self._live_column(c, source)
                for c in schema.get("columns") or []
                if (c.get("table_name") or c.get("table")) == lookup_name
            ]
            table_info = TableInfo(
                table_id=lookup_name,
                name=lookup_name,
                database_id=database_id,
                comment=target_table.get("table_comment") or target_table.get("comment"),
                source_info=source,
            )
            table_schema = TableSchema(
                table=table_info,
                columns=columns,
                source_info=source,
            )
            return MetadataQueryResult(
                data=table_schema,
                source_info=table_schema.source_info,
                message=f"真实数据库中表 {table_name} 共有 {len(columns)} 个字段",
            )
        except Exception as exc:
            logger.warning("活体库表结构查询失败 ({})", type(exc).__name__)
            return MetadataQueryResult(
                data=None,
                source_info=now_source(MetadataSource.LIVE_DB, is_complete=False),
                message=f"真实数据库表结构查询失败：{type(exc).__name__}",
            )
