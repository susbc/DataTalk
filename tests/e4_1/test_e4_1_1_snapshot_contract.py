"""E4.1.1 快照契约、内容身份和四段时间语义测试。"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import jsonschema
import pytest

from core.graph_builder.models import ColumnIR, DatabaseIR, SchemaExtractResult, TableIR
from core.mcp_tools.spec import SOURCE_INFO_SCHEMA
from core.metadata.snapshot import (
    MetadataSnapshot, SnapshotContractError, canonical_json, sha256_text,
)

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = ROOT / "contracts/metadata/v1/metadata-snapshot.schema.json"


def ir(data_type: str = "bigint") -> SchemaExtractResult:
    return SchemaExtractResult(
        databases=[DatabaseIR(id="db-test", database_id="db-test", name="sales")],
        tables=[TableIR(
            name="orders", database="sales", database_id="db-test",
            columns=[ColumnIR(name="id", data_type=data_type)],
        )],
        metadata={"observed_at": 999999.0, "note": "运行元数据不参与内容身份"},
    )


def capture(**changes) -> MetadataSnapshot:
    values = dict(
        data_source_id="source-test", result=ir(), capture_generation=1, source_updated_at=None,
        observed_at=100.0, captured_at=101.0, snapshot_created_at=102.0,
    )
    values.update(changes)
    return MetadataSnapshot.capture(**values)


def test_snapshot_json_schema_round_trip_and_unknown_source_time():
    snapshot = capture()
    payload = snapshot.to_dict()
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.validate(payload, schema)
    assert payload["source_updated_at"] is None
    assert payload["observed_at"] == 100.0
    assert payload["projected_at"] is None
    assert MetadataSnapshot.from_json(snapshot.to_json()) == snapshot
    assert snapshot.to_ir().metadata["source_updated_at"] is None


def test_hash_excludes_all_capture_times_and_snapshot_identity():
    first = capture(snapshot_id="capture-a")
    second = capture(
        snapshot_id="capture-b", capture_generation=2,
        observed_at=200.0, captured_at=201.0,
        snapshot_created_at=202.0, source_updated_at=150.0,
    )
    assert first.capture_generation != second.capture_generation
    assert first.content_hash == second.content_hash
    assert first.snapshot_id != second.snapshot_id
    assert first.content_hash == sha256_text(canonical_json(first.content))


def test_default_identity_is_repeatable_but_explicit_ids_distinguish_recapture():
    assert capture().snapshot_id == capture().snapshot_id
    assert capture(snapshot_id="new-capture").snapshot_id == "new-capture"


def test_schema_change_changes_hash_not_capture_ordering():
    original = capture()
    changed = capture(
        result=ir("numeric"), observed_at=200.0, captured_at=201.0,
        snapshot_created_at=202.0,
    )
    assert original.content_hash != changed.content_hash
    assert original.snapshot_id != changed.snapshot_id


def test_tampering_invalid_order_and_non_finite_values_fail_closed():
    with pytest.raises(SnapshotContractError, match="content_hash"):
        MetadataSnapshot.from_dict({**capture().to_dict(), "content_hash": "0" * 64})
    tampered = capture().to_dict()
    tampered["content"]["tables"][0]["columns"][0]["data_type"] = "text"
    with pytest.raises(SnapshotContractError, match="content_hash"):
        MetadataSnapshot.from_dict(tampered)
    with pytest.raises(SnapshotContractError, match="observed_at <= captured_at"):
        capture(observed_at=103.0)
    with pytest.raises(SnapshotContractError, match="projected_at"):
        MetadataSnapshot.from_dict({**capture().to_dict(), "projected_at": 101.0})
    with pytest.raises(SnapshotContractError, match="source_updated_at"):
        capture(source_updated_at=float("nan"))


def test_contract_rejects_additional_fields_and_incomplete_is_explicit():
    payload = capture(is_complete=False).to_dict()
    assert payload["is_complete"] is False
    payload["unexpected"] = "forbidden"
    with pytest.raises(SnapshotContractError, match="快照字段"):
        MetadataSnapshot.from_dict(payload)


def test_mcp_source_info_contract_remains_frozen():
    # E4.1 不向 E2/E3 信封添加四段时间字段，避免破坏既有协议消费者。
    assert set(SOURCE_INFO_SCHEMA["properties"]) == {
        "source", "updated_at", "is_complete", "note", "schema_version", "snapshot_id",
    }
    assert SOURCE_INFO_SCHEMA["additionalProperties"] is False


def test_snapshot_serialization_does_not_alias_mutable_input():
    original = ir()
    snapshot = capture(result=original)
    original.tables[0].columns[0].data_type = "changed-after-capture"
    assert snapshot.content["tables"][0]["columns"][0]["data_type"] == "bigint"
    duplicate = copy.deepcopy(snapshot.to_dict())
    assert MetadataSnapshot.from_dict(duplicate).content_hash == snapshot.content_hash
