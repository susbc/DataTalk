"""血缘查询仓库（方案 §8）。

生产查询一律用完整 ID 定位，路径深度显式设上限（§8 注）。所有函数
只接收 neo4j_client（execute_query 接口），返回行字典列表，供 UI、
上下文构建与后续 API 复用。
"""
from __future__ import annotations

from typing import Any, Dict, List


class LineageQueryRepository:
    """表级/字段级血缘查询（上游反向、下游正向遍历）。"""

    def __init__(self, neo4j_client):
        self.client = neo4j_client

    # ---------- 表级 ----------

    def table_direct_upstream(self, table_id: str) -> List[Dict[str, Any]]:
        """表的直接上游（§8.1）。"""
        return self.client.execute_query("""
            MATCH (t:Table {id: $id})<-[r:DERIVES_TO]-(s:Table)
            RETURN s.id AS id, s.qualified_name AS qualified_name,
                   s.name AS name, s.comment AS comment,
                   r.operation AS operation, r.process_id AS process_id
        """, {"id": table_id})

    def table_upstream(self, table_id: str, depth: int = 5
                       ) -> List[Dict[str, Any]]:
        """表的多层上游（§8.2，深度上限）。"""
        return self.client.execute_query("""
            MATCH (t:Table {id: $id})<-[:DERIVES_TO*1..%d]-(s:Table)
            RETURN DISTINCT s.id AS id, s.qualified_name AS qualified_name,
                   s.name AS name, s.comment AS comment
        """ % max(1, min(depth, 10)), {"id": table_id})

    def table_downstream(self, table_id: str, depth: int = 10
                         ) -> List[Dict[str, Any]]:
        """表的下游影响范围（§8.3，深度上限）。"""
        return self.client.execute_query("""
            MATCH (s:Table {id: $id})-[:DERIVES_TO*1..%d]->(t:Table)
            RETURN DISTINCT t.id AS id, t.qualified_name AS qualified_name,
                   t.name AS name, t.comment AS comment
        """ % max(1, min(depth, 10)), {"id": table_id})

    # ---------- 字段级 ----------

    def column_upstream(self, column_id: str
                        ) -> List[Dict[str, Any]]:
        """字段直接上游及加工表达式（§8.4）。"""
        return self.client.execute_query("""
            MATCH (s:Column)-[r:DERIVES_TO]->(c:Column {id: $id})
            RETURN s.id AS id, s.name AS name, s.comment AS comment,
                   r.relation_type AS relation_type,
                   r.expression AS expression,
                   r.process_id AS process_id,
                   r.confidence AS confidence,
                   r.verification_status AS verification_status
        """, {"id": column_id})

    def column_downstream_tables(self, column_id: str, depth: int = 10
                                 ) -> List[Dict[str, Any]]:
        """字段下游影响到的表（§8.5）。"""
        return self.client.execute_query("""
            MATCH (s:Column {id: $id})-[:DERIVES_TO*1..%d]->(c:Column)
                  <-[:CONTAINS]-(t:Table)
            RETURN DISTINCT t.id AS table_id, t.qualified_name AS qualified_name,
                   t.comment AS table_comment, c.name AS column_name
        """ % max(1, min(depth, 10)), {"id": column_id})

    # ---------- 任务与 SQL 版本 ----------

    def process_for_table(self, table_id: str) -> List[Dict[str, Any]]:
        """写入某表的任务及其 SQL 版本（§8.6）。"""
        return self.client.execute_query("""
            MATCH (p:Process)-[:WRITES]->(t:Table {id: $id})
            MATCH (p)-[:HAS_SQL_VERSION]->(s:SqlVersion)
            RETURN p.name AS name, p.task_id AS task_id,
                   s.sql_hash AS sql_hash, s.parse_status AS parse_status,
                   s.parser_version AS parser_version
        """, {"id": table_id})

    # ---------- 检索辅助 ----------

    def search_tables(self, terms: List[str], limit: int = 8,
                      database_id: Any = None) -> List[Dict[str, Any]]:
        """按术语检索候选表；指定知识库时只检索该库挂载的表。"""
        if not terms:
            return []
        return self.client.execute_query("""
            UNWIND $terms AS term
            MATCH (t:Table)
            WHERE ($db IS NULL OR EXISTS {
                MATCH (d:Database)-[:CONTAINS|HAS_TABLE]->(t)
                WHERE d.database_id = $db OR d.id = $db
            })
              AND (toLower(t.name) CONTAINS toLower(term)
               OR toLower(COALESCE(t.comment, '')) CONTAINS toLower(term)
               OR toLower(COALESCE(t.data_grain, '')) CONTAINS toLower(term))
            WITH DISTINCT t
            RETURN t.id AS id, t.qualified_name AS qualified_name,
                   t.name AS name, t.comment AS comment,
                   t.data_grain AS data_grain, t.partition_keys AS partition_keys
            LIMIT $limit
        """, {"terms": [t for t in terms if t], "limit": int(limit),
              "db": database_id})

    def table_columns(self, table_id: str) -> List[Dict[str, Any]]:
        """表的全部字段（含注释/类型/主键/分区标记）。"""
        return self.client.execute_query("""
            MATCH (t:Table {id: $id})-[:CONTAINS]->(c:Column)
            RETURN c.id AS id, c.name AS name, c.comment AS comment,
                   c.data_type AS data_type,
                   c.is_primary_key AS is_primary_key,
                   c.is_partition_key AS is_partition_key,
                   c.ordinal_position AS ordinal_position
            ORDER BY c.ordinal_position
        """, {"id": table_id})

    def table_join_keys(self, table_id: str) -> List[Dict[str, Any]]:
        """推荐 JOIN 键：JOIN_KEY 控制依赖（本表字段被别的表用于关联）。"""
        return self.client.execute_query("""
            MATCH (c:Column)<-[:CONTAINS]-(t:Table {id: $id})
            MATCH (c)-[r:DEPENDS_ON {dependency_type: 'JOIN_KEY'}]->(:Table)
            RETURN DISTINCT c.name AS name, c.comment AS comment,
                   count(r) AS usage_count
            ORDER BY usage_count DESC
        """, {"id": table_id})

    def column_lineage_for_table(self, table_id: str, limit: int = 20
                                 ) -> List[Dict[str, Any]]:
        """表内目标字段的加工口径（字段血缘表达式，供 §13 上下文）。"""
        return self.client.execute_query("""
            MATCH (s:Column)-[r:DERIVES_TO]->(c:Column)
                  <-[:CONTAINS]-(t:Table {id: $id})
            RETURN c.name AS target_name, s.name AS source_name,
                   s.comment AS source_comment,
                   r.relation_type AS relation_type,
                   r.expression AS expression,
                   r.confidence AS confidence,
                   r.verification_status AS verification_status
            ORDER BY c.ordinal_position, r.confidence DESC
            LIMIT $limit
        """, {"id": table_id, "limit": int(limit)})
