"""只读知识库目录。概览只返回聚合数，按库查看时才读取表、字段和相邻边。"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone

from core.database_id import same_database_id
from core.knowledge import backup
from core.knowledge.graph_scope import GraphConflict


# 和 get_schema_metadata 使用相同的归属方向。旧库可仅有表的 database_id，
# 也可只有 CONTAINS。不同种类的包含边同时存在时，按节点而不是按路径计数。
_TABLES = """
    OPTIONAL MATCH (d:Database)-[:HAS_TABLE|CONTAINS]->(t)
    WITH t, collect(DISTINCT d) AS owners
    UNWIND CASE WHEN size(owners) = 0 THEN [null] ELSE owners END AS owner
    WITH t, owners, CASE WHEN owner IS NULL THEN t.database_id
                      ELSE coalesce(owner.database_id, owner.id) END AS db
    WITH t, db, size(owners) = 0 AS detached,
         coalesce(t.schema_retired, false) OR NOT coalesce(t.is_current, true) AS inactive,
         size(owners) <= 1 AND coalesce(t.name, '') <> ''
         AND (t.database_id IS NULL OR t.database_id = db)
         AND (t.schema_owner IS NULL OR t.schema_owner = db) AS valid
    OPTIONAL MATCH (t)-[r:HAS_COLUMN|CONTAINS|BELONGS_TO]-(c:Column)
    WHERE (type(r) = 'BELONGS_TO' AND endNode(r) = t)
       OR (type(r) <> 'BELONGS_TO' AND startNode(r) = t)
    WITH DISTINCT db, t, detached, valid, inactive, c
    WITH db, t, detached, valid, inactive, c,
         inactive OR coalesce(c.schema_retired, false) OR NOT coalesce(c.is_current, true) AS field_inactive,
         valid AND coalesce(c.name, '') <> ''
         AND (c.table_name IS NULL OR c.table_name = t.name)
         AND (c.database_id IS NULL OR c.database_id = db)
         AND (c.schema_owner IS NULL OR c.schema_owner = db)
         AND NOT EXISTS { MATCH (other:Table)-[:HAS_COLUMN|CONTAINS]->(c) WHERE other <> t }
         AND NOT EXISTS { MATCH (c)-[:BELONGS_TO]->(other:Table) WHERE other <> t }
         AS field_valid
"""

_DATABASE_INFO = """
    RETURN 'database' AS kind, coalesce(d.database_id, d.id) AS db,
           d{.name, .db_type, .db_language, .description, .schema_source, .source_type, .is_current, .schema_retired,
             .snapshot_managed, uid: elementId(d),
             .source, .ddl_digest, .schema_revision, .schema_diff_summary, .snapshot_id,
             .snapshot_captured_at, .semantic_version, .lineage_revision,
             schema_synced_at: toString(d.schema_synced_at),
             updated_at: toString(d.updated_at), created_at: toString(d.created_at)} AS info
"""

_OVERVIEW = "MATCH (d:Database)" + _DATABASE_INFO + """
    UNION ALL
    MATCH (t:Table)
""" + _TABLES + """
    RETURN 'counts' AS kind, db, {
        tables: count(DISTINCT t), columns: count(DISTINCT c),
        active_tables: count(DISTINCT CASE WHEN NOT inactive THEN t END),
        active_columns: count(DISTINCT CASE WHEN NOT field_inactive THEN c END),
        eligible_tables: count(DISTINCT CASE WHEN valid AND NOT inactive THEN t END),
        eligible_columns: count(DISTINCT CASE WHEN field_valid AND NOT field_inactive THEN c END),
        invalid_tables: count(DISTINCT CASE WHEN NOT valid THEN t END),
        invalid_columns: count(DISTINCT CASE WHEN NOT field_valid THEN c END),
        detached_tables: count(DISTINCT CASE WHEN detached THEN t END)
    } AS info
    UNION ALL
    MATCH (c:Column)
    WHERE NOT EXISTS { MATCH (:Table)-[:HAS_COLUMN|CONTAINS]->(c) }
      AND NOT EXISTS { MATCH (c)-[:BELONGS_TO]->(:Table) }
    RETURN 'orphans' AS kind, c.database_id AS db,
           {orphans: count(c), active_orphans: count(CASE WHEN NOT coalesce(c.schema_retired, false)
                                                       THEN c END)} AS info
"""


def valid_database_id(value) -> bool:
    return type(value) is int or (
        isinstance(value, str) and bool(value.strip()) and not value.startswith("live:")
    )


def join_column_type(column: dict) -> str:
    """与 SQL 图谱读取的 coalesce(c.type, c.data_type) 保持一致。"""
    return display_text(column, "type" if column.get("type") is not None else "data_type")


def belongs_to(obj: dict, database_id: int | str) -> bool:
    """旧节点可沿归属边继承 ID，若声明了属性则连类型也必须相同。"""
    return all(obj.get(key) is None or same_database_id(obj[key], database_id)
               for key in ("database_id", "schema_owner"))


def overview(client) -> list[dict]:
    """缺失或重复的库 ID 只报告异常，不作为详情、导出入口。"""
    rows = client.execute_query(_OVERVIEW, raise_on_error=True)
    counts = {}
    databases = []
    for row in rows:
        db = row["db"]
        # 图谱属性可能是非标数组、布尔或浮点数，不允许它们与合法 ID 合并。
        key = db if valid_database_id(db) else None
        if row["kind"] == "database":
            databases.append((key, row["info"]))
        else:
            counts.setdefault(key, {}).update(row["info"])
    occurrences = Counter(db for db, _ in databases)
    databases.extend((db, {}) for db in counts if db not in occurrences)
    result = []
    for db, metadata in databases:
        stats = Counter(counts.get(db, {}))
        stats["columns"] += stats["orphans"]
        stats["active_columns"] += stats["active_orphans"]
        stats["invalid_columns"] += stats["orphans"]
        selectable = db is not None and occurrences[db] == 1
        if not selectable:
            stats["eligible_tables"] = stats["eligible_columns"] = 0
        result.append(dict(metadata, database_id=db, selectable=selectable, counts=stats))
    return sorted(result, key=lambda d: (str(d.get("name") or ""), repr(d["database_id"])))


# 只投影用于搜索、结构导出及同库直接血缘的字段。目标只读内部标识，
# 端点不在当前库的边一律丢弃，不读取对端名称、SQL、表达式等属性。
_LINKS = """[(node)-[e:DERIVES_TO|DEPENDS_ON|CONNECTS|REFERENCES]->(target) |
    {target: elementId(target), kind: type(e), from_column: e.from_column, to_column: e.to_column,
     is_current: CASE WHEN e.schema_retired = true THEN false ELSE e.is_current END,
     uid: elementId(e), join_type: e.join_type,
     database_id: e.database_id, schema_owner: e.schema_owner,
     from_database_id: e.from_database_id, to_database_id: e.to_database_id,
     has_extra_condition: e.extra_condition IS NOT NULL AND coalesce(trim(toStringOrNull(e.extra_condition)), '?') <> '',
     source: CASE WHEN type(e) = 'CONNECTS' THEN e.source END,
     review_id: CASE WHEN type(e) = 'CONNECTS' AND e.source = 'manual_review' THEN e.review_id END,
     operation: coalesce(e.operation, e.dependency_type, e.relation_type, e.relationship_type)}]"""

_DETAILS = """
    MATCH (d:Database) WHERE coalesce(d.database_id, d.id) = $db
""" + _DATABASE_INFO + """
    UNION ALL
    MATCH (t:Table)
    WHERE t.database_id = $db OR EXISTS {
        MATCH (src:Database)-[:HAS_TABLE|CONTAINS]->(t)
        WHERE coalesce(src.database_id, src.id) = $db
    }
""" + _TABLES + """
    WHERE db = $db AND valid
    WITH db, t, inactive, detached,
         count(CASE WHEN NOT field_valid AND NOT field_inactive THEN c END) AS hidden_columns,
         collect(CASE WHEN field_valid THEN c{
        .name, .database_id, .schema_owner, .data_type, .type, .description, .comment, .is_primary_key, .is_nullable,
        .is_partition, .snapshot_managed, .table_name,
        .schema_retired, uid: elementId(c), inactive: field_inactive,
        links: """ + _LINKS.replace("(node)", "(c)") + """
    } END) AS columns
    RETURN 'table' AS kind, db, t{
        .name, .database_id, .schema_owner, .schema, .description, .comment, .is_view, .schema_retired,
        .snapshot_managed, physical_database: t.database,
        uid: elementId(t), inactive: inactive, columns: columns,
        detached: detached, hidden_columns: hidden_columns,
        links: """ + _LINKS.replace("(node)", "(t)") + """
    } AS info
"""


def load_details(client, database_id: int | str, *, tx=None) -> dict:
    if not valid_database_id(database_id):
        raise GraphConflict("无效的知识库 ID")
    params = {"db": database_id}
    rows = (client.execute_query(_DETAILS, params, raise_on_error=True)
            if tx is None else tx.run(_DETAILS, params).data())
    databases = [row["info"] for row in rows if row["kind"] == "database"]
    if len(databases) != 1 or any(not same_database_id(row["db"], database_id) for row in rows):
        raise GraphConflict("知识库不存在或归属不唯一")
    tables = sorted([r["info"] for r in rows if r["kind"] == "table"], key=lambda t: t["name"])
    objects = [obj for t in tables for obj in (t, *t["columns"])]
    if any(not belongs_to(obj, database_id) for obj in objects):
        raise GraphConflict("表或字段的库 ID 类型与归属不符")
    scope = {obj["uid"] for obj in objects}
    for obj in objects:
        obj["links"] = [edge for edge in obj["links"] if edge["target"] in scope]
    for table in tables:
        table["columns"].sort(key=lambda c: c["name"])
    return dict(databases[0], database_id=database_id, tables=tables)


def display_text(obj: dict, *fields: str) -> str:
    """优先使用源数据提供的非空文字，空白属性不遮住后备值。"""
    return next((obj[k].strip() for k in fields if isinstance(obj.get(k), str) and obj[k].strip()), "")


def matches_object(obj: dict, query: str) -> bool:
    needle = query.strip().casefold()
    return not needle or any(needle in str(obj.get(field) or "").casefold()
                             for field in ("name", "description", "comment", "data_type", "type"))


def search_tables(details: dict, query: str) -> list[dict]:
    return [
        table for table in details["tables"]
        if matches_object(table, query) or any(matches_object(c, query) for c in table["columns"])
    ]


def adjacent_links(details: dict, selected: dict) -> list[dict]:
    """只显示两端均在本库、且一端是所选表或其字段的关系。"""
    objects = {}
    retired = set()
    for table in details["tables"]:
        objects[table["uid"]] = (table, table["name"])
        for field in table["columns"]:
            objects[field["uid"]] = (field, f"{table['name']}.{field['name']}")
            if field["inactive"]:
                retired.add((table["uid"], field["name"]))
    focus = {selected["uid"], *(c["uid"] for c in selected["columns"])}
    links = []
    for uid, (obj, name) in objects.items():
        for link in obj["links"]:
            target = link["target"]
            if target not in objects or (uid not in focus and target not in focus):
                continue
            peer, peer_name = objects[target]
            direction = "internal" if uid in focus and target in focus else (
                "out" if uid in focus else "in"
            )
            retired_key = link["kind"] == "CONNECTS" and (
                (uid, link.get("from_column")) in retired or (target, link.get("to_column")) in retired
            )
            links.append(dict(source=name, target=peer_name, direction=direction,
                              kind=link["kind"], operation=link.get("operation"),
                              from_column=display_text(link, "from_column"), to_column=display_text(link, "to_column"),
                              join_type=display_text(link, "join_type"), origin=display_text(link, "source"),
                              inactive=obj["inactive"] or peer["inactive"] or retired_key
                              or link.get("is_current") is False))
    return links


_COMMON = ("description", "comment", "schema_retired")
_FIELDS = {
    "Database": ("db_type", "db_language", "description"),
    "Table": (*_COMMON, "schema", "is_view"),
    "Column": (*_COMMON, "data_type", "type", "is_primary_key", "is_nullable", "is_partition"),
}


def export_structure(client, details: dict, entry: dict, max_bytes: int) -> bytes:
    """按白名单导出一个库的结构，包含关系统一写成 HAS_TABLE / HAS_COLUMN。"""
    db, stats = details["database_id"], entry["counts"]
    if (not entry["selectable"] or not same_database_id(db, entry["database_id"])
            or stats["invalid_tables"] or stats["invalid_columns"] or stats["detached_tables"]
            or len(details["tables"]) != stats["tables"]
            or sum(len(t["columns"]) for t in details["tables"]) != stats["columns"]):
        raise GraphConflict("库内存在归属异常或结构已变化，无法完整导出")
    nodes, edges = [], []

    def add(label, obj, parent=None):
        props = {k: obj[k] for k in _FIELDS[label] if obj.get(k) is not None}
        identity = {"database_id": db, "name": obj.get("name")}
        if label == "Column":
            identity["table_name"] = parent["properties"]["name"]
        nodes.append({"label": label, "properties": {**identity, **props}})
        ref = {"label": label, "properties": identity}
        if parent is not None:
            edges.append({"start": parent, "end": ref, "type": "HAS_" + label.upper(), "properties": {}})
        return ref

    database = add("Database", details)
    for table in details["tables"]:
        ref = add("Table", table, database)
        for col in table["columns"]:
            add("Column", col, ref)
    doc = dict(format="text2sql_knowledge_graph", version="2.0",
               exported_at=datetime.now(timezone.utc).isoformat(), nodes=nodes, edges=edges)
    return backup.metadata_bytes(client, doc, max_bytes)


def validate_structure_fields(label: str, props: dict) -> None:
    """说明与类型仅可为文本。禁止嵌套属性进入结构版本或差异报告。"""
    for attr in _FIELDS[label]:
        expected = bool if attr.startswith("is_") or attr == "schema_retired" else str
        if attr in props and type(props[attr]) is not expected:
            raise GraphConflict("结构属性类型无效")


def _structure_index(doc):
    """复合键不拼接，字段的有效状态也受所属表影响。"""
    databases = [n["properties"] for n in doc["nodes"] if n["label"] == "Database"]
    if (len(databases) != 1 or not databases[0].get("name")
            or not valid_database_id(databases[0].get("database_id"))):
        raise GraphConflict("仅支持单个具名知识库")
    database = databases[0]
    # 校验后的表和字段名均非空，用空二元组单独表示库级元数据。
    objects = {("", ""): {k: database.get(k) for k in _FIELDS["Database"]}}
    for node in doc["nodes"]:
        label, props = node["label"], node["properties"]
        if label not in _FIELDS or not same_database_id(props.get("database_id"), database.get("database_id")):
            raise GraphConflict("结构文件包含其他库或不支持的节点")
        validate_structure_fields(label, props)
        if label == "Database":
            continue
        key = (props["name"], "") if label == "Table" else (props["table_name"], props["name"])
        objects[key] = {k: props.get(k) for k in _FIELDS[label]}
        objects[key]["schema_retired"] = props.get("schema_retired", False)
    for (table, column), obj in objects.items():
        if column:
            obj["directly_retired"] = obj["schema_retired"]
            obj["schema_retired"] |= objects[table, ""]["schema_retired"]
    return database, objects


def compare_structure(client, current: bytes, prior_text: str) -> list[dict]:
    """仅在内存中比对当前已校验的导出和之前下载的 v2 结构，不访问图谱。"""
    previous = backup.parse_json(prior_text)
    if (not isinstance(previous, dict) or previous.get("format") != "text2sql_knowledge_graph"
            or previous.get("version") != "2.0" or not isinstance(previous.get("nodes"), list)
            or not isinstance(previous.get("edges"), list)
            or not client.validate_knowledge_graph_json(previous)["valid"]):
        raise GraphConflict("不是有效的 v2 结构文件")
    db, after = _structure_index(backup.parse_json(current.decode("utf-8")))
    old_db, before = _structure_index(previous)
    if (not same_database_id(db["database_id"], old_db.get("database_id"))
            or db["name"] != old_db["name"]):
        raise GraphConflict("知识库 ID 或名称不符")
    changes = []
    for table, column in sorted(before.keys() | after.keys()):
        prior, latest = before.get((table, column)), after.get((table, column))
        if prior == latest:
            continue
        fields = [k for k in (prior or latest) if (prior or {}).get(k) != (latest or {}).get(k)]
        if not prior:
            kind = "added"
        elif not latest:
            kind = "removed"
        elif "schema_retired" in fields:
            kind = "retired" if latest["schema_retired"] else "reactivated"
        else:
            kind = "modified"
        definition = set(fields) - {"comment", "description", "schema_retired"}
        changes.append({
            "table": table, "column": column, "before": prior, "after": latest,
            "kind": kind, "fields": fields,
            "review": kind in ("removed", "retired") or (kind != "added" and bool(definition)),
        })
    return changes
