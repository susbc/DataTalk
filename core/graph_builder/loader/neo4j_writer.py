"""
Neo4j 图谱装载器 - 使用 UNWIND + MERGE 模式批量装载
支持数据库 ID 自增和完整的数据库元数据
"""
import time
from typing import Dict, List

from loguru import logger

from core.observability.metrics import metrics

from ..models import SchemaExtractResult


class Neo4jGraphBuilder:
    def __init__(self, neo4j_client, *, verify_counts: bool = False):
        self.client = neo4j_client
        self.verify_counts = verify_counts
        logger.info("Neo4j 图谱装载器初始化完成")

    def _write(self, query, params, expected: int) -> None:
        rows = self.client._execute_write(query, params)
        # 普通流水线可立即读取事务结果。快照投影仍使用自己的事务末尾校验。
        if self.verify_counts and (len(rows) != 1 or rows[0]["count"] != expected):
            raise RuntimeError("Neo4j 装载数量与本批次不一致，已停止写入")

    def reserve_targets(self, databases: List) -> None:
        """先锁定本批次数据库，拒绝重新分配已占用的 ID 或改写跨库共享节点。"""
        self._write("""
            UNWIND $targets AS target
            MERGE (d:Database {database_id: target.database_id})
            ON CREATE SET d.name = target.name, d.created_at = datetime()
            SET d.database_id = d.database_id
            WITH d, target
            WHERE d.name = target.name AND NOT coalesce(d.snapshot_managed, false)
              AND NOT EXISTS {
                MATCH (other:Database) WHERE other <> d
                  AND coalesce(other.database_id, other.id) = target.database_id
              }
              AND NOT EXISTS {
                MATCH (other:Database)-[:HAS_TABLE|CONTAINS]->(t:Table)
                WHERE other <> d AND (t.database_id = target.database_id OR EXISTS {
                    MATCH (t)-[:HAS_COLUMN|CONTAINS]->(c:Column)
                    WHERE c.database_id = target.database_id
                })
              }
            RETURN count(d) AS count
        """, {"targets": [{"database_id": db.database_id, "name": db.name} for db in databases]}, len(databases))

    def build(self, result: SchemaExtractResult) -> Dict[str, int]:
        """
        执行完整的图谱构建（写操作全部经 _execute_write，可由调用方收集为原子批次）

        装载顺序：
        1. Database - 数据库节点
        2. BusinessConcept - 业务概念节点
        3. Table - 表节点
        4. Column - 字段节点
        5. Relationship - 关系边

        权值规范化依赖写入后的图状态，由调用方在批次提交后单独执行。
        """
        started = time.perf_counter()
        status = "success"
        try:
            stats = {
                "databases": self.batch_upsert_databases(result.databases),
                "concepts": self.batch_upsert_concepts(result.concepts),
                "tables": self.batch_upsert_tables(result.tables),
                "columns": self.batch_upsert_columns(result.tables),
                "relationships": self.batch_upsert_relationships(result.relationships)
            }
        except Exception:
            status = "error"
            raise
        finally:
            metrics.inc("datatalk_graph_builds_total", operation="build", layer="write_prepare", status=status)
            metrics.observe("datatalk_graph_build_duration_seconds",
                            time.perf_counter() - started, operation="build",
                            layer="write_prepare", status=status)
        logger.info(f"图谱写入准备完成：{stats}")
        return stats

    def batch_upsert_databases(self, databases: List) -> int:
        """
        批量装载数据库节点

        节点属性：
        - database_id: 数据库 ID（自增）
        - name: 数据库名称
        - description: 数据库描述
        - db_type: 数据库类型
        - db_language: 数据库语言
        - create_statement: 数据库创建语句
        """
        if not databases:
            return 0

        cypher = """
        UNWIND $databases AS db
        MERGE (d:Database {database_id: COALESCE(db.database_id, db.id)})
        ON CREATE SET
            d.name = db.name,
            d.description = db.description,
            d.db_type = db.db_type,
            d.db_language = db.db_language,
            d.create_statement = db.create_statement,
            d.created_at = datetime()
        ON MATCH SET
            d.name = db.name,
            d.description = db.description,
            d.db_type = db.db_type,
            d.db_language = db.db_language,
            d.create_statement = db.create_statement,
            d.updated_at = datetime()
        FOREACH (_ IN CASE WHEN db.ddl_digest IS NULL THEN [] ELSE [1] END |
            SET d.ddl_digest = db.ddl_digest)
        RETURN count(d) as count
        """

        params = {"databases": [
            {**db.model_dump(), "ddl_digest": db.properties.get("ddl_digest")} for db in databases
        ]}
        self._write(cypher, params, len(databases))
        logger.info(f"装载 {len(databases)} 个数据库节点")
        return len(databases)

    def batch_upsert_concepts(self, concepts: List) -> int:
        """
        批量装载业务概念节点

        节点属性：
        - name: 概念名称
        - description: 概念描述
        - tags: 业务标签列表
        - mapped_tables: 映射的表列表
        """
        if not concepts:
            return 0

        cypher = """
        UNWIND $concepts AS concept
        MERGE (c:BusinessConcept {name: concept.name})
        SET c.description = concept.description,
            c.tags = concept.tags,
            c.mapped_tables = concept.mapped_tables,
            c.updated_at = datetime()
        RETURN count(c) as count
        """

        params = {"concepts": [c.model_dump() for c in concepts]}
        self._write(cypher, params, len(concepts))
        logger.info(f"装载 {len(concepts)} 个业务概念节点")
        return len(concepts)

    def batch_upsert_tables(self, tables: List) -> int:
        """
        批量装载表节点

        节点属性：
        - name: 表名
        - database: 所属数据库名称
        - database_id: 所属数据库 ID
        - name_cn: 表中文名
        - description: 表描述
        - is_view: 是否视图
        - create_statement: 表创建语句
        """
        if not tables:
            return 0

        cypher = """
        UNWIND $tables AS tbl
        MATCH (d:Database {database_id: tbl.database_id})

        // 创建或更新表节点（使用 name + database_id 作为唯一键）
        MERGE (t:Table {name: tbl.name, database_id: tbl.database_id})
        SET t.name_cn = tbl.name_cn,
            t.description = tbl.description,
            t.is_view = tbl.is_view,
            t.create_statement = tbl.create_statement,
            t.database = tbl.database,
            t.updated_at = datetime()

        // 建立数据库 - 表关系
        MERGE (d)-[:HAS_TABLE]->(t)

        RETURN count(t) as count
        """

        params = {"tables": [t.model_dump() for t in tables]}
        self._write(cypher, params, len(tables))
        logger.info(f"装载 {len(tables)} 个表节点")
        return len(tables)

    def batch_upsert_columns(self, tables: List) -> int:
        """
        批量装载字段节点

        节点属性：
        - name: 字段名
        - table_name: 所属表名
        - database_id: 所属数据库 ID
        - data_type: 数据类型
        - description: 字段描述
        - is_primary_key: 是否主键
        - is_nullable: 是否可空
        - is_partition: 是否分区键
        - default_value: 默认值
        """
        if not tables:
            return 0

        # 扁平化所有字段
        all_columns = []
        for table in tables:
            for col in table.columns:
                col_data = col.model_dump()
                col_data["table_name"] = table.name
                col_data["database_id"] = table.database_id
                col_data["database"] = table.database
                all_columns.append(col_data)

        if not all_columns:
            return 0

        cypher = """
        UNWIND $columns AS col
        MATCH (t:Table {name: col.table_name, database_id: col.database_id})

        // 创建或更新字段节点
        MERGE (c:Column {
            name: col.name,
            table_name: col.table_name,
            database_id: col.database_id
        })
        SET c.data_type = col.data_type,
            c.description = col.description,
            c.is_primary_key = col.is_primary_key,
            c.is_nullable = col.is_nullable,
            c.is_partition = col.is_partition,
            c.default_value = col.default_value,
            c.name_cn = col.name_cn,
            c.updated_at = datetime()

        // 建立表 - 字段关系
        MERGE (t)-[:HAS_COLUMN]->(c)

        RETURN count(c) as count
        """

        params = {"columns": all_columns}
        self._write(cypher, params, len(all_columns))
        logger.info(f"装载 {len(all_columns)} 个字段节点")
        return len(all_columns)

    def batch_upsert_relationships(self, relationships: List) -> int:
        """
        批量装载表关系

        关系属性：
        - relationship_type: 关系类型
        - join_type: JOIN 类型
        - join_sql: 预编译的 JOIN SQL
        - extra_condition: 额外条件
        - from_column: 源字段
        - to_column: 目标字段
        - weight: 关系权重 (0-1)
        - occurrence_count: 出现次数
        - source: 来源 (manual/history_extracted)
        """
        if not relationships:
            return 0

        if any(r.from_database_id is None or r.to_database_id is None for r in relationships):
            raise ValueError("关系端点缺少所属库标识")
        cypher = """
        UNWIND $relationships AS rel
        MATCH (from:Table {name: rel.from_table, database_id: rel.from_database_id})
        MATCH (to:Table {name: rel.to_table, database_id: rel.to_database_id})

        // 创建或更新关系
        MERGE (from)-[r:CONNECTS {
            from_column: rel.from_column,
            to_column: rel.to_column
        }]->(to)
        // 同一端点和字段的人工审核关系保留原连接方式、来源和审核标识。
        FOREACH (_ IN CASE WHEN r.source = 'manual_review' THEN [] ELSE [1] END |
            SET r.relationship_type = rel.relationship_type,
                r.join_type = rel.join_type,
                r.join_sql = rel.join_sql,
                r.extra_condition = rel.extra_condition,
                r.weight = COALESCE(rel.weight, 1.0),
                r.occurrence_count = COALESCE(rel.occurrence_count, 1),
                r.source = COALESCE(rel.source, 'manual'),
                r.updated_at = datetime()
        )

        RETURN count(r) as count
        """

        params = {"relationships": [r.model_dump() for r in relationships]}
        self._write(cypher, params, len(relationships))
        logger.info(f"装载 {len(relationships)} 个关系边")
        return len(relationships)

    def link_concepts_to_tables(self, concepts: List, tables: List) -> int:
        """只允许概念关联本批次内可唯一定位的表。"""
        by_name = {}
        for table in tables:
            by_name.setdefault(table.name, []).append(table)
        links = []
        for concept in concepts:
            for name in concept.mapped_tables:
                matches = by_name.get(name, [])
                if len(matches) != 1:
                    raise ValueError("概念引用的表不存在或跨库重名，请核对映射")
                table = matches[0]
                links.append({"concept": concept.name, "name": name, "database_id": table.database_id})
        if links:
            self._write("""
                UNWIND $links AS link
                MATCH (c:BusinessConcept {name: link.concept})
                MATCH (t:Table {name: link.name, database_id: link.database_id})
                MERGE (c)-[:MAPPED_TO]->(t)
                RETURN count(t) AS count
            """, {"links": links}, len(links))
        return len(links)

    def get_graph_stats(self) -> Dict[str, int]:
        """获取图谱统计信息"""
        stats = {}

        # 按标签统计节点
        labels = ["Database", "Table", "Column", "BusinessConcept"]
        for label in labels:
            result = self.client.execute_query(f"MATCH (n:{label}) RETURN count(n) as count")
            stats[label] = result[0]["count"] if result and result[0] else 0

        # 统计关系边
        result = self.client.execute_query("MATCH ()-[r]->() RETURN count(r) as count")
        stats["Relationships"] = result[0]["count"] if result and result[0] else 0

        return stats

    def get_database_list(self) -> List[Dict]:
        """获取所有数据库列表"""
        cypher = """
        MATCH (d:Database)
        RETURN d.id as id, d.name as name, d.db_type as db_type,
               d.db_language as db_language, d.description as description
        ORDER BY d.id
        """
        result = self.client.execute_query(cypher)
        return result if result else []
