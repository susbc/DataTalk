"""命名连接的增量同步。图谱节点只按版本化的库 ID 和唯一的包含关系认领。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .manager import LiveDbError

if TYPE_CHECKING:
    from .metadata_builder import LiveBuildTarget


@dataclass(frozen=True)
class LiveFieldChange:
    table: str
    column: str | None
    field: str
    before: str
    after: str


@dataclass(frozen=True)
class LiveSyncPreview:
    target: LiveBuildTarget
    added_tables: tuple[str, ...]
    updated_tables: tuple[str, ...]
    missing_tables: tuple[str, ...]
    added_columns: tuple[tuple[str, str], ...]
    updated_columns: tuple[tuple[str, str], ...]
    missing_columns: tuple[tuple[str, str], ...]
    lineage_count: int
    changes: tuple[LiveFieldChange, ...]
    warnings: tuple[str, ...]
    revision: str
    affected_relations: tuple[tuple[str, str, str], ...] = ()

    @property
    def can_retire(self) -> bool:
        return bool(self.missing_tables or self.missing_columns) and not self.warnings


_FIELDS = {
    "database": "物理库", "description": "说明", "is_view": "视图",
    "data_type": "类型", "is_primary_key": "主键", "is_nullable": "可为空",
    "is_partition": "分区键", "default_value": "默认值", "schema_retired": "已退役",
}
_TABLE_FIELDS = ("database", "description", "is_view")
_COLUMN_FIELDS = ("data_type", "description", "is_primary_key", "is_nullable", "is_partition", "default_value")


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _display(field: str, value, *, after=False) -> str:
    if value is None:
        return "无"
    if field == "default_value":
        return "已设置（新）" if after else "已设置（原）"
    if isinstance(value, bool):
        return "是" if value else "否"
    text = str(value)
    return text if len(text) <= 120 else text[:119] + "…"


def source_nodes(result) -> dict:
    """按物理名称稳定排序。只比较构建器负责的属性，保留手工标注。"""
    nodes = {}
    for table in result.tables:
        if not table.name.strip() or (table.name,) in nodes:
            raise LiveDbError("源库返回了空白或重复表名，无法确认结构。")
        nodes[table.name,] = {key: getattr(table, key) for key in _TABLE_FIELDS}
        if table.properties.get("comment_unavailable"):
            nodes[table.name,].pop("description")
        for column in table.columns:
            key = (table.name, column.name)
            if not column.name.strip() or key in nodes:
                raise LiveDbError("源库返回了空白或重复字段名，无法确认结构。")
            nodes[key] = {prop: getattr(column, prop) for prop in _COLUMN_FIELDS}
            if column.properties.get("comment_unavailable"):
                nodes[key].pop("description")
    return dict(sorted(nodes.items()))


def source_revision(result) -> str:
    return _digest([result.databases[0].database_id, list(source_nodes(result).items()),
                    result.metadata.get("reflection_warnings", [])])


def read_nodes(client, database_id: str, *, tx=None, lock=False) -> dict:
    """同时检查 MERGE 键和实际父节点，排除手工血缘节点并阻止认领共享节点。"""
    locking = "WITH n ORDER BY elementId(n) SET n.name = n.name WITH n" if lock else ""
    query = f"""
        MATCH (n:Table|Column {{database_id: $database_id}})
        {locking}
        OPTIONAL MATCH (p)-[r:HAS_TABLE|HAS_COLUMN|CONTAINS|BELONGS_TO]-(n)
        WHERE (n:Table AND p:Database AND startNode(r) = p AND type(r) IN ['HAS_TABLE','CONTAINS'])
           OR (n:Column AND p:Table AND (
                (startNode(r) = p AND type(r) IN ['HAS_COLUMN','CONTAINS'])
                OR (startNode(r) = n AND type(r) = 'BELONGS_TO')))
        WITH n, collect(DISTINCT p) AS parents, collect(DISTINCT type(r)) AS kinds
        RETURN elementId(n) AS uid, n:Column AS is_column, properties(n) AS props, kinds,
               [p IN parents | [elementId(p), p.database_id, p.name]] AS parents,
               [(n)-[edge:DERIVES_TO|DEPENDS_ON|READS|WRITES|CONNECTS|REFERENCES|MAPPED_TO|RELATED_TO]-() |
                 {{uid: elementId(edge), kind: type(edge), attrs: properties(edge),
                   from_id: elementId(startNode(edge)), to_id: elementId(endNode(edge))}}] AS edges
    """
    params = {"database_id": database_id}
    rows = tx.run(query, params).data() if tx is not None else client.execute_query(query, params, True)
    nodes = {}
    for row in rows:
        p = row["props"]
        key = (p.get("table_name"), p.get("name")) if row["is_column"] else (p.get("name"),)
        if not all(isinstance(k, str) and k.strip() for k in key) or key in nodes:
            raise LiveDbError("图谱中存在缺失或重复的表、字段标识，已停止同步。")
        parents = row["parents"]
        if (len(parents) != 1 or parents[0][1] != database_id
                or (len(key) == 2 and parents[0][2] != key[0])
                or p.get("snapshot_managed") or p.get("schema_owner") not in (None, database_id)):
            raise LiveDbError("图谱对象归属不唯一、由快照管理或与其他库共享，已停止同步。")
        # 旧命名连接写入 HAS_TABLE/HAS_COLUMN 并设置物理键，血缘加载器使用独立 id 和 CONTAINS。
        required = "HAS_COLUMN" if row["is_column"] else "HAS_TABLE"
        legacy = (p.get("id") is None and p.get("updated_at") is not None
                  and not p.get("create_statement")
                  and (("data_type" in p and "is_primary_key" in p) if row["is_column"]
                       else ("database" in p and "is_view" in p)))
        owned = required in row["kinds"] and (p.get("schema_owner") == database_id or legacy)
        nodes[key] = {
            "uid": row["uid"], "props": p, "owned": owned,
            "parent": parents[0][0], "kinds": sorted(row["kinds"]),
            "edges": sorted(row["edges"], key=lambda e: e["uid"]),
        }
    for key, node in nodes.items():
        if len(key) == 2:
            parent = nodes.get(key[:1])
            if not parent or parent["uid"] != node["parent"]:
                raise LiveDbError("图谱字段与所属表不一致，已停止同步。")
            node["owned"] = node["owned"] and parent["owned"]
    return dict(sorted(nodes.items()))


def _affected_edges(nodes, missing):
    if not missing:
        return ()
    affected = {edge["uid"]: edge for key in missing for edge in nodes[key]["edges"]}
    # CONNECTS 的两个字段保存在表关系上，不直接与 Column 节点相连。
    removed = {}
    for key in missing:
        if len(key) == 2:
            removed.setdefault(key[0], set()).add(key[1])
    for table, names in removed.items():
        node = nodes[table,]
        for edge in node["edges"]:
            if edge["kind"] == "CONNECTS" and any(
                edge[f"{side}_id"] == node["uid"] and edge["attrs"].get(f"{side}_column") in names
                for side in ("from", "to")
            ):
                affected[edge["uid"]] = edge

    # 只展示预览范围内的端点。不能将库外节点、原始关系属性或内部 ID 传入页面。
    endpoints = {node["uid"]: key for key, node in nodes.items()}

    def endpoint(edge, side):
        key = endpoints.get(edge.get(f"{side}_id"))
        if not key:
            return ""
        if edge["kind"] == "CONNECTS" and len(key) == 1:
            column = edge["attrs"].get(f"{side}_column")
            if isinstance(column, str) and (*key, column) in nodes:
                key = (*key, column)
        return ".".join(key)

    return tuple(sorted((endpoint(edge, "from"), edge["kind"], endpoint(edge, "to"))
                        for edge in affected.values()))


def _planned_fields(result, nodes):
    warnings = list(result.metadata.get("reflection_warnings", []))
    if not result.tables:
        warnings.append("源库未返回任何业务表，无法判断是否有权限变化，已暂停退役。")
    elif any(not t.columns for t in result.tables):
        warnings.append("部分表没有返回字段，请核对读取权限，已暂停退役。")
    source = source_nodes(result)
    if warnings:
        warnings.append("读取不完整，本次只补充新增对象，保留已有定义。")
        for key in source.keys() & nodes.keys():
            source[key] = {}
    return source, tuple(warnings)


def make_preview(target, result, nodes: dict) -> LiveSyncPreview:
    source, warnings = _planned_fields(result, nodes)
    added = sorted(source.keys() - nodes.keys())
    updated = []
    changes = []
    for key, fields in source.items():
        if key not in nodes:
            continue
        if not nodes[key]["owned"]:
            raise LiveDbError("源库表或字段与手工图谱对象重名，无法安全合并。")
        if warnings:
            continue
        old = nodes[key]["props"]
        modified = False
        for field, new in {**fields, "schema_retired": False}.items():
            prior = old.get(field, False if field == "schema_retired" else None)
            if prior == new:
                continue
            modified = True
            changes.append(LiveFieldChange(
                key[0], key[1] if len(key) == 2 else None, _FIELDS[field],
                _display(field, prior), _display(field, new, after=True),
            ))
        if modified:
            updated.append(key)
    missing = [k for k, n in nodes.items()
               if n["owned"] and k not in source and not n["props"].get("schema_retired")]
    revision = _digest([target.revision, source_revision(result), list(nodes.items())])
    affected = _affected_edges(nodes, missing)
    return LiveSyncPreview(
        target, *(tuple(k[0] for k in keys if len(k) == 1) for keys in (added, updated, missing)),
        *(tuple(k for k in keys if len(k) == 2) for keys in (added, updated, missing)),
        len(affected), tuple(changes), warnings, revision, affected,
    )


def _write(tx, query, params, count):
    if count and tx.run(query, params).single(strict=True)["count"] != count:
        raise LiveDbError("图谱同步写入数量与预览不符，已停止同步。")


def _verify_after(source, before, after, changed, retired):
    """逐一核对新增、更新、保留和退役对象。相同数量不能证明归属正确。"""
    if set(after) != set(source).union(before):
        raise LiveDbError("图谱同步后的表或字段集合与预览不一致。")
    for key, node in after.items():
        props = node["props"]
        if key in before:
            prior = before[key]
            if any(node[field] != prior[field] for field in ("uid", "parent", "kinds", "edges")):
                raise LiveDbError("图谱同步期间对象、归属或关联关系已变化。")
            expected = dict(prior["props"])
            if key not in changed and expected != props:
                raise LiveDbError("图谱同步期间保留对象发生变化。")
            if key in changed:
                expected.update(source.get(key, {}))
                expected.update(schema_retired=key in retired, schema_owner=props["database_id"])
                expected["updated_at"] = props.get("updated_at")
                if {k: v for k, v in expected.items() if v is not None} != props:
                    raise LiveDbError("图谱同步后的属性与预览不一致。")
        if source.get(key):
            if (not node["owned"] or props.get("schema_retired")
                    or any(props.get(k) != v for k, v in source[key].items())):
                raise LiveDbError("图谱同步后表或字段属性与源库不一致。")
            if key not in before and props.get("schema_owner") != props["database_id"]:
                raise LiveDbError("新增图谱对象未正确绑定来源。")


def apply_sync(tx, client, result, before, preview: LiveSyncPreview, *, retire_missing: bool) -> dict:
    """仅处理有差异的物理节点，不重建、删除节点或覆盖任何血缘边。"""
    target = preview.target
    source, _ = _planned_fields(result, before)
    db_id = target.database_id
    retired = set()
    if retire_missing:
        retired = {(name,) for name in preview.missing_tables} | set(preview.missing_columns)
    changed = {(name,) for name in preview.updated_tables} | set(preview.updated_columns) | retired
    tables = [dict(name=k, props=source[k,]) for k in preview.added_tables]
    columns = [dict(table_name=t, name=c, props=source[t, c]) for t, c in preview.added_columns]
    updates = [
        dict(uid=before[key]["uid"], props=source.get(key, {}), retired=key in retired)
        for key in sorted(changed)
    ]
    _write(tx, """
        MATCH (d:Database {database_id: $db})
        UNWIND $rows AS row
        CREATE (d)-[:HAS_TABLE]->(n:Table {database_id: $db, name: row.name})
        SET n += row.props, n.updated_at = datetime(), n.schema_owner = $db, n.schema_retired = false
        RETURN count(n) AS count
    """, {"db": db_id, "rows": tables}, len(tables))
    _write(tx, """
        UNWIND $rows AS row
        MATCH (t:Table {database_id: $db, name: row.table_name})
        CREATE (t)-[:HAS_COLUMN]->(n:Column {database_id: $db, table_name: row.table_name, name: row.name})
        SET n += row.props, n.updated_at = datetime(), n.schema_owner = $db, n.schema_retired = false
        RETURN count(n) AS count
    """, {"db": db_id, "rows": columns}, len(columns))
    _write(tx, """
        UNWIND $rows AS row
        MATCH (n) WHERE elementId(n) = row.uid AND n.database_id = $db
        SET n += row.props, n.updated_at = datetime(), n.schema_owner = $db,
            n.schema_retired = row.retired
        RETURN count(n) AS count
    """, {"db": db_id, "rows": updates}, len(updates))

    summary = (
        f"表新增 {len(tables)}、更新 {len(preview.updated_tables)}、缺失 {len(preview.missing_tables)}；"
        f"字段新增 {len(columns)}、更新 {len(preview.updated_columns)}、缺失 {len(preview.missing_columns)}；"
        f"退役 {len(retired)} 项，关联关系 {preview.lineage_count} 条"
    )
    if preview.warnings:
        summary = "反射不完整，已保留原有定义。" + summary
    db = result.databases[0]
    _write(tx, """
        MATCH (d:Database {database_id: $db})
        SET d.name = $name, d.description = coalesce(d.description, $description),
            d.db_type = $dialect, d.db_language = 'SQL', d.updated_at = datetime(),
            d.schema_source = 'named_live_db', d.schema_synced_at = datetime(),
            d.schema_revision = $revision, d.schema_diff_summary = $summary
        RETURN count(d) AS count
    """, {"db": db_id, "name": target.name, "description": db.description,
          "dialect": db.db_type, "revision": source_revision(result), "summary": summary}, 1)

    after = read_nodes(client, db_id, tx=tx)
    _verify_after(source, before, after, changed, retired)
    counts = {"databases": 1, "tables": len(result.tables), "columns": len(source) - len(result.tables)}
    return {
        "extract": counts, "verified": dict(counts), "relationships": 0,
        "load": {"databases": 1, "tables": len(tables) + len(preview.updated_tables),
                 "columns": len(columns) + len(preview.updated_columns),
                 "relationships": 0, "concepts": 0},
        "retired": len(retired),
    }
