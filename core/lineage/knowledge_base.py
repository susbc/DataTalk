"""血缘知识库节点选择与覆盖写入辅助。

统一知识库节点同时携带 ``id`` 与 ``database_id``：前者用于血缘图谱，
后者用于对话页的数据库选择。覆盖仅清理目标库表/字段上的血缘与依赖边，
不删除元数据节点，也不触碰旧版 ``CONNECTS`` 业务关系。
"""
from __future__ import annotations

from typing import Any, Dict, List


def list_knowledge_bases(client) -> List[Dict[str, Any]]:
    """列出可供血缘导入选择的 Database，兼容新旧两套主键属性。"""
    rows = client.execute_query("""
        MATCH (d:Database)
        RETURN coalesce(d.database_id, d.id) AS database_id,
               d.id AS node_id, d.database_id AS legacy_database_id,
               coalesce(d.name, d.id, d.database_id) AS name,
               coalesce(d.db_type, 'hive') AS db_type,
               coalesce(d.db_language, 'SQL') AS db_language,
               coalesce(d.description, '') AS description
        ORDER BY name, database_id
    """)
    return [
        {
            "id": row["database_id"],
            "name": row["name"],
            "db_type": row["db_type"],
            "db_language": row["db_language"],
            "description": row["description"],
            "_merge_property": (
                "id" if row.get("node_id") is not None else "database_id"
            ),
        }
        for row in rows
        if row.get("database_id") is not None
    ]


def _target_tables_and_columns() -> str:
    """目标库节点范围；数据库身份同时兼容 id/database_id。"""
    return """
        MATCH (d:Database)
        WHERE d.database_id = $db OR d.id = $db
        MATCH (d)-[:CONTAINS|HAS_TABLE]->(t:Table)
        OPTIONAL MATCH (t)-[:CONTAINS|HAS_COLUMN]->(c:Column)
        WITH collect(DISTINCT t) + collect(DISTINCT c) AS nodes
        UNWIND nodes AS n
    """


def count_lineage_edges_for_db(client, db_id: str) -> int:
    """统计目标库表及字段关联的血缘/依赖边；自引用边只计一次。"""
    rows = client.execute_query(
        _target_tables_and_columns() + """
        MATCH (n)-[r:DERIVES_TO|DEPENDS_ON]-()
        RETURN count(DISTINCT r) AS count
        """,
        {"db": db_id},
    )
    return int(rows[0].get("count") or 0) if rows else 0


def clear_lineage_edges_for_db(client, db_id: str) -> None:
    """清除目标库旧血缘/依赖边；在 atomic_writes 内调用时同事务提交。"""
    writer = getattr(client, "_execute_write", client.execute_query)
    writer(
        _target_tables_and_columns() + """
        MATCH (n)-[r:DERIVES_TO|DEPENDS_ON]-()
        WITH DISTINCT r
        DELETE r
        """,
        {"db": db_id},
    )
