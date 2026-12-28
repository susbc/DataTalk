"""知识图谱 JSON 的复合键与归属校验，不访问数据库。"""

from __future__ import annotations

from typing import Any

LEGACY_LISTS = ("databases", "tables", "columns", "relationships", "concepts")
LABELS = ("Database", "Table", "Column", "BusinessConcept")


def _name(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _identifier(value: Any) -> bool:
    # Python 的 False 与 0 判等，Neo4j 的数据库标识不能据此合并。
    return type(value) is int or _name(value)


def database_id(props: dict) -> int | str | None:
    return props["database_id"] if props.get("database_id") is not None else props.get("id")


def relationship_type(value: Any) -> str | None:
    if not isinstance(value, str) or not value.isidentifier():
        return None
    kind = value.upper()
    return kind if kind.replace("_", "").isalnum() else None


def legacy_relationship_type(item: dict) -> str | None:
    """旧表关系的 foreign_key 是 CONNECTS 属性，未标类型的表列归属仍用 HAS_COLUMN。"""
    default = "foreign_key" if item.get("from_column") and item.get("to_column") else "HAS_COLUMN"
    kind = relationship_type(item.get("relationship_type", default))
    return "CONNECTS" if kind == "FOREIGN_KEY" else kind


def validate_legacy(payload: dict) -> list[str]:
    """在转换之前检查旧数组，防止空项被略过后仍执行覆盖。"""
    for i, db in enumerate(payload.get("databases", [])):
        if node_identity({"label": "Database", "properties": db}) is None:
            return [f"databases[{i}] 缺少有效的名称或 ID"]

    for field in ("tables", "columns", "concepts", "relationships"):
        for i, item in enumerate(payload.get(field, [])):
            path = f"{field}[{i}]"
            if field != "relationships" and not _name(item.get("name")):
                return [f"{path} 缺少有效的名称"]
            for key in ("database_id", "from_database_id", "to_database_id"):
                if item.get(key) is not None and not _identifier(item[key]):
                    return [f"{path}.{key} 无效"]
            for key in ("database", "database_name", "from_database", "to_database"):
                if item.get(key) is not None and not _name(item[key]):
                    return [f"{path}.{key} 无效"]
            if item.get("database") and item.get("database_name") and item["database_name"] != item["database"]:
                return [f"{path} 的数据库名称不一致"]
            if field == "tables":
                for j, col in enumerate(item.get("columns", [])):
                    if (
                        not _name(col.get("name"))
                        or col.get("table_name", item["name"]) != item["name"]
                    ):
                        return [f"{path}.columns[{j}] 的字段名或所属表无效"]
                    if col.get("database_id") is not None and not _identifier(col["database_id"]):
                        return [f"{path}.columns[{j}] 的数据库 ID 无效"]
                    for key in ("database", "database_name"):
                        if col.get(key) is not None and not _name(col[key]):
                            return [f"{path}.columns[{j}].{key} 无效"]
            elif field == "columns":
                if item.get("table_name") is not None and not _name(item["table_name"]):
                    return [f"{path}.table_name 无效"]
            elif field == "relationships":
                if not _name(item.get("from_table")) or not _name(item.get("to_table")):
                    return [f"{path} 缺少关系端点"]
                if not legacy_relationship_type(item):
                    return [f"{path} 的关系类型无效"]
                if item.get("from_column") is not None or item.get("to_column") is not None:
                    if not _name(item.get("from_column")) or not _name(item.get("to_column")):
                        return [f"{path} 必须同时提供有效的源字段和目标字段"]
            elif field == "concepts":
                for key in ("mapped_tables", "related_tables"):
                    tables = item.get(key, [])
                    if not isinstance(tables, list) or not all(_name(name) for name in tables):
                        return [f"{path}.{key} 必须是表名数组"]
    return []


def node_identity(node: Any) -> tuple | None:
    """与写入时的 MERGE 键一致。不要依赖文件中可编辑的 key 或拼接文本。"""
    if not isinstance(node, dict) or not isinstance(node.get("properties"), dict):
        return None
    label, props = node.get("label"), node["properties"]
    name = props.get("name")
    if label == "Database":
        db = database_id(props)
        if name is not None and not _name(name):
            return None
        if db is not None:
            return (label, "id", db) if _identifier(db) else None
        return (label, "name", name) if _name(name) else None
    if not _name(name):
        return None
    if label == "BusinessConcept":
        return label, name
    db = props.get("database_id")
    if not _identifier(db):
        return None
    if label == "Table":
        return label, db, name
    if label == "Column" and _name(props.get("table_name")):
        return label, db, props["table_name"], name
    return None


def ownership_fields(kind: str, parent: dict, child: dict) -> dict:
    """只有包含关系能确定归属。普通 JOIN 和血缘边可跨库。"""
    pair = parent["label"], child["label"]
    props = parent["properties"]
    if kind in ("CONTAINS", "HAS_TABLE") and pair == ("Database", "Table"):
        db = database_id(props)
        return {"database_id": db if db is not None else props.get("name")}
    if kind in ("CONTAINS", "HAS_COLUMN") and pair == ("Table", "Column"):
        return {"database_id": props.get("database_id"), "table_name": props.get("name")}
    if kind in ("CONTAINS", "HAS_TABLE", "HAS_COLUMN"):
        raise ValueError("包含关系的节点类型错误")
    return {}


def _ownership(kind: str, start, end, nodes: dict) -> tuple:
    """旧版字段归属边由字段指向表，其余包含边从父节点指向子节点。"""
    if kind == "BELONGS_TO":
        if (nodes[start]["label"], nodes[end]["label"]) != ("Column", "Table"):
            raise ValueError("字段归属关系的节点类型错误")
        start, end, kind = end, start, "HAS_COLUMN"
    return start, end, ownership_fields(kind, nodes[start], nodes[end])


def infer_export_keys(nodes: dict[str, dict], edges: list[tuple]) -> None:
    """在导出副本上补齐旧节点的键，先表后列。归属有歧义时不能猜测。"""
    for label in ("Table", "Column"):
        owners = {}
        for source, kind, target, _ in edges:
            start, end, fields = _ownership(kind, source, target, nodes)
            child = nodes[end]
            if child["label"] != label or not fields:
                continue
            if owners.setdefault(end, start) != start:
                raise ValueError("共享节点没有唯一归属")
            for key, expected in fields.items():
                current = child["properties"].get(key)
                if expected is None or (current is not None and current != expected):
                    raise ValueError("节点标识与所属数据库或表不一致")
                child["properties"][key] = expected


def relationship_key(kind: str, props: dict) -> str | None:
    if kind in ("CONNECTS", "REFERENCES"):
        return "|".join(
            [
                kind,
                *(
                    str(props.get(k) or "")
                    for k in (
                        "relationship_type",
                        "from_column",
                        "to_column",
                        "source",
                    )
                ),
            ]
        )
    if kind in ("DERIVES_TO", "DEPENDS_ON") and _identifier(props.get("id")):
        return str(props["id"])
    return None


def semantic_databases(nodes: list[dict]) -> set[str]:
    # 只有语义库节点能声明清理范围，顶层 datasource 及单个概念均无权扩大范围。
    return {
        p["datasource"]
        for node in nodes
        if node.get("label") == "Database"
        and isinstance((p := node.get("properties")), dict)
        and p.get("source") == "git_semantic_model"
        and _name(p.get("datasource"))
        and p["datasource"] == p.get("name")
    }


def normalize_database_ids(graph: dict) -> dict:
    """只在校验通过后补齐无 ID 的库。复用表、字段已有的库名键，保持上传内容不变。"""
    def normalize(node):
        props = node["properties"]
        if node["label"] == "Database" and database_id(props) is None:
            return {**node, "properties": {**props, "database_id": props["name"]}}
        return node

    if not any(n["label"] == "Database" and database_id(n["properties"]) is None
               for n in graph["nodes"]):
        return graph
    return {
        **graph,
        "nodes": [normalize(n) for n in graph["nodes"]],
        "edges": [{**e, "start": normalize(e["start"]), "end": normalize(e["end"])}
                  for e in graph["edges"]],
    }


def validate_v2(nodes: list[dict], edges: list[dict]) -> list[str]:
    """先建立唯一索引，再验证所有引用，防止 MATCH 缺行时静默漏写。"""
    index = {}
    databases = set()
    names = set()
    for i, node in enumerate(nodes):
        key = node_identity(node)
        if key is None:
            return [f"nodes[{i}] 的标签、属性或唯一键无效"]
        if not isinstance(node["properties"].get("schema_retired", False), bool):
            return [f"nodes[{i}] 的 schema_retired 停用标记必须是布尔值"]
        if key in index:
            return [f"nodes[{i}] 与其他节点的唯一键重复"]
        index[key] = node
        if key[0] == "Database":
            name = node["properties"].get("name")
            if isinstance(key[-1], str) and key[-1].startswith("live:"):
                return [f"nodes[{i}] 的数据库 ID 使用了直连保留前缀 live:"]
            if key[-1] in databases or (name is not None and name in names):
                return [f"nodes[{i}] 的数据库 ID 或名称重复"]
            databases.add(key[-1])
            names.add(name)

    semantic = semantic_databases(nodes)
    for i, (key, node) in enumerate(index.items()):
        p = node["properties"]
        if key[0] in ("Table", "Column") and key[1] not in databases:
            return [f"nodes[{i}] 引用了未声明的数据库"]
        if key[0] == "Column" and ("Table", key[1], key[2]) not in index:
            return [f"nodes[{i}] 引用了未声明的表"]
        if p.get("source") == "git_semantic_model":
            ds = p.get("datasource")
            if not _name(ds) or ds not in semantic:
                return [f"nodes[{i}] 缺少对应的语义数据库"]
            if key[0] == "BusinessConcept" and not p["name"].startswith(
                (f"metric:{ds}:", f"term:{ds}:")
            ):
                return [f"nodes[{i}] 的业务概念与语义库不一致"]

    owners = {}
    seen = {}
    for i, edge in enumerate(edges):
        kind = relationship_type(edge.get("type"))
        props = edge.get("properties", {})
        if not kind or not isinstance(props, dict):
            return [f"edges[{i}] 的类型或属性无效"]
        start, end = (node_identity(edge.get(side)) for side in ("start", "end"))
        if start not in index or end not in index:
            return [f"edges[{i}] 引用的节点不存在或唯一键无效"]
        for side, key in (("start", start), ("end", end)):
            ref = edge[side]["properties"]
            if (
                key[0] == "Database"
                and ref.get("name")
                and ref["name"] != index[key]["properties"].get("name")
            ):
                return [f"edges[{i}] 的数据库名称与 ID 不一致"]
        try:
            parent, child, expected = _ownership(kind, start, end, index)
        except ValueError:
            return [f"edges[{i}] 的包含关系类型错误"]
        if any(index[child]["properties"].get(k) != v for k, v in expected.items()):
            return [f"edges[{i}] 与表或字段归属不一致"]
        if expected and owners.setdefault(child, parent) != parent:
            return [f"edges[{i}] 的表或字段存在多个归属"]
        # 无键 MERGE 会同时匹配带键边，不能让文件顺序决定是否覆盖前一条血缘。
        keys = seen.setdefault((start, kind, end), set())
        key = relationship_key(kind, props)
        if key in keys:
            return [f"edges[{i}] 与其他关系的写入键重复"]
        if keys and (key is None or None in keys):
            return [f"edges[{i}] 同一对端点的并行关系必须都提供唯一 ID"]
        keys.add(key)
    for i, key in enumerate(index):
        if key[0] in ("Table", "Column") and key not in owners:
            return [f"nodes[{i}] 缺少所属数据库或表的归属关系"]
    return []
