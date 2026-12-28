"""在同一知识库内补齐空注释。单条和批量写入共用锁、复核和回滚逻辑。"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass

from core.database_id import same_database_id
from core.knowledge import details
from core.knowledge.graph_scope import GraphConflict, LOCK_SCHEMA_NODES
from core.knowledge.quality import Finding

MAX_ANNOTATIONS = 100
_SIZE = "单次请提交 1 至 100 条说明。"
_SCOPE = "同一批说明只能写入同一个知识库。"
_DUPLICATE = "同一批说明中存在重复对象，请合并后再提交。"
_INVALID = "无法唯一确认在用对象的归属，请重新检查本库。"
_CHANGED = "说明或对象已变化，请重新检查后再补充。"
_MANAGED = "受管对象请在原始数据源中维护说明。"
_WRITE_ERROR = "无法保存说明，请检查图谱连接和写入权限。"
_LOCK = LOCK_SCHEMA_NODES
_EMPTY = """
      AND (n:Table OR n:Column)
      AND trim(coalesce(n.comment, '')) = '' AND trim(coalesce(n.description, '')) = ''
      AND NOT coalesce(n.snapshot_managed, false) AND NOT coalesce(n.schema_retired, false)
"""
_UPDATE = """
    MATCH (n) WHERE elementId(n) = $uid
""" + _EMPTY + """
    SET n.comment = $text
    RETURN count(n) AS written
"""
_UPDATE_BATCH = """
    UNWIND $rows AS row
    MATCH (n) WHERE elementId(n) = row.uid
""" + _EMPTY + """
    SET n.comment = row.text
    RETURN count(n) AS written
"""


class AnnotationError(GraphConflict):
    """补充说明时可呈现的固定提示，不含连接和图谱的原始属性。"""


@dataclass(frozen=True)
class Annotation:
    database_id: str | int
    database_uid: str
    finding: Finding
    revision: str
    fingerprint: str = ""


def _digest(parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def _valid_uid(uid) -> bool:
    return isinstance(uid, str) and bool(uid.strip())


class AnnotationScope:
    """单次详情快照的只读索引，仅用于本次预览或事务，不能跨事务缓存。"""

    def __init__(self, client, data: dict):
        self.client = client
        self.data = data
        self._nodes = {}
        self._names = Counter()
        for table in data.get("tables", ()):
            self._add(table, None, details.display_text(table, "schema"))
            for column in table.get("columns", ()):
                self._add(column, table.get("uid"), "")

    def _add(self, node, parent, schema):
        uid = node.get("uid")
        key = (parent, schema, node.get("name"))
        self._names[key] += 1
        if _valid_uid(uid):
            self._nodes[uid] = None if uid in self._nodes else (key, node)

    def _unique(self, uid, parent):
        found = self._nodes.get(uid) if _valid_uid(uid) else None
        if not found or uid == self.data.get("uid"):
            raise AnnotationError(_INVALID)
        key, obj = found
        if key[0] != parent or self._names[key] != 1:
            raise AnnotationError(_INVALID)
        return obj

    def prepare(self, finding: Finding) -> Annotation:
        data, client = self.data, self.client
        db = data.get("database_id")
        if (not isinstance(finding, Finding) or not details.valid_database_id(db)
                or not details.display_text(data, "name") or not _valid_uid(data.get("uid"))):
            raise AnnotationError(_INVALID)
        table = self._unique(finding.table_uid, None)
        schema = details.display_text(table, "schema")
        name = f"{schema}.{table['name']}" if schema else table["name"]
        if name != finding.table or table.get("detached") is not False:
            raise AnnotationError(_INVALID)

        path = [data, table]
        if finding.code == "column_comment" and finding.column_uid:
            column = self._unique(finding.column_uid, finding.table_uid)
            if column["name"] != finding.column or column.get("table_name") not in (None, table["name"]):
                raise AnnotationError(_INVALID)
            path.append(column)
        elif finding.code != "table_comment" or finding.column_uid is not None or finding.column:
            raise AnnotationError(_INVALID)

        if (data.get("snapshot_id") or "git_semantic_model" in (
                data.get("source"), data.get("schema_source"), data.get("source_type"))
                or any(n.get("snapshot_managed") for n in path)):
            raise AnnotationError(_MANAGED)
        if any(not details.belongs_to(n, db) or n.get("inactive") or n.get("schema_retired") for n in path):
            raise AnnotationError(_INVALID)
        obj = path[-1]
        if any(v is not None and (not isinstance(v, str) or v.strip())
               for v in (obj.get("description"), obj.get("comment"))):
            raise AnnotationError(_CHANGED)
        # CSV 可在另一窗口核对同一目标。实际保存还必须绑定预览时的驱动实例。
        connection = [client.uri, client.database, client.user]
        objects = [
            {k: v for k, v in node.items() if k not in {"tables", "columns", "links"}} for node in path
        ]
        revision = _digest([*connection, id(client.driver), objects])
        fingerprint = _digest([*connection, objects])
        return Annotation(db, data["uid"], finding, revision, fingerprint)


def prepare_annotation(client, data: dict, finding: Finding) -> Annotation:
    return AnnotationScope(client, data).prepare(finding)


def save_annotation(client, target: Annotation, text: str) -> None:
    save_annotations(client, [(target, text)])


def save_annotations(client, updates: list[tuple[Annotation, str]]) -> int:
    """整批成功才提交，调用方在返回后统一刷新一次索引。"""
    if not isinstance(updates, list) or not 1 <= len(updates) <= MAX_ANNOTATIONS:
        raise AnnotationError(_SIZE)
    targets, rows = [], []
    tables, columns, seen = set(), set(), set()
    for item in updates:
        if not isinstance(item, tuple) or len(item) != 2 or not isinstance(item[0], Annotation):
            raise AnnotationError(_INVALID)
        target, value = item
        text = value.strip() if isinstance(value, str) else ""
        if not text or len(value) > 500 or "\x00" in text:
            raise AnnotationError("说明不能为空或包含空字符，最多 500 个字符。")
        if not details.valid_database_id(target.database_id) or not _valid_uid(target.database_uid):
            raise AnnotationError(_INVALID)
        if targets and (not same_database_id(target.database_id, targets[0].database_id)
                        or target.database_uid != targets[0].database_uid):
            raise AnnotationError(_SCOPE)
        finding = target.finding
        if not isinstance(finding, Finding) or not _valid_uid(finding.table_uid):
            raise AnnotationError(_INVALID)
        tables.add(finding.table_uid)
        if finding.code == "column_comment" and _valid_uid(finding.column_uid):
            uid = finding.column_uid
            columns.add(uid)
        elif finding.code == "table_comment" and finding.column_uid is None:
            uid = finding.table_uid
        else:
            raise AnnotationError(_INVALID)
        if uid in seen:
            raise AnnotationError(_DUPLICATE)
        seen.add(uid)
        targets.append(target)
        rows.append({"uid": uid, "text": text})

    db = targets[0]
    if db.database_uid in tables or db.database_uid in columns or tables & columns:
        raise AnnotationError(_INVALID)
    uids = [db.database_uid, *sorted(tables), *sorted(columns)]

    def write(tx):
        if tx.run(_LOCK, {"uids": uids}).single(strict=True)["locked"] != len(uids):
            raise AnnotationError(_CHANGED)
        current = details.load_details(client, db.database_id, tx=tx)
        scope = AnnotationScope(client, current)
        for target in targets:
            if scope.prepare(target.finding) != target:
                raise AnnotationError(_CHANGED)
        result = tx.run(_UPDATE, rows[0]) if len(rows) == 1 else tx.run(_UPDATE_BATCH, {"rows": rows})
        if result.single(strict=True)["written"] != len(rows):
            raise AnnotationError(_CHANGED)
        return len(rows)

    try:
        return client.execute_write_transaction(write)
    except AnnotationError:
        raise
    except GraphConflict:
        raise AnnotationError(_CHANGED) from None
    except Exception:
        raise AnnotationError(_WRITE_ERROR) from None
