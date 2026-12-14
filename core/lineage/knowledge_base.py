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
               coalesce(d.snapshot_managed, false) AS snapshot_managed,
               coalesce(d.lineage_revision, '') AS lineage_revision,
               coalesce(d.name, d.id, d.database_id) AS name,
               coalesce(d.db_type, 'hive') AS db_type,
               coalesce(d.db_language, 'SQL') AS db_language,
               coalesce(d.description, '') AS description
        ORDER BY name, database_id
    """, raise_on_error=True)
    return [
        {
            "id": row["database_id"],
            "name": row["name"],
            "db_type": row["db_type"],
            "db_language": row["db_language"],
            "description": row["description"],
            "_merge_property": "database_id" if row.get("legacy_database_id") is not None else "id",
            "_lineage_revision": row.get("lineage_revision") or "",
            "_snapshot_managed": bool(row.get("snapshot_managed")),
        }
        for row in rows
        if row.get("database_id") is not None
    ]


def _target_tables_and_columns(*, for_update: bool = False) -> str:
    """目标库节点范围；数据库身份同时兼容 id/database_id。"""
    # 覆盖任务先取得同一个库节点的写锁，再删除各条边，避免两个窗口以相反顺序锁边。
    lock = "SET d.lineage_revision = coalesce(d.lineage_revision, '') WITH d" if for_update else ""
    return f"""
        MATCH (d:Database)
        WHERE coalesce(d.database_id, d.id) = $db
        {lock}
        MATCH (d)-[:CONTAINS|HAS_TABLE]->(:Table)-[:CONTAINS|HAS_COLUMN*0..1]->(n)
        MATCH (n)-[r:DERIVES_TO|DEPENDS_ON]->(m)
        WHERE EXISTS {{
            MATCH (d)-[:CONTAINS|HAS_TABLE]->(:Table)-[:CONTAINS|HAS_COLUMN*0..1]->(m)
        }}
        AND none(endpoint IN [n, m] WHERE EXISTS {{
            MATCH (other:Database)-[:CONTAINS|HAS_TABLE]->(:Table)-[:CONTAINS|HAS_COLUMN*0..1]->(endpoint)
            WHERE other <> d
        }})
    """


def count_lineage_edges_for_db(client, db_id: str) -> int:
    """只统计两端均专属于目标库的血缘/依赖边，保留跨库和共享节点的边。"""
    rows = client.execute_query(
        _target_tables_and_columns() + """
        RETURN count(DISTINCT r) AS count
        """,
        {"db": db_id},
        raise_on_error=True,
    )
    if len(rows) != 1 or type(rows[0].get("count")) is not int or rows[0]["count"] < 0:
        raise ValueError("无法核对待覆盖的血缘关系数量")
    return rows[0]["count"]


def clear_lineage_edges_for_db(client, db_id: str) -> None:
    """清除目标库旧血缘/依赖边；在 atomic_writes 内调用时同事务提交。"""
    writer = getattr(client, "_execute_write", client.execute_query)
    writer(
        _target_tables_and_columns(for_update=True) + """
        WITH DISTINCT r
        DELETE r
        """,
        {"db": db_id},
    )
