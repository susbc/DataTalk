"""单库 JOIN 审核。推荐只读，提交时再锁定端点、复核业务键和图谱归属。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from uuid import uuid4

from . import details
from .graph_scope import GraphConflict, LOCK_SCHEMA_NODES
from .join_discovery import Candidate, discover, manual_candidate
from .visibility import ACTIVE_JOIN

MAX_JOINS = 20
JOIN_TYPES = ("INNER JOIN", "LEFT JOIN")
_CHANGED = "连接、表结构或关系已变化，请刷新并重新核对 JOIN。"
_INVALID = "仅支持在同一知识库内为不同表选择有效的单字段关联。"
_DUPLICATE = "同一对表一次只能确认一条关联，请先核实实际业务键。"
_MANAGED = "受管知识库请在原始数据源中维护关联。"

_CREATE = """
    UNWIND $rows AS row
    MATCH (a:Table), (b:Table)
    WHERE elementId(a) = row.a AND elementId(b) = row.b
      AND NOT EXISTS { MATCH (a)-[:CONNECTS]-(b) }
    CREATE (a)-[r:CONNECTS]->(b)
    SET r.from_column = row.left, r.to_column = row.right, r.join_type = $join_type,
        r.relationship_type = 'JOIN', r.source = 'manual_review', r.review_id = row.review_id,
        r.weight = 1.0, r.occurrence_count = 1, r.updated_at = datetime(),
        r.is_current = true, r.schema_retired = false
    RETURN count(r) AS written
"""
_VERIFY = f"""
    UNWIND $rows AS row
    MATCH (t1:Table)-[r:CONNECTS]->(t2:Table)
    WHERE elementId(t1) = row.a AND elementId(t2) = row.b AND r.review_id = row.review_id
      AND r.from_column = row.left AND r.to_column = row.right AND ({ACTIVE_JOIN})
    RETURN count(r) AS written
"""
_REVOKE = """
    MATCH (a:Table)-[r:CONNECTS]->(b:Table)
    WHERE elementId(a) = $a AND elementId(b) = $b AND elementId(r) = $uid
      AND r.source = 'manual_review' AND r.review_id = $review_id
      AND r.from_column = $left AND r.to_column = $right AND r.join_type = $join_type
      AND NOT coalesce(r.snapshot_managed, false)
    DELETE r RETURN count(*) AS written
"""


@dataclass(frozen=True)
class Reviewed:
    from_table: str
    from_column: str
    to_table: str
    to_column: str
    join_type: str
    uid: str
    review_id: str


@dataclass(frozen=True)
class Plan:
    database_id: str | int
    revision: str
    uids: tuple[str, ...]
    joins: tuple[Candidate, ...] = ()
    join_type: str = ""
    revoke: Reviewed | None = None


def managed(data):
    return bool(data.get("snapshot_id") or data.get("snapshot_managed") or "git_semantic_model" in (
        data.get("source"), data.get("source_type"), data.get("schema_source")))


def revision(client, data) -> str:
    """关系集合返回顺序不固定。绑定当前驱动和详情快照，不保存连接信息。"""
    def ordered(node):
        props = {k: v for k, v in node.items() if k not in ("links", "columns", "tables")}
        props["links"] = sorted(node.get("links", []), key=lambda r: str(r.get("uid")))
        return props

    snapshot = [id(client), id(client.driver), client.uri, client.database, client.user, ordered(data)]
    for table in data["tables"]:
        snapshot.append([ordered(table), [ordered(col) for col in table["columns"]]])
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, default=str).encode()).hexdigest()


def reviewed(data) -> list[Reviewed]:
    """只允许撤销此入口创建、仍带原审核标识的关系，不删除导入或历史学习关系。"""
    by_id = {t["uid"]: t for t in data["tables"]}
    result = []
    for t in data["tables"]:
        for link in t.get("links", []):
            target = by_id.get(link["target"])
            rid = link.get("review_id")
            if (not target or link["kind"] != "CONNECTS" or link.get("source") != "manual_review"
                    or not isinstance(rid, str) or not re.fullmatch("[0-9a-f]{32}", rid)
                    or link.get("join_type") not in JOIN_TYPES or not link.get("uid")
                    or not all(isinstance(link.get(k), str) and link[k] for k in ("from_column", "to_column"))):
                continue
            result.append(Reviewed(t["name"], link["from_column"], target["name"], link["to_column"],
                                   link["join_type"], link["uid"], rid))
    return sorted(result, key=lambda r: (r.from_table, r.to_table, r.uid))


def _objects(data, edge):
    for name, field in ((edge.from_table, edge.from_column), (edge.to_table, edge.to_column)):
        tables = [t for t in data["tables"] if t["name"] == name]
        if len(tables) != 1:
            raise GraphConflict(_INVALID)
        table, = tables
        columns = [c for c in table["columns"] if c["name"] == field]
        if (table.get("detached") is not False or not details.belongs_to(table, data["database_id"])
                or len(columns) > 1 or (not columns and not isinstance(edge, Reviewed))):
            raise GraphConflict(_INVALID)
        if any(node.get("snapshot_managed") for node in (table, *columns)):
            raise GraphConflict(_MANAGED)
        yield table, columns


def prepare(client, data, joins=(), join_type="", *, revoke=None) -> Plan:
    if managed(data):
        raise GraphConflict(_MANAGED)
    db = data["database_id"]
    if not details.valid_database_id(db) or not data.get("uid") or not details.display_text(data, "name"):
        raise GraphConflict(_INVALID)
    if revoke is not None:
        if joins or join_type or not isinstance(revoke, Reviewed) or revoke not in reviewed(data):
            raise GraphConflict(_CHANGED)
        edges = (revoke,)
    else:
        if (not isinstance(joins, (list, tuple)) or not 1 <= len(joins) <= MAX_JOINS
                or join_type not in JOIN_TYPES or not all(isinstance(edge, Candidate) for edge in joins)):
            raise GraphConflict(_INVALID)
        manual = len(joins) == 1 and "manual_key" in joins[0].reasons
        if manual:
            edge = joins[0]
            if edge != manual_candidate(data, edge.from_table, edge.from_column, edge.to_table, edge.to_column):
                raise GraphConflict(_CHANGED)
        else:
            candidates = set(discover(data))
            if any(edge not in candidates for edge in joins):
                raise GraphConflict(_CHANGED)
        edges = joins
    pairs = set()
    uids = {data["uid"]}
    for edge in edges:
        pair = frozenset((edge.from_table, edge.to_table))
        if pair in pairs:
            raise GraphConflict(_DUPLICATE)
        pairs.add(pair)
        for table, columns in _objects(data, edge):
            uids.update(n["uid"] for n in (table, *columns))
    if not all(isinstance(uid, str) and uid.strip() for uid in uids):
        raise GraphConflict(_INVALID)
    return Plan(db, revision(client, data), tuple(sorted(uids)), tuple(joins), join_type, revoke)


def save(client, plan: Plan) -> int:
    if not isinstance(plan, Plan):
        raise GraphConflict(_INVALID)

    def write(tx):
        if tx.run(LOCK_SCHEMA_NODES, {"uids": list(plan.uids)}).single(strict=True)["locked"] != len(plan.uids):
            raise GraphConflict(_CHANGED)
        current = details.load_details(client, plan.database_id, tx=tx)
        if prepare(client, current, plan.joins, plan.join_type, revoke=plan.revoke) != plan:
            raise GraphConflict(_CHANGED)
        ids = {t["name"]: t["uid"] for t in current["tables"]}

        def row(edge):
            return dict(a=ids[edge.from_table], b=ids[edge.to_table],
                        left=edge.from_column, right=edge.to_column)

        if plan.revoke:
            edge = plan.revoke
            params = dict(row(edge), uid=edge.uid, review_id=edge.review_id, join_type=edge.join_type)
            if tx.run(_REVOKE, params).single(strict=True)["written"] != 1:
                raise GraphConflict(_CHANGED)
            return 1
        rows = [dict(row(edge), review_id=uuid4().hex) for edge in plan.joins]
        if tx.run(_CREATE, {"rows": rows, "join_type": plan.join_type}).single(strict=True)["written"] != len(rows):
            raise GraphConflict(_CHANGED)
        if tx.run(_VERIFY, {"rows": rows}).single(strict=True)["written"] != len(rows):
            raise GraphConflict(_CHANGED)
        return len(rows)

    return client.execute_write_transaction(write)
