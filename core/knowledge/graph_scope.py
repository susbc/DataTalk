"""在预览和写事务中使用相同的覆盖范围，作用域内的元素 ID 只在当前事务使用。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from . import graph_json


class GraphConflict(ValueError):
    """可向用户展示的固定冲突提示，不携带原始节点、查询或驱动异常。"""


# 按稳定顺序锁定本次操作涉及的节点，再复用详情查询验证实际父子关系。
LOCK_SCHEMA_NODES = """
    UNWIND $uids AS uid
    MATCH (n) WHERE elementId(n) = uid AND (n:Database OR n:Table OR n:Column)
    WITH DISTINCT n ORDER BY elementId(n)
    SET n.name = n.name
    RETURN count(n) AS locked
"""

_CATALOGUE = """
CALL {
    UNWIND $refs AS ref
    MATCH (d:Database)
    WHERE (ref.database_id IS NOT NULL AND coalesce(d.database_id, d.id) = ref.database_id)
       OR (ref.database_id IS NULL AND d.name = ref.name)
    OPTIONAL MATCH (d)-[:HAS_TABLE|CONTAINS]->(t:Table)
    OPTIONAL MATCH (t)-[ownership:HAS_COLUMN|CONTAINS|BELONGS_TO]-(c:Column)
    WHERE (type(ownership) = 'BELONGS_TO' AND endNode(ownership) = t)
       OR (type(ownership) <> 'BELONGS_TO' AND startNode(ownership) = t)
    UNWIND [d, t, c] AS n
    WITH n WHERE n IS NOT NULL
    RETURN n
    UNION
    MATCH (c:BusinessConcept)
    WHERE c.name IN $concepts OR (c.source = 'git_semantic_model' AND (
        c.datasource IN $datasources OR (c.datasource IS NULL AND any(ds IN $datasources WHERE
            c.name STARTS WITH 'metric:' + ds + ':' OR c.name STARTS WITH 'term:' + ds + ':'
        ))
    ))
    RETURN c AS n
}
"""


@dataclass
class GraphScope:
    preview: dict
    nodes: list[str]
    relationships: set[str]
    external: bool

    def verify(self, expected: dict | None) -> None:
        if expected is not None and self.preview != expected:
            raise GraphConflict("图谱内容与预览不一致，请重新核对后确认。")

    def delete(self, tx) -> dict:
        """先删除已检查的内部关系。若新增了其他关系，普通 DELETE 会失败并回滚。"""
        if self.external:
            raise GraphConflict("覆盖范围外仍有节点与目标相连，请核对跨库关系、血缘或业务概念。")
        if self.relationships:
            result = tx.run(
                """
                UNWIND $ids AS uid MATCH ()-[r]->() WHERE elementId(r) = uid DELETE r
            """,
                {"ids": sorted(self.relationships)},
            )
            if result.consume().counters.relationships_deleted != len(self.relationships):
                raise GraphConflict("图谱关系已变化，请重新核对后确认。")
        if self.nodes:
            result = tx.run(
                """
                UNWIND $ids AS uid MATCH (n) WHERE elementId(n) = uid DELETE n
            """,
                {"ids": self.nodes},
            )
            if result.consume().counters.nodes_deleted != len(self.nodes):
                raise GraphConflict("图谱节点已变化，请重新核对后确认。")
        return {"nodes": len(self.nodes), "relationships": len(self.relationships)}


def read_scope(runner, graph: dict | None = None, *, lock: bool = False) -> GraphScope:
    """对节点、属性、关系方向和内容做摘要。只有明确传入 None 才读取整库。"""
    params = {}
    if graph is None:
        query = "MATCH (n)"
    else:
        params = {
            "refs": [
                {"database_id": graph_json.database_id(p), "name": p.get("name")}
                for node in graph["nodes"]
                if node["label"] == "Database"
                for p in [node["properties"]]
            ],
            "concepts": [
                n["properties"]["name"] for n in graph["nodes"] if n["label"] == "BusinessConcept"
            ],
            "datasources": sorted(graph_json.semantic_databases(graph["nodes"])),
        }
        query = _CATALOGUE
    query += " WITH n ORDER BY elementId(n) "
    if lock:
        # 在读取属性前按固定顺序获取写锁，确认后尚未删除的节点不能被其他窗口改写。
        query += " SET n.name = n.name WITH n ORDER BY elementId(n) "
    query += """
        RETURN elementId(n) AS uid, labels(n) AS labels, properties(n) AS props,
               [(n)-[r]-(m) | [elementId(r), type(r), elementId(startNode(r)),
                                elementId(endNode(r)), properties(r)]] AS edges
    """
    digest = hashlib.sha256()
    nodes, databases = [], []
    relationships, endpoints = set(), set()
    concepts = 0
    for row in runner.run(query, params):
        uid, labels, props = row["uid"], sorted(row["labels"]), row["props"]
        nodes.append(uid)
        if "Database" in labels:
            databases.append(
                {"database_id": graph_json.database_id(props), "name": props.get("name")}
            )
        if "BusinessConcept" in labels:
            concepts += 1
        edges = sorted(row["edges"], key=lambda edge: edge[0])
        for rid, _, start, end, _ in edges:
            relationships.add(rid)
            endpoints.update((start, end))
        digest.update(
            json.dumps(
                [uid, labels, props, edges],
                sort_keys=True,
                ensure_ascii=False,
                default=repr,
                separators=(",", ":"),
            ).encode("utf-8")
        )
    preview = {
        "revision": digest.hexdigest(),
        "databases": databases,
        "concepts": concepts,
        "nodes": len(nodes),
        "relationships": len(relationships),
    }
    return GraphScope(preview, nodes, relationships, bool(endpoints.difference(nodes)))
