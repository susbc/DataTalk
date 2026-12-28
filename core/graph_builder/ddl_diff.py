"""DDL 合并前按实际写入键和图谱归属核对目标，只向页面返回脱敏的结构差异。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from sqlglot import exp

from core.database_id import same_database_id
from core.knowledge.graph_scope import GraphConflict

from .models import SchemaExtractResult


@dataclass(frozen=True)
class DDLChange:
    table: str
    column: str
    field: str
    before: str
    after: str


@dataclass(frozen=True, order=True)
class DDLRelation:
    start: tuple[str, ...]
    kind: str
    end: tuple[str, ...]

    def impact(self, joins: set, pairs: set) -> str:
        if self.kind == "CONNECTS" and self.start and self.end:
            if (self.start, self.end) in joins:
                return "更新 JOIN 属性并重算权重"
            if (self.start[0], self.end[0]) in pairs:
                return "仅重算权重"
        return "保留"


@dataclass(frozen=True)
class DDLDiff:
    added_tables: tuple[str, ...]
    updated_tables: tuple[str, ...]
    retained_tables: tuple[str, ...]
    added_columns: tuple[tuple[str, str], ...]
    updated_columns: tuple[tuple[str, str], ...]
    retained_columns: tuple[tuple[str, str], ...]
    changes: tuple[DDLChange, ...]
    relations: tuple[DDLRelation, ...]

    @property
    def changed(self) -> bool:
        return bool(self.added_tables or self.added_columns or self.retained_tables
                    or self.retained_columns or self.changes)


# 按持久 ID 查询 MERGE 会命中的对象，并沿图谱父子边查询实际成员，两者必须一致。
# 血缘专用节点可能只有 id 没有 database_id，可以保留，不能按同名表或字段重新认领。
_NODES = """
    UNWIND $ddl_targets AS target
    CALL {
        WITH target
        MATCH (n:Table {database_id: target.database_id})
        RETURN n
        UNION
        WITH target
        MATCH (n:Column {database_id: target.database_id})
        RETURN n
        UNION
        WITH target
        MATCH (d:Database {database_id: target.database_id})-[:HAS_TABLE|CONTAINS]->(t:Table)
        OPTIONAL MATCH (t)-[r:HAS_COLUMN|CONTAINS|BELONGS_TO]-(c:Column)
        WHERE (startNode(r) = t AND type(r) IN ['HAS_COLUMN', 'CONTAINS'])
           OR (endNode(r) = t AND type(r) = 'BELONGS_TO')
        UNWIND [t, c] AS n
        WITH n WHERE n IS NOT NULL
        RETURN n
    }
    WITH DISTINCT target, n
    %s
    OPTIONAL MATCH (n)-[e]-(peer)
    %s
    WITH target, n, collect(CASE WHEN e IS NOT NULL THEN {
        uid: elementId(e), kind: type(e), props: properties(e), peer: labels(peer),
        start: elementId(startNode(e)), end: elementId(endNode(e))
    } END) AS edges
    RETURN target.name AS database, elementId(n) AS uid, labels(n) AS labels,
           properties(n) AS props, edges
"""
# 属性变化也要参与复核。与其他图谱工作流一样，按稳定顺序先获得写锁再读取属性。
_LOCK_NODES = "ORDER BY elementId(n) SET n.name = n.name WITH target, n"
_LOCK_EDGES = """
    WITH target, n, e, peer ORDER BY elementId(e)
    FOREACH (_ IN CASE WHEN e IS NULL THEN [] ELSE [1] END | SET e.weight = e.weight)
"""
_BAD_OWNER = "DDL 目标表或字段归属不唯一、与其他库共享或由其他来源管理，已停止合并。"
_FIELDS = {
    "database": "物理库", "description": "说明", "name_cn": "中文名", "is_view": "视图",
    "create_statement": "DDL 定义", "data_type": "类型", "is_primary_key": "主键",
    "is_nullable": "可为空", "is_partition": "分区键", "default_value": "默认值",
}
_TABLE_FIELDS = ("database", "description", "name_cn", "is_view", "create_statement")
_COLUMN_FIELDS = ("name_cn", "description", "data_type", "is_primary_key", "is_nullable",
                  "is_partition", "default_value")
_TYPES = {t.value for t in exp.DataType.Type} | {"INTEGER", "VARCHAR2", "NUMBER", "SERIAL", "BIGSERIAL"}
_RELATIONS = {"CONNECTS", "DERIVES_TO", "DEPENDS_ON", "READS", "WRITES", "MAPPED_TO", "RELATED_TO", "REFERENCES"}


def _display(field: str, value, *, after=False) -> str:
    """只公开类型与布尔标记。默认值、注释、中文名和 SQL 只显示是否设置。"""
    if value is None:
        return "无"
    if isinstance(value, bool):
        return "是" if value else "否"
    if field == "data_type" and isinstance(value, str):
        match = re.fullmatch(r"([A-Z0-9_]+)(?:\(\d+(?:, *\d+)?\))?", value.upper())
        if match and match[1] in _TYPES:
            return value
    return "已设置（新）" if after else "已设置（原）"


def read_ddl_nodes(client, existing: dict, *, lock: bool) -> dict:
    if not existing:
        return {}
    targets = [{"name": name, "database_id": db["database_id"]} for name, db in existing.items()]
    query = _NODES % ((_LOCK_NODES, _LOCK_EDGES) if lock else ("", ""))
    rows = client.execute_query(query, {"ddl_targets": targets}, raise_on_error=True)
    grouped = {name: {} for name in existing}
    for row in rows:
        group = grouped.get(row.get("database"))
        if group is None or not row.get("uid") or row["uid"] in group:
            raise GraphConflict(_BAD_OWNER)
        row["labels"] = sorted(row["labels"])
        row["edges"] = sorted(row["edges"], key=lambda edge: edge["uid"])
        for edge in row["edges"]:
            edge["peer"] = sorted(edge["peer"])
        group[row["uid"]] = row
    return grouped


def _owner(row, *, table):
    parents = set()
    for edge in row["edges"]:
        if table:
            if ("Database" in edge["peer"] and edge["kind"] in ("HAS_TABLE", "CONTAINS")
                    and edge["end"] == row["uid"]):
                parents.add(edge["start"])
        elif "Table" in edge["peer"]:
            if edge["kind"] in ("HAS_COLUMN", "CONTAINS") and edge["end"] == row["uid"]:
                parents.add(edge["start"])
            if edge["kind"] == "BELONGS_TO" and edge["start"] == row["uid"]:
                parents.add(edge["end"])
    if len(parents) != 1:
        raise GraphConflict(_BAD_OWNER)
    return parents.pop()


def _index(current: dict, rows: dict, source: dict) -> dict:
    nodes = {}
    for row in rows.values():
        props = row["props"]
        table = "Table" in row["labels"]
        if (table == ("Column" in row["labels"]) or props.get("snapshot_managed")
                or not isinstance(props.get("name"), str) or not props["name"].strip()):
            raise GraphConflict(_BAD_OWNER)
        for field in ("database_id", "schema_owner"):
            if props.get(field) is not None and not same_database_id(props[field], current["database_id"]):
                raise GraphConflict(_BAD_OWNER)
        owner = _owner(row, table=table)
        if table:
            if owner != current.get("uid"):
                raise GraphConflict(_BAD_OWNER)
            key = (props["name"],)
        else:
            parent = rows.get(owner)
            if not parent or "Table" not in parent["labels"]:
                raise GraphConflict(_BAD_OWNER)
            table_name = parent["props"].get("name")
            if props.get("table_name") not in (None, table_name):
                raise GraphConflict(_BAD_OWNER)
            key = (table_name, props["name"])
        if key in nodes or (key in source and (
                props.get("database_id") is None or (not table and props.get("table_name") is None))):
            raise GraphConflict(_BAD_OWNER)
        nodes[key] = row
    return nodes


def _relations(nodes: dict, source: dict) -> tuple[DDLRelation, ...]:
    identifiers = {node["uid"]: key for key, node in nodes.items()}
    edges = {edge["uid"]: edge for node in nodes.values() for edge in node["edges"]
             if edge["kind"] in _RELATIONS}

    def endpoint(edge, side):
        key = identifiers.get(edge[side], ())
        if len(key) == 1 and edge["kind"] == "CONNECTS":
            field = edge["props"].get("from_column" if side == "start" else "to_column")
            if isinstance(field, str) and ((*key, field) in nodes or (*key, field) in source):
                return (*key, field)
        return key  # 不返回外部数据库的节点名、内部 ID 或关系属性。

    return tuple(sorted(DDLRelation(endpoint(e, "start"), e["kind"], endpoint(e, "end"))
                        for e in edges.values()))


def compare_ddl(result: SchemaExtractResult, current: dict, rows: dict) -> tuple[DDLDiff, str]:
    source = {}
    for table in result.tables:
        if table.database != current["name"]:
            continue
        source[table.name,] = {f: getattr(table, f) for f in _TABLE_FIELDS}
        for column in table.columns:
            source[table.name, column.name] = {f: getattr(column, f) for f in _COLUMN_FIELDS}

    nodes = _index(current, rows, source)
    added = sorted(source.keys() - nodes.keys())
    retained = sorted(nodes.keys() - source.keys())
    updated, changes = [], []
    for key in sorted(source.keys() & nodes.keys()):
        before = nodes[key]["props"]
        for field, new in source[key].items():
            old = before.get(field)
            if type(old) is type(new) and old == new:
                continue
            if not updated or updated[-1] != key:
                updated.append(key)
            changes.append(DDLChange(
                key[0], key[1] if len(key) > 1 else "", _FIELDS[field],
                _display(field, old), _display(field, new, after=True),
            ))
    difference = DDLDiff(
        *(tuple(k[0] for k in keys if len(k) == 1) for keys in (added, updated, retained)),
        *(tuple(k for k in keys if len(k) == 2) for keys in (added, updated, retained)),
        tuple(changes), _relations(nodes, source),
    )
    # 预览只绑定结构，不绑定后续可独立勾选的 AI 建议和编译生成的 JOIN SQL。
    revision = hashlib.sha256(json.dumps(
        [current, rows, sorted(source.items())], sort_keys=True, default=str,
    ).encode()).hexdigest()
    return difference, revision
