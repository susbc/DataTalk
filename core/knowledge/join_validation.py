"""在图谱、命名连接和物理表一致时，才可以对单对 JOIN 键做只读统计。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from hashlib import sha256

from core.database_id import same_database_id
from core.live_db.connections import connection_fingerprint, graph_database_id
from . import details, join_review
from .graph_scope import GraphConflict
from .visibility import active, owned

_CHANGED = "连接、知识库或待核对字段已变化，请重新选择并验证。"
_NO_SOURCE = "本库没有匹配的已测试 MySQL 或 SQLite 数据源，无法核验实际数据。"
_TABLE = "表与原始库的归属或结构不一致，请先核对并同步元数据。"


@dataclass(frozen=True)
class Source:
    """页面只持有配置名称与摘要，业务数据和凭据不进入确认状态。"""
    name: str
    dialect: str
    database: str
    legacy: bool
    revision: str
    server: str


def _source(data, store):
    db = data.get("database_id")
    if (not isinstance(db, str) or not db.startswith("livedb:") or not active(data)
            or join_review.managed(data) or data.get("schema_source") not in (None, "named_live_db")):
        raise GraphConflict(_NO_SOURCE)
    matches = []
    for config in store.list_tested():
        dialect = config["dialect"]
        if dialect not in ("sqlite", "mysql") or dialect != data.get("db_type"):
            continue
        if not config["id"] or ":" in config["id"]:
            continue
        prefix = "livedb:" + config["id"]
        legacy = db == prefix
        if legacy:
            # 无版本 SQLite ID 不能区分同名文件。旧 MySQL 库另需核对显示名、物理库、两表及全列。
            if dialect != "mysql" or config["name"] != data.get("name"):
                continue
        elif not db.startswith(prefix + ":") or db != graph_database_id(config):
            continue
        if config.get("schema") and config["schema"] != config["database"]:
            continue
        physical = config["database"] if dialect == "mysql" else "main"
        server = ""
        if legacy:
            host = config["host"]
            if not re.fullmatch(r"[\w.:-]{1,253}", host):
                continue
            server = f"[{host}]:{config['port']}" if ":" in host else f"{host}:{config['port']}"
        version = sha256(json.dumps([
            db, data.get("uid"), config["name"], config["tested_at"], connection_fingerprint(config),
        ]).encode()).hexdigest()
        matches.append((Source(config["name"], dialect, physical, legacy, version, server), config))
    if len(matches) != 1:
        raise GraphConflict(_NO_SOURCE)
    return matches[0]


def source_for(data, store) -> Source:
    return _source(data, store)[0]


def _fields(data, edge, src):
    db = data["database_id"]
    for name, field in ((edge.from_table, edge.from_column), (edge.to_table, edge.to_column)):
        found = [t for t in data["tables"] if t["name"].casefold() == name.casefold()]
        if len(found) != 1:
            raise GraphConflict(_TABLE)
        table, = found
        if (table["name"] != name or table.get("physical_database") != src.database
                or table.get("schema") not in (None, "", src.database)
                or not owned(table, db) or table.get("detached") is not False
                or table.get("hidden_columns") or table.get("is_view") or table.get("snapshot_managed")):
            raise GraphConflict(_TABLE)
        columns = [c for c in table["columns"] if active(c)]
        names = [c["name"] for c in columns]
        if (sum(c["name"].casefold() == field.casefold() for c in table["columns"]) != 1
                or len(set(n.casefold() for n in names)) != len(names) or field not in names
                or any(not owned(c, db) or c.get("table_name") not in (None, name) for c in columns)):
            raise GraphConflict(_TABLE)
        chosen = columns[names.index(field)]
        kind = details.join_column_type(chosen)
        if not kind or chosen.get("snapshot_managed"):
            raise GraphConflict(_TABLE)
        yield kind, tuple(sorted(names))


def validate(client, store, plan: join_review.Plan, edge, src: Source):
    """执行前后重新绑定完整预览。操作只读取聚合值，结构变动时丢弃结果。"""
    from core.live_db.join_profile import profile_join

    def check():
        current = details.load_details(client, plan.database_id)
        if join_review.prepare(client, current, plan.joins, plan.join_type, revoke=plan.revoke) != plan:
            raise GraphConflict(_CHANGED)
        actual, config = _source(current, store)
        if actual != src:
            raise GraphConflict(_CHANGED)
        if plan.revoke:
            links = [e for t in current["tables"] for e in t.get("links", []) if e.get("uid") == edge.uid]
            if (len(links) != 1 or not owned(links[0], plan.database_id) or links[0].get("has_extra_condition")
                    or any(links[0].get(k) is not None and not same_database_id(links[0][k], plan.database_id)
                           for k in ("from_database_id", "to_database_id"))):
                raise GraphConflict(_TABLE)
        store.require_tested_snapshot(config)
        return config, tuple(_fields(current, edge, src))

    if edge not in (plan.joins or (plan.revoke,)) or edge is None:
        raise GraphConflict(_CHANGED)
    config, ((left, names), (right, other)) = check()
    result = profile_join(
        config, edge.from_table, edge.from_column, edge.to_table, edge.to_column,
        from_type=left, to_type=right, from_columns=names, to_columns=other,
    )
    check()
    return result
