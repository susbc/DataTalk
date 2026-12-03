"""E4.1.3 精确对账、事务内 validator、恢复与清理安全测试。"""
from __future__ import annotations

import pytest

from core.graph_builder.models import ColumnIR, DatabaseIR, SchemaExtractResult, TableIR
from core.graph_builder.snapshot_projection import (
    Neo4jSnapshotProjector, ProjectionValidationError, SnapshotProjectionService,
    build_expectation, evaluate_reconciliation,
)
from core.knowledge.neo4j_client import Neo4jClient
from core.metadata.snapshot import MetadataSnapshot
from core.metadata.snapshot_store import MetadataSnapshotStore


def snapshot(snapshot_id="s1", captured_at=100.0, data_type="bigint", generation=1):
    result = SchemaExtractResult(
        databases=[DatabaseIR(id="db-test", database_id="db-test", name="sales")],
        tables=[TableIR(name="orders", database="sales", database_id="db-test", columns=[
            ColumnIR(name="id", data_type=data_type),
        ])],
    )
    return MetadataSnapshot.capture(
        "source-test", result, capture_generation=generation, source_updated_at=None,
        observed_at=captured_at - 1, captured_at=captured_at,
        snapshot_created_at=captured_at + 1, snapshot_id=snapshot_id,
    )


def actual_from(expectation):
    return {
        kind: [{
            "object_key": key, "content_hash": value["object_hash"],
            "snapshot_id": expectation["snapshot_id"],
            "capture_generation": expectation["capture_generation"],
            "schema_version": expectation["schema_version"],
        } for key, value in entities.items()]
        for kind, entities in expectation["entities"].items()
    }


def marker_from(expectation, projected_at=104.0):
    return {
        "snapshot_id": expectation["snapshot_id"], "content_hash": expectation["content_hash"],
        "capture_generation": expectation["capture_generation"],
        "schema_version": expectation["schema_version"], "captured_at": expectation["captured_at"],
        "projected_at": projected_at, "is_complete": True,
    }


def consistent_report(snap, projected_at=104.0):
    expectation = build_expectation(snap)
    return evaluate_reconciliation(
        expectation, actual_from(expectation), marker_from(expectation, projected_at),
    )


def test_exact_reconciliation_accepts_only_exact_keys_hashes_versions_and_marker():
    snap = snapshot()
    expectation = build_expectation(snap)
    report = evaluate_reconciliation(expectation, actual_from(expectation), marker_from(expectation))
    assert report["consistent"] is True
    assert report["projection_lag_seconds"] == 4.0
    assert report["expected_counts"] == report["actual_counts"]


def test_reconciliation_distinguishes_missing_extra_hash_version_and_duplicate():
    snap = snapshot()
    expectation = build_expectation(snap)
    actual = actual_from(expectation)
    removed = actual["columns"].pop()
    extra = dict(removed, object_key="extra-key")
    actual["columns"].append(extra)
    actual["tables"][0]["content_hash"] = "0" * 64
    actual["databases"][0]["snapshot_id"] = "old"
    actual["databases"].append(dict(actual["databases"][0]))
    marker = marker_from(expectation)
    marker["content_hash"] = "f" * 64
    report = evaluate_reconciliation(expectation, actual, marker)
    assert report["consistent"] is False
    assert len(report["missing"]["columns"]) == 1
    assert report["extra"]["columns"] == ["extra-key"]
    assert len(report["content_hash_mismatch"]["tables"]) == 1
    assert report["snapshot_version_mismatch"]["databases"] == [actual["databases"][0]["object_key"]]
    assert report["duplicates"]["databases"]
    assert "content_hash" in report["marker_mismatch"]


def test_unmanaged_history_is_reported_not_treated_as_snapshot_object():
    snap = snapshot()
    expectation = build_expectation(snap)
    history = [{"relationship_type": "CONNECTS", "source": "history_extracted"}]
    report = evaluate_reconciliation(
        expectation, actual_from(expectation), marker_from(expectation),
        unmanaged_relationships=history,
    )
    assert report["consistent"] is True
    assert report["unmanaged_relationships"] == history


class FakeResult:
    def consume(self):
        return None


class FakeTx:
    def __init__(self, events):
        self.events = events

    def run(self, query, params):
        self.events.append(("run", query, params))
        return FakeResult()


class FakeSession:
    def __init__(self, events):
        self.events = events

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute_write(self, work):
        try:
            result = work(FakeTx(self.events))
            self.events.append(("commit",))
            return result
        except Exception:
            self.events.append(("rollback",))
            raise


class FakeDriver:
    def __init__(self):
        self.events = []

    def session(self, database):
        return FakeSession(self.events)


def test_client_validator_runs_inside_transaction_and_rolls_back_on_error():
    client = Neo4jClient("bolt://unused", "unused", "unused")
    client.driver = FakeDriver()

    def reject(tx):
        client.driver.events.append(("validate",))
        raise RuntimeError("injected validation failure")

    with pytest.raises(RuntimeError, match="injected"):
        with client.atomic_writes(validator=reject):
            client._execute_write("WRITE $value", {"value": 1})
    kinds = [event[0] for event in client.driver.events]
    assert kinds == ["run", "validate", "rollback"]
    assert "commit" not in kinds


def test_validated_batch_cannot_be_split_into_partial_commits():
    client = Neo4jClient("bolt://unused", "unused", "unused")
    client.driver = FakeDriver()
    with pytest.raises(ValueError, match="不能拆分"):
        client._execute_write_batch([("WRITE", {}), ("WRITE", {})], chunk_size=1,
                                    validator=lambda tx: None)
    assert client.driver.events == []


class CollectingClient:
    def __init__(self):
        self.writes = []

    def _execute_write(self, query, params):
        self.writes.append((query, params))


def test_cleanup_has_tombstones_version_source_and_no_detach_delete():
    snap = snapshot()
    client = CollectingClient()
    projector = Neo4jSnapshotProjector(client)
    projector._queue_cleanup(build_expectation(snap), 104.0)
    statements = [query for query, _ in client.writes]
    assert any("GraphTombstone" in query for query in statements)
    assert any("type(r)" in query and "snapshot_managed=true" in query for query in statements)
    assert any("DERIVES_TO" not in query for query in statements)  # 所有受管类型统一匹配，不限三种。
    assert all("DETACH DELETE" not in query for query in statements)
    tombstone = next(query for query in statements if "GraphTombstone" in query)
    assert "old_snapshot_id" in tombstone and "new_snapshot_id" in tombstone
    assert "old_content_hash" in tombstone and "invalidated_at" in tombstone


class FakeProjector:
    def __init__(self):
        self.fail = False
        self.reconcile_result = None
        self.calls = []

    def project(self, snap, projected_at=None):
        self.calls.append(snap.snapshot_id)
        if self.fail:
            raise ProjectionValidationError({"consistent": False})
        return self.reconcile_result or consistent_report(snap, projected_at or 104.0)

    def reconcile(self, snap):
        return self.reconcile_result or consistent_report(snap)


def project(service, store, snap, projected_at):
    allocated = store.begin_capture(snap.data_source_id, started_at=snap.observed_at)
    assert allocated == snap.capture_generation
    return service.project(snap, projected_at=projected_at)


def test_failed_new_projection_preserves_old_active(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "snapshots.db")
    fake = FakeProjector()
    service = SnapshotProjectionService(store, fake)
    assert project(service, store, snapshot(), 104.0)["status"] == "projected"
    old = store.get_active("source-test").snapshot
    fake.fail = True
    fake.reconcile_result = {"consistent": False}
    with pytest.raises(ProjectionValidationError):
        project(service, store, snapshot("s2", 200, "text", generation=2), 204.0)
    assert store.get_active("source-test").snapshot.snapshot_id == old.snapshot_id
    assert store.get("source-test", "s2").status == "failed"


def test_graph_commit_with_lost_sqlite_receipt_recovers_by_read_after_failure(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "snapshots.db")
    fake = FakeProjector()
    service = SnapshotProjectionService(store, fake)
    original = store.complete_projection
    calls = 0

    def lose_first_receipt(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1 and not kwargs.get("recovery"):
            raise RuntimeError("injected SQLite receipt loss")
        return original(*args, **kwargs)

    store.complete_projection = lose_first_receipt
    outcome = project(service, store, snapshot(), 104.0)
    assert outcome["recovered"] is True
    assert store.get_active("source-test").snapshot.snapshot_id == "s1"
    assert store.audit("source-test")[-1]["event_type"] == "projection_recovered"


def test_active_rebuild_uses_same_validated_path(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "snapshots.db")
    fake = FakeProjector()
    service = SnapshotProjectionService(store, fake)
    project(service, store, snapshot(), 104.0)
    fake.reconcile_result = None
    result = service.rebuild_active("source-test", projected_at=105.0)
    assert result["status"] == "projected"
    assert fake.calls == ["s1", "s1"]
    assert any(item["event_type"] == "rebuild_begin" for item in store.audit("source-test"))


def test_reconcile_unavailable_after_failure_preserves_original_error_and_old_active(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "snapshots.db")
    fake = FakeProjector()
    service = SnapshotProjectionService(store, fake)
    project(service, store, snapshot(), 104.0)
    fake.fail = True

    def unavailable(_):
        raise ConnectionError("injected reconcile outage")

    fake.reconcile = unavailable
    with pytest.raises(ProjectionValidationError) as captured:
        project(service, store, snapshot("s2", 200, "text", generation=2), 204.0)
    assert "对账也不可用" in str(captured.value.__notes__)
    assert store.get_active("source-test").snapshot.snapshot_id == "s1"
    assert store.get("source-test", "s2").status == "failed"
