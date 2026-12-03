"""权威元数据快照的稳定对象键与新增／修改／删除差异检测。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .snapshot import MetadataSnapshot, canonical_json, sha256_text

ENTITY_KINDS = ("databases", "tables", "columns", "relationships", "concepts")


def _key(value: Any) -> str:
    return canonical_json(value)


def _database_key(item: dict[str, Any]) -> str:
    return _key([item.get("database_id", item.get("id")), item.get("name")])


def _table_key(item: dict[str, Any]) -> str:
    return _key([item.get("database_id"), item.get("database"), item.get("name")])


def _relationship_key(item: dict[str, Any]) -> str:
    # 与 Neo4j CONNECTS 身份一致：关系类型和权重是属性，不是身份。
    return _key([
        item.get("from_database_id"), item.get("from_database"), item.get("from_table"),
        item.get("from_column"), item.get("to_database_id"), item.get("to_database"),
        item.get("to_table"), item.get("to_column"),
    ])


def object_index(content: dict[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    """将嵌套 IR 展平；表 Hash 不含字段，字段变化会精确定位到字段。"""
    index: dict[str, dict[str, dict[str, Any]]] = {kind: {} for kind in ENTITY_KINDS}
    for item in content["databases"]:
        index["databases"][_database_key(item)] = item
    for item in content["tables"]:
        table_key = _table_key(item)
        table = {key: value for key, value in item.items() if key != "columns"}
        index["tables"][table_key] = table
        for column in item["columns"]:
            column_key = _key([table_key, column.get("name")])
            index["columns"][column_key] = column
    for item in content["relationships"]:
        index["relationships"][_relationship_key(item)] = item
    for item in content["concepts"]:
        index["concepts"][_key(item.get("name"))] = item
    for kind, entries in index.items():
        if len(entries) != sum(1 for _ in _iter_entities(content, kind)):
            raise ValueError(f"快照 {kind} 存在重复稳定对象键")
    return index


def _iter_entities(content: dict[str, Any], kind: str):
    if kind == "columns":
        for table in content["tables"]:
            yield from table["columns"]
    else:
        yield from content[kind]


def _object_hash(value: dict[str, Any]) -> str:
    return sha256_text(canonical_json(value))


def _added(key: str, value: dict[str, Any]) -> dict[str, Any]:
    return {"key": key, "after_hash": _object_hash(value), "after": value}


def _removed(key: str, value: dict[str, Any]) -> dict[str, Any]:
    return {"key": key, "before_hash": _object_hash(value), "before": value}


def _changed(key: str, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    return {
        "key": key, "before_hash": _object_hash(before), "after_hash": _object_hash(after),
        "before": before, "after": after,
    }


@dataclass(frozen=True)
class SchemaDiff:
    data_source_id: str
    before_snapshot_id: str | None
    after_snapshot_id: str
    added: dict[str, list[dict[str, Any]]]
    removed: dict[str, list[dict[str, Any]]]
    changed: dict[str, list[dict[str, Any]]]

    @property
    def is_empty(self) -> bool:
        return not any(self.added[kind] or self.removed[kind] or self.changed[kind] for kind in ENTITY_KINDS)

    @property
    def counts(self) -> dict[str, int]:
        return {
            "added": sum(len(self.added[kind]) for kind in ENTITY_KINDS),
            "removed": sum(len(self.removed[kind]) for kind in ENTITY_KINDS),
            "changed": sum(len(self.changed[kind]) for kind in ENTITY_KINDS),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "data_source_id": self.data_source_id,
            "before_snapshot_id": self.before_snapshot_id,
            "after_snapshot_id": self.after_snapshot_id,
            "is_empty": self.is_empty,
            "counts": self.counts,
            "added": self.added,
            "removed": self.removed,
            "changed": self.changed,
        }


def empty_content() -> dict[str, Any]:
    return {"databases": [], "tables": [], "relationships": [], "concepts": []}


def diff_content(
    before: dict[str, Any] | None,
    after: dict[str, Any],
    *,
    data_source_id: str,
    before_snapshot_id: str | None,
    after_snapshot_id: str,
) -> SchemaDiff:
    old = object_index(before or empty_content())
    new = object_index(after)
    added: dict[str, list[dict[str, Any]]] = {}
    removed: dict[str, list[dict[str, Any]]] = {}
    changed: dict[str, list[dict[str, Any]]] = {}
    for kind in ENTITY_KINDS:
        old_keys = set(old[kind])
        new_keys = set(new[kind])
        added[kind] = [_added(key, new[kind][key]) for key in sorted(new_keys - old_keys)]
        removed[kind] = [_removed(key, old[kind][key]) for key in sorted(old_keys - new_keys)]
        changed[kind] = [
            _changed(key, old[kind][key], new[kind][key])
            for key in sorted(old_keys & new_keys)
            if canonical_json(old[kind][key]) != canonical_json(new[kind][key])
        ]
    return SchemaDiff(
        data_source_id=data_source_id, before_snapshot_id=before_snapshot_id,
        after_snapshot_id=after_snapshot_id, added=added, removed=removed, changed=changed,
    )


def diff_snapshots(before: MetadataSnapshot | None, after: MetadataSnapshot) -> SchemaDiff:
    if before is not None and before.data_source_id != after.data_source_id:
        raise ValueError("不能比较不同 data_source_id 的快照")
    return diff_content(
        before.content if before else None, after.content,
        data_source_id=after.data_source_id,
        before_snapshot_id=before.snapshot_id if before else None,
        after_snapshot_id=after.snapshot_id,
    )
