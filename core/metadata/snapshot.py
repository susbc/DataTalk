"""权威元数据快照契约与规范化内容身份。

本模块独立于 E2/E3 MCP 信封。旧 ``SourceInfo.updated_at`` 仅表示观测时间，
不能解释为源端 DDL 的最后修改时间；源端无法提供该时间时必须保持为 None。
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any, Mapping

from core.graph_builder.models import SchemaExtractResult

METADATA_SNAPSHOT_SCHEMA_VERSION = "1.0"
HASH_ALGORITHM = "sha256"


class SnapshotContractError(ValueError):
    """快照内容、身份或时间语义不符合契约。"""


def canonical_json(value: Any) -> str:
    """返回跨进程稳定的 JSON；拒绝 NaN/Infinity 等非标准数值。"""
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise SnapshotContractError(f"快照内容不是规范化 JSON：{exc}") from exc


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _require_text(value: Any, field: str, *, max_length: int = 191) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise SnapshotContractError(f"{field} 必须是 1～{max_length} 字符的非空字符串")
    return value


def _optional_timestamp(value: Any, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise SnapshotContractError(f"{field} 必须是有限 Unix 时间戳或 null")
    if value < 0:
        raise SnapshotContractError(f"{field} 不能为负数")
    return float(value)


def _timestamp(value: Any, field: str) -> float:
    result = _optional_timestamp(value, field)
    if result is None:
        raise SnapshotContractError(f"{field} 不能为空")
    return result


def _normalize_content(result: SchemaExtractResult) -> dict[str, Any]:
    """仅哈希权威 Schema 内容，排除采集时间、运行状态等易变元数据。"""
    dumped = result.model_dump(mode="json", exclude_none=False)
    content = {
        key: dumped.get(key, [])
        for key in ("databases", "tables", "relationships", "concepts")
    }
    for database in content["databases"]:
        if "properties" in database:
            database["properties"] = database["properties"] or {}
    content["databases"].sort(key=lambda item: canonical_json([
        item.get("database_id", item.get("id")), item.get("name"),
    ]))
    for table in content["tables"]:
        table["columns"].sort(key=lambda item: canonical_json(item.get("name")))
    content["tables"].sort(key=lambda item: canonical_json([
        item.get("database_id"), item.get("database"), item.get("name"),
    ]))
    content["relationships"].sort(key=lambda item: canonical_json([
        item.get("from_database_id"), item.get("from_table"), item.get("from_column"),
        item.get("to_database_id"), item.get("to_table"), item.get("to_column"),
        item.get("relationship_type"),
    ]))
    content["concepts"].sort(key=lambda item: canonical_json(item.get("name")))
    # 先验证内容可以规范化，再返回可安全序列化的副本。
    return json.loads(canonical_json(content))


@dataclass(frozen=True)
class MetadataSnapshot:
    """不可变权威快照；generation 排序，snapshot_id 仅表达内容身份。"""

    data_source_id: str
    snapshot_id: str
    capture_generation: int
    schema_version: str
    content_hash: str
    captured_at: float
    observed_at: float
    snapshot_created_at: float
    content: dict[str, Any]
    source_updated_at: float | None = None
    projected_at: float | None = None
    source: str = "live_db"
    is_complete: bool = True
    parent_snapshot_id: str | None = None

    def __post_init__(self) -> None:
        _require_text(self.data_source_id, "data_source_id")
        _require_text(self.snapshot_id, "snapshot_id")
        if (isinstance(self.capture_generation, bool)
                or not isinstance(self.capture_generation, int)
                or not 1 <= self.capture_generation <= 9223372036854775807):
            raise SnapshotContractError("capture_generation 必须是 1～2^63-1 的整数")
        _require_text(self.schema_version, "schema_version", max_length=64)
        _require_text(self.source, "source", max_length=64)
        if not isinstance(self.content_hash, str) or len(self.content_hash) != 64 or any(
            char not in "0123456789abcdef" for char in self.content_hash
        ):
            raise SnapshotContractError("content_hash 必须是小写 SHA-256")
        observed_at = _timestamp(self.observed_at, "observed_at")
        captured_at = _timestamp(self.captured_at, "captured_at")
        created_at = _timestamp(self.snapshot_created_at, "snapshot_created_at")
        _optional_timestamp(self.source_updated_at, "source_updated_at")
        projected_at = _optional_timestamp(self.projected_at, "projected_at")
        if not observed_at <= captured_at <= created_at:
            raise SnapshotContractError("必须满足 observed_at <= captured_at <= snapshot_created_at")
        if projected_at is not None and projected_at < created_at:
            raise SnapshotContractError("projected_at 不能早于 snapshot_created_at")
        if not isinstance(self.is_complete, bool):
            raise SnapshotContractError("is_complete 必须是布尔值")
        if not isinstance(self.content, dict):
            raise SnapshotContractError("content 必须是对象")
        if set(self.content) != {"databases", "tables", "relationships", "concepts"}:
            raise SnapshotContractError("content 必须且只能包含四类权威 Schema 内容")
        if not all(isinstance(self.content[key], list) for key in self.content):
            raise SnapshotContractError("content 四类内容都必须是数组")
        if self.content_hash != sha256_text(canonical_json(self.content)):
            raise SnapshotContractError("content_hash 与规范化内容不匹配")

    @classmethod
    def capture(
        cls,
        data_source_id: str,
        result: SchemaExtractResult,
        *,
        capture_generation: int,
        source_updated_at: float | None,
        observed_at: float,
        captured_at: float,
        snapshot_created_at: float,
        snapshot_id: str | None = None,
        source: str = "live_db",
        is_complete: bool = True,
        parent_snapshot_id: str | None = None,
    ) -> "MetadataSnapshot":
        content = _normalize_content(result)
        content_hash = sha256_text(canonical_json(content))
        # 默认身份可重复导入；采集先后只由开始采集时分配的 generation 决定。
        resolved_id = snapshot_id or sha256_text(f"{data_source_id}\0{content_hash}")
        return cls(
            data_source_id=data_source_id, snapshot_id=resolved_id,
            capture_generation=capture_generation,
            schema_version=METADATA_SNAPSHOT_SCHEMA_VERSION, content_hash=content_hash,
            captured_at=captured_at, observed_at=observed_at,
            snapshot_created_at=snapshot_created_at, content=content,
            source_updated_at=source_updated_at, source=source,
            is_complete=is_complete, parent_snapshot_id=parent_snapshot_id,
        )

    def to_ir(self) -> SchemaExtractResult:
        return SchemaExtractResult.model_validate({
            **self.content,
            "metadata": {
                "data_source_id": self.data_source_id,
                "snapshot_id": self.snapshot_id,
                "capture_generation": self.capture_generation,
                "schema_version": self.schema_version,
                "content_hash": self.content_hash,
                "captured_at": self.captured_at,
                "source_updated_at": self.source_updated_at,
                "observed_at": self.observed_at,
                "snapshot_created_at": self.snapshot_created_at,
                "projected_at": self.projected_at,
                "source": self.source,
                "is_complete": self.is_complete,
            },
        })

    def to_dict(self) -> dict[str, Any]:
        return {
            "data_source_id": self.data_source_id,
            "snapshot_id": self.snapshot_id,
            "capture_generation": self.capture_generation,
            "schema_version": self.schema_version,
            "content_hash": self.content_hash,
            "captured_at": self.captured_at,
            "source_updated_at": self.source_updated_at,
            "observed_at": self.observed_at,
            "snapshot_created_at": self.snapshot_created_at,
            "projected_at": self.projected_at,
            "source": self.source,
            "is_complete": self.is_complete,
            "parent_snapshot_id": self.parent_snapshot_id,
            "content": self.content,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "MetadataSnapshot":
        if not isinstance(value, Mapping):
            raise SnapshotContractError("快照必须是 JSON 对象")
        required = {
            "data_source_id", "snapshot_id", "capture_generation", "schema_version", "content_hash",
            "captured_at", "source_updated_at", "observed_at", "snapshot_created_at",
            "projected_at", "source", "is_complete", "parent_snapshot_id", "content",
        }
        if set(value) != required:
            raise SnapshotContractError(f"快照字段不匹配：缺少 {required - set(value)}，多出 {set(value) - required}")
        return cls(**dict(value))

    def to_json(self) -> str:
        return canonical_json(self.to_dict())

    @classmethod
    def from_json(cls, value: str) -> "MetadataSnapshot":
        try:
            loaded = json.loads(value)
        except (TypeError, json.JSONDecodeError) as exc:
            raise SnapshotContractError(f"快照 JSON 无效：{exc}") from exc
        return cls.from_dict(loaded)
