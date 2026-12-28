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

    def table_upstream(self, table_id: str, depth: int = 5, *, database_id: Any = None,
                       table_scopes: list[list[str]] | None = None) -> List[Dict[str, Any]]:
        """表的多层上游（§8.2，深度上限）。"""
        return self._table_path(table_id, depth, database_id, table_scopes, upstream=True)

    def table_downstream(self, table_id: str, depth: int = 10, *, database_id: Any = None,
                         table_scopes: list[list[str]] | None = None) -> List[Dict[str, Any]]:
        """表的下游影响范围（§8.3，深度上限）。"""
        return self._table_path(table_id, depth, database_id, table_scopes, upstream=False)

    def _table_path(self, table_id, depth, database_id, table_scopes, *, upstream):
        # 中间节点也必须同时满足知识库范围和每一方的表授权，不能只过滤起点和终点。
        edge = " <-[:DERIVES_TO*1..%d]- " if upstream else " -[:DERIVES_TO*1..%d]-> "
        edge = edge % max(1, min(depth, 10))
        return self.client.execute_query("""
            MATCH path = (start:Table {id: $id}) %s (t:Table)
            WHERE all(node IN nodes(path) WHERE
                NOT coalesce(node.schema_retired, false) AND
                ($db IS NULL OR EXISTS {
                    MATCH (d:Database)-[:CONTAINS|HAS_TABLE]->(node)
                    WHERE coalesce(d.database_id, d.id) = $db
                }) AND all(grants IN $scopes WHERE node.id IN grants OR node.name IN grants)
            )
            RETURN DISTINCT t.id AS id, t.qualified_name AS qualified_name,
                   t.name AS name, t.comment AS comment
        """ % edge, {"id": table_id, "db": database_id, "scopes": table_scopes or []},
            raise_on_error=True)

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
            WHERE NOT coalesce(t.schema_retired, false) AND ($db IS NULL OR EXISTS {
                MATCH (d:Database)-[:CONTAINS|HAS_TABLE]->(t)
                WHERE coalesce(d.database_id, d.id) = $db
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

    def table_columns(self, table_id: str, database_id: Any = None) -> List[Dict[str, Any]]:
        """表的全部字段（含注释/类型/主键/分区标记）。"""
        return self.client.execute_query("""
            MATCH (t:Table {id: $id})-[:CONTAINS|HAS_COLUMN]->(c:Column)
            WHERE NOT coalesce(t.schema_retired, false) AND NOT coalesce(c.schema_retired, false)
              AND ($db IS NULL OR EXISTS {
                MATCH (d:Database)-[:CONTAINS|HAS_TABLE]->(t)
                WHERE coalesce(d.database_id, d.id) = $db
            })
            WITH DISTINCT c
            RETURN c.id AS id, c.name AS name, c.comment AS comment,
                   c.data_type AS data_type,
                   c.is_primary_key AS is_primary_key,
                   c.is_partition_key AS is_partition_key,
                   c.ordinal_position AS ordinal_position
            ORDER BY c.ordinal_position
        """, {"id": table_id, "db": database_id})

    def table_join_keys(self, table_id: str, database_id: Any = None) -> List[Dict[str, Any]]:
        """推荐 JOIN 键：JOIN_KEY 控制依赖（本表字段被别的表用于关联）。"""
        return self.client.execute_query("""
            MATCH (t:Table {id: $id})-[:CONTAINS|HAS_COLUMN]->(c:Column)
            MATCH (c)-[r:DEPENDS_ON {dependency_type: 'JOIN_KEY'}]->(peer:Table)
            WHERE NOT coalesce(t.schema_retired, false) AND NOT coalesce(c.schema_retired, false)
              AND NOT coalesce(peer.schema_retired, false) AND ($db IS NULL OR EXISTS {
                MATCH (d:Database)-[:CONTAINS|HAS_TABLE]->(t)
                WHERE coalesce(d.database_id, d.id) = $db
                MATCH (d)-[:CONTAINS|HAS_TABLE]->(peer)
            })
            RETURN c.name AS name, c.comment AS comment,
                   count(DISTINCT r) AS usage_count
            ORDER BY usage_count DESC
        """, {"id": table_id, "db": database_id})

    def column_lineage_for_table(self, table_id: str, limit: int = 20, database_id: Any = None
                                 ) -> List[Dict[str, Any]]:
        """表内目标字段的加工口径（字段血缘表达式，供 §13 上下文）。"""
        # 多源表达式拆边存储，每条边都带完整表达式。必须整组校验，
        # 否则过滤掉跨库边后，其余边仍会泄露表达式里的跨库字段。
        return self.client.execute_query("""
            MATCH (t:Table {id: $id})-[:CONTAINS|HAS_COLUMN]->(c:Column)
            WHERE NOT coalesce(t.schema_retired, false) AND NOT coalesce(c.schema_retired, false)
              AND ($db IS NULL OR EXISTS {
                MATCH (d:Database)-[:CONTAINS|HAS_TABLE]->(t)
                WHERE coalesce(d.database_id, d.id) = $db
            })
            WITH DISTINCT c
            MATCH (s:Column)-[r:DERIVES_TO]->(c:Column)
            WITH c, s, r, NOT coalesce(s.schema_retired, false) AND ($db IS NULL OR EXISTS {
                MATCH (d:Database)-[:CONTAINS|HAS_TABLE]->(:Table)-[:CONTAINS|HAS_COLUMN]->(s)
                WHERE coalesce(d.database_id, d.id) = $db
            }) AS in_scope
            WITH c, r.lineage_group_id AS group_id,
                 CASE WHEN r.lineage_group_id IS NULL THEN r.expression END AS legacy_expression,
                 collect({source: s, rule: r, in_scope: in_scope}) AS inputs
            WHERE all(edge IN inputs WHERE edge.in_scope)
            UNWIND inputs AS edge
            WITH c, edge.source AS s, edge.rule AS r
            RETURN c.name AS target_name, s.name AS source_name,
                   s.comment AS source_comment,
                   r.relation_type AS relation_type,
                   r.expression AS expression,
                   r.confidence AS confidence,
                   r.verification_status AS verification_status
            ORDER BY c.ordinal_position, r.confidence DESC
            LIMIT $limit
        """, {"id": table_id, "limit": int(limit), "db": database_id})
