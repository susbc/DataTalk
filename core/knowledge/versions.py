"""显式保存单库结构版本。按图库、账号、带类型的库 ID 隔离，恢复只生成独立副本。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from core.database_id import same_database_id
from core.knowledge import backup, details
from core.knowledge.graph_scope import GraphConflict


_APP_ID = 0x44544B56  # DTKV
_SCHEMA = """
CREATE TABLE knowledge_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    db_key TEXT NOT NULL,
    name TEXT NOT NULL,
    saved_at TEXT NOT NULL,
    note TEXT NOT NULL,
    tables INTEGER NOT NULL,
    columns INTEGER NOT NULL,
    digest TEXT NOT NULL,
    payload BLOB NOT NULL
)
"""
_SELECT = "SELECT id, db_key, name, saved_at, note, tables, columns, digest FROM knowledge_versions"
_INVALID = "结构版本校验失败，已停止操作。"
_CHANGED = "所选版本已变化或不存在，请刷新后重试。"


def _encode(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _scope(client) -> str:
    # 不在本机版本库中记录原始连接信息。相同图库的不同 Neo4j 账号不能互相读取。
    return hashlib.sha256(_encode([client.uri, client.database, client.user])).hexdigest()


@dataclass(frozen=True)
class Version:
    id: int
    db_key: str
    name: str
    saved_at: str
    note: str
    tables: int
    columns: int
    digest: str

    @property
    def database_id(self):
        return json.loads(self.db_key)


def structure_info(doc: dict, validation: dict) -> dict:
    """仅在 v2 图谱已校验后调用。只接受单库结构导出的白名单属性及归属边。"""
    try:
        if (not isinstance(doc, dict) or doc.get("format") != "text2sql_knowledge_graph"
                or doc.get("version") != "2.0" or set(doc) - {"format", "version", "exported_at", "nodes", "edges"}
                or not isinstance(doc.get("nodes"), list) or not isinstance(doc.get("edges"), list)):
            raise GraphConflict(_INVALID)
        if not validation["valid"] or len(validation["database_refs"]) != 1:
            raise GraphConflict(_INVALID)
        ref, = validation["database_refs"]
        if not ref["name"] or not details.valid_database_id(ref["database_id"]):
            raise GraphConflict(_INVALID)
        for node in doc["nodes"]:
            label, props = node["label"], node["properties"]
            if label not in details._FIELDS or set(node) != {"label", "properties"}:
                raise GraphConflict(_INVALID)
            allowed = {"database_id", "name", *details._FIELDS[label]}
            if label == "Column":
                allowed.add("table_name")
            if (not same_database_id(props.get("database_id"), ref["database_id"])
                    or set(props) - allowed):
                raise GraphConflict(_INVALID)
            details.validate_structure_fields(label, props)
        for edge in doc["edges"]:
            if (edge["type"] not in ("HAS_TABLE", "HAS_COLUMN") or edge.get("properties") != {}
                    or set(edge) != {"start", "end", "type", "properties"}):
                raise GraphConflict(_INVALID)
            for endpoint in (edge["start"], edge["end"]):
                keys = {"name", "database_id"}
                if endpoint["label"] == "Column":
                    keys.add("table_name")
                if set(endpoint) != {"label", "properties"} or set(endpoint["properties"]) != keys:
                    raise GraphConflict(_INVALID)
        return {**ref, **validation["summary"]}
    except (KeyError, TypeError, ValueError, RecursionError):
        raise GraphConflict(_INVALID) from None


def _inspect(client, payload: bytes, max_bytes: int) -> tuple[dict, dict]:
    if not payload or len(payload) > max_bytes:
        raise GraphConflict("结构版本超过上传大小限制。")
    try:
        doc = backup.parse_json(payload.decode("utf-8"))
        info = structure_info(doc, client.validate_knowledge_graph_json(doc))
        doc.pop("exported_at", None)
        return doc, info
    except (KeyError, TypeError, ValueError, RecursionError):
        raise GraphConflict(_INVALID) from None


def structure_digest(payload: bytes) -> str:
    """同一份导出在不同页面重跑时仅导出时间会变。"""
    doc = backup.parse_json(payload.decode())
    doc.pop("exported_at", None)
    return hashlib.sha256(_encode(doc)).hexdigest()


class VersionStore:
    def __init__(self, path: Path, max_bytes: int):
        self.path = Path(path).absolute()
        self.max_bytes = max_bytes

    @contextmanager
    def _connect(self, *, create=False, write=False):
        if self.path.is_symlink():
            raise GraphConflict("无法访问本地结构版本库。")
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                pass
        elif not self.path.is_file():
            raise GraphConflict(_CHANGED)
        mode = "rw" if create or write else "ro"
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=" + mode, timeout=5, uri=True)) as conn, conn:
            if create or write:
                conn.execute("BEGIN IMMEDIATE")
            marker = conn.execute("PRAGMA application_id").fetchone()[0]
            if marker != _APP_ID:
                if not create or marker or conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    raise GraphConflict("无法访问本地结构版本库。")
                conn.execute(f"PRAGMA application_id = {_APP_ID}")
                conn.execute(_SCHEMA)
                conn.execute("CREATE INDEX versions_by_scope ON knowledge_versions(scope,db_key,id)")
            yield conn

    def save(self, client, payload: bytes, note: str = "") -> tuple[Version, bool]:
        doc, info = _inspect(client, payload, self.max_bytes)
        note = note.strip()
        if len(note) > 80:
            raise GraphConflict("版本备注最长 80 个字符。")
        encoded = _encode(doc)
        digest = hashlib.sha256(encoded).hexdigest()
        scope = _scope(client)
        db = _encode(info["database_id"]).decode()
        with self._connect(create=True) as conn:
            last = conn.execute(_SELECT + " WHERE scope=? AND db_key=? ORDER BY id DESC LIMIT 1",
                                (scope, db)).fetchone()
            if last and last[-1] == digest:
                row = conn.execute("SELECT payload FROM knowledge_versions WHERE id=?", (last[0],)).fetchone()
                if row[0] == encoded:
                    return Version(*last), False
            fields = (db, info["name"], datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      note, info["tables"], info["columns"], digest)
            row = conn.execute("""INSERT INTO knowledge_versions
                (scope,db_key,name,saved_at,note,tables,columns,digest,payload) VALUES (?,?,?,?,?,?,?,?,?)""",
                               (scope, *fields, encoded))
            return Version(row.lastrowid, *fields), True

    def list(self, client, database_id: str | int | None = None) -> list[Version]:
        if not self.path.exists():
            return []
        query = _SELECT + " WHERE scope=?"
        params = [_scope(client)]
        if database_id is not None:
            query += " AND db_key=?"
            params.append(_encode(database_id).decode())
        with self._connect() as conn:
            return [Version(*row) for row in conn.execute(query + " ORDER BY id DESC", params)]

    def read(self, client, version: Version) -> bytes:
        with self._connect() as conn:
            row = conn.execute("""SELECT payload FROM knowledge_versions WHERE scope=? AND id=?
                AND db_key=? AND digest=? AND length(payload)<=?""",
                               (_scope(client), version.id, version.db_key, version.digest, self.max_bytes)).fetchone()
        if not row:
            raise GraphConflict(_CHANGED)
        payload = row[0]
        if not isinstance(payload, bytes) or hashlib.sha256(payload).hexdigest() != version.digest:
            raise GraphConflict(_INVALID)
        _, info = _inspect(client, payload, self.max_bytes)
        if (not same_database_id(info["database_id"], version.database_id)
                or info["name"] != version.name or info["tables"] != version.tables
                or info["columns"] != version.columns):
            raise GraphConflict(_INVALID)
        return payload

    def delete(self, client, version: Version) -> None:
        with self._connect(write=True) as conn:
            result = conn.execute("DELETE FROM knowledge_versions WHERE scope=? AND id=? AND db_key=? AND digest=?",
                                  (_scope(client), version.id, version.db_key, version.digest))
            if result.rowcount != 1:
                raise GraphConflict(_CHANGED)

    def restore_copy(self, client, version: Version, name: str) -> str:
        """重读版本并分配新标识，事务内复核目标为空，不允许从此入口覆盖。"""
        name = name.strip()
        if not name or len(name) > 128 or name == version.name or not name.isprintable():
            raise GraphConflict("请为副本填写与原库不同的新名称，最多 128 个字符。")
        doc = backup.parse_json(self.read(client, version).decode())
        database_id = "copy:" + uuid.uuid4().hex

        def rebind(node):
            props = node["properties"]
            props["database_id"] = database_id
            if node["label"] == "Database":
                props["name"] = name

        for node in doc["nodes"]:
            rebind(node)
            if node["label"] == "Database":
                node["properties"].update(schema_source="schema_copy", schema_revision=version.digest)
        for edge in doc["edges"]:
            rebind(edge["start"])
            rebind(edge["end"])
        # 原文件已在 read 中限长。重绑后每个端点的 ID 可能变长，预览按图谱结构和规模校验。
        try:
            preview = client.preview_knowledge_graph(doc)
            if preview["nodes"] or preview["relationships"]:
                raise GraphConflict("目标知识库已存在，请更换副本名称。")
            result = client.import_knowledge_graph(doc, overwrite=False, expected_preview=preview)
        except GraphConflict:
            raise
        except Exception:
            raise GraphConflict("无法完成副本操作，请检查图谱连接并核对目标知识库。") from None
        if "error" in result:
            raise GraphConflict("副本未能写入，请核对名称和图谱连接。")
        return database_id
