"""DDL 解析器产生的批内编号不得直接作为持久知识库 ID。"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field

from core.database_id import same_database_id
from core.knowledge.graph_scope import GraphConflict

from .ddl_diff import DDLDiff, compare_ddl, read_ddl_nodes
from .models import SchemaExtractResult


@dataclass(frozen=True)
class DDLTarget:
    name: str
    database_id: str | int | None
    previous_digest: str | None
    digest: str
    revision: str
    diff: DDLDiff | None = field(default=None, repr=False)

    @property
    def needs_confirmation(self):
        return self.database_id is not None and (
            self.previous_digest != self.digest or bool(self.diff and self.diff.changed)
        )


_QUERY = """
    MATCH (d:Database)
    WHERE d.name IN $names
    WITH d ORDER BY elementId(d)
    {lock}
    RETURN elementId(d) AS uid, d.id AS node_id, d.source AS source,
           toString(d.updated_at) AS updated_at, toString(d.created_at) AS created_at,
           d.lineage_revision AS lineage_revision, d.name AS name, d.database_id AS database_id, d.db_type AS dialect,
           d.ddl_digest AS digest, coalesce(d.snapshot_managed, false) AS managed,
           properties(d) AS attributes
    ORDER BY name
"""


def plan_ddl(client, result: SchemaExtractResult, *, lock=False) -> tuple[DDLTarget, ...]:
    """相同名称只用于提示冲突，已有 DDL 库还需核对来源、方言与用户确认。"""
    names = [db.name for db in result.databases]
    if len(set(names)) != len(names) or any(not n.strip() for n in names):
        raise GraphConflict("DDL 数据库名称为空或重复。")
    rows = client.execute_query(
        _QUERY.format(lock="SET d.name = d.name" if lock else ""),
        {"names": names}, raise_on_error=True,
    )
    existing = {row["name"]: row for row in rows}
    if len(existing) != len(rows) or len({row["database_id"] for row in rows}) != len(rows):
        raise GraphConflict("存在同名知识库，无法确定 DDL 更新目标。")
    dialects = {db.name: db.db_type for db in result.databases}
    for name, current in existing.items():
        key = current.get("database_id")
        if (current["managed"] or current["dialect"] != dialects.get(name)
                or (current.get("node_id") is not None and not same_database_id(current["node_id"], key))
                or current.get("source") not in (None, "ddl", "offline")
                or not (type(key) is int or (isinstance(key, str) and key.startswith("ddl:")))):
            raise GraphConflict("同名库属于其他来源、方言或受管快照，请更换 DDL 数据库名称。")
    nodes = read_ddl_nodes(client, existing, lock=lock)
    targets = []
    for db in result.databases:
        current = existing.get(db.name, {})
        key = current.get("database_id")
        # 忽略抽取时的临时编号。纳入建库和建表语句，更新须对当前上传内容重新确认。
        statements = [db.db_type, db.name, db.create_statement]
        statements.extend(t.create_statement for t in result.tables if t.database == db.name)
        digest = hashlib.sha256(json.dumps(statements, ensure_ascii=False).encode()).hexdigest()
        diff, revision = compare_ddl(result, current, nodes[db.name]) if current else (None, "")
        targets.append(DDLTarget(db.name, key, current.get("digest"), digest, revision, diff))
    return tuple(targets)


def bind_ddl(client, result: SchemaExtractResult, reviewed: tuple[DDLTarget, ...] | None):
    """在写事务内核对目标，保留已有库和对话的 ID。新库不复用被清空过的编号。"""
    current = plan_ddl(client, result, lock=True)
    if reviewed is not None and current != reviewed:
        raise GraphConflict("知识库目标或 DDL 已变化，请重新核对后构建。")
    if reviewed is None and any(t.needs_confirmation for t in current):
        raise GraphConflict("同名知识库已存在，请在构建页面确认更新范围。")
    bound = result.model_copy(deep=True)
    ids = {}
    for db, target in zip(bound.databases, current, strict=True):
        key = target.database_id if target.database_id is not None else f"ddl:{uuid.uuid4().hex}"
        db.id = db.database_id = ids[db.name] = key
        db.properties["ddl_digest"] = target.digest
    for table in bound.tables:
        table.database_id = ids[table.database]
    for rel in bound.relationships:
        rel.from_database_id = ids[rel.from_database]
        rel.to_database_id = ids[rel.to_database]
    return bound
