"""E4.1.2 Schema Diff、权威仓、generation 排序和投影状态机测试。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.graph_builder.models import (
    ColumnIR, DatabaseIR, RelationshipIR, SchemaExtractResult, TableIR,
)
from core.metadata.schema_diff import diff_snapshots
from core.metadata.snapshot import MetadataSnapshot
from core.metadata.snapshot_store import (
    MetadataSnapshotStore, SnapshotConflictError, SnapshotStateError,
)


def make_ir(*, data_type="bigint", extra_column=False, second_table=False, relation=False):
    tables = [TableIR(
        name="orders", database="sales", database_id="db-test", description="订单",
        columns=[ColumnIR(name="id", data_type=data_type)] + (
            [ColumnIR(name="amount", data_type="decimal")] if extra_column else []
        ),
    )]
    if second_table:
        tables.append(TableIR(
            name="users", database="sales", database_id="db-test",
            columns=[ColumnIR(name="id", data_type="bigint")],
        ))
    relationships = [RelationshipIR(
        from_database="sales", from_database_id="db-test", from_table="orders", from_column="id",
        to_database="sales", to_database_id="db-test", to_table="users", to_column="id",
    )] if relation else []
    return SchemaExtractResult(
        databases=[DatabaseIR(id="db-test", database_id="db-test", name="sales")],
        tables=tables, relationships=relationships,
    )


def snapshot(snapshot_id, captured_at, result=None, generation=1, **kwargs):
    return MetadataSnapshot.capture(
        "source-test", result or make_ir(), capture_generation=generation, source_updated_at=None,
        observed_at=captured_at - 1, captured_at=captured_at,
        snapshot_created_at=captured_at + 1, snapshot_id=snapshot_id, **kwargs,
    )


def prepare(store, snap):
    allocated = store.begin_capture(snap.data_source_id, started_at=snap.observed_at)
    assert allocated == snap.capture_generation
    return snap


def activate(store, snap, projected_at, *, allocated=False):
    if not allocated:
        prepare(store, snap)
    store.import_snapshot(snap, imported_at=projected_at - 1)
    assert store.begin_projection(snap.data_source_id, snap.snapshot_id, started_at=projected_at - 1)
    return store.complete_projection(
        snap.data_source_id, snap.snapshot_id, projected_at=projected_at,
        validation={"exact": True},
    )


def test_initial_and_empty_diff_have_exact_entity_counts():
    first = snapshot("s1", 100)
    initial = diff_snapshots(None, first)
    assert initial.counts == {"added": 3, "removed": 0, "changed": 0}
    assert initial.added["databases"] and initial.added["tables"] and initial.added["columns"]
    assert diff_snapshots(first, first).is_empty


def test_table_column_relationship_add_change_delete_are_precise():
    before = snapshot("s1", 100, make_ir(second_table=True, relation=True), generation=1)
    after = snapshot("s2", 200, make_ir(data_type="numeric", extra_column=True), generation=2)
    diff = diff_snapshots(before, after)
    assert diff.counts == {"added": 1, "removed": 3, "changed": 1}
    assert diff.added["columns"][0]["after"]["name"] == "amount"
    assert diff.changed["columns"][0]["before"]["data_type"] == "bigint"
    assert diff.changed["columns"][0]["after"]["data_type"] == "numeric"
    assert diff.removed["tables"][0]["before"]["name"] == "users"
    assert len(diff.removed["relationships"]) == 1
    assert diff.removed["columns"][0]["before"]["name"] == "id"


def test_duplicate_object_keys_are_rejected():
    duplicate = make_ir()
    duplicate.tables.append(duplicate.tables[0].model_copy(deep=True))
    snap = snapshot("duplicate", 100, duplicate)
    with pytest.raises(ValueError, match="重复稳定对象键"):
        diff_snapshots(None, snap)


def test_store_duplicate_conflict_and_incomplete_never_active(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "snapshots.db")
    snap = prepare(store, snapshot("s1", 100))
    first = store.import_snapshot(snap, imported_at=102)
    second = store.import_snapshot(snap, imported_at=103)
    assert not first.duplicate and second.duplicate
    assert len(store.list("source-test")) == 1
    tampered = MetadataSnapshot.from_dict({
        **snapshot("other", 100, make_ir(data_type="text")).to_dict(), "snapshot_id": "s1",
    })
    with pytest.raises(SnapshotConflictError):
        store.import_snapshot(tampered)
    incomplete = prepare(store, snapshot("partial", 200, is_complete=False, generation=2))
    assert store.import_snapshot(incomplete).status == "incomplete"
    with pytest.raises(SnapshotStateError, match="不完整"):
        store.begin_projection("source-test", "partial")
    assert store.get_active("source-test") is None


def test_active_advances_only_after_complete_and_rebuild_is_explicit(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "snapshots.db")
    snap = prepare(store, snapshot("s1", 100))
    store.import_snapshot(snap)
    assert store.get_active("source-test") is None
    store.begin_projection("source-test", "s1", started_at=103)
    assert store.get_active("source-test") is None
    store.complete_projection("source-test", "s1", projected_at=104)
    assert store.get_active("source-test").snapshot.projected_at == 104
    assert not store.begin_projection("source-test", "s1")
    assert store.begin_projection("source-test", "s1", rebuild=True, started_at=105)
    store.complete_projection("source-test", "s1", projected_at=106)
    events = store.audit("source-test")
    assert any(item["event_type"] == "rebuild_begin" and item["details"]["rebuild"] for item in events)


def test_failed_or_late_projection_preserves_previous_active(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "snapshots.db")
    late_generation = store.begin_capture("source-test", started_at=40)
    old = snapshot("s1", 100, generation=2)
    activate(store, old, 104)
    failed = snapshot("s2", 200, make_ir(data_type="text"), generation=3)
    prepare(store, failed)
    store.import_snapshot(failed)
    store.begin_projection("source-test", "s2")
    store.fail_projection("source-test", "s2", failed_at=204, reason="injected failure")
    assert store.get_active("source-test").snapshot.snapshot_id == "s1"
    late = snapshot("s0", 50, generation=late_generation)
    assert store.import_snapshot(late).status == "late_superseded"
    with pytest.raises(SnapshotStateError, match="旧|晚到"):
        store.begin_projection("source-test", "s0")
    assert store.get_active("source-test").snapshot.snapshot_id == "s1"


def test_newer_complete_projection_replaces_active_and_keeps_audit(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "snapshots.db")
    activate(store, snapshot("s1", 100, generation=1), 104)
    activate(store, snapshot("s2", 200, make_ir(extra_column=True), generation=2), 204)
    assert store.get_active("source-test").snapshot.snapshot_id == "s2"
    assert len(store.list("source-test")) == 2
    audit = store.audit("source-test")
    assert [item["event_type"] for item in audit].count("projection_complete") == 2
    assert all(item["details"] for item in audit)


def test_recovery_receipt_requires_explicit_recovery_path(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "snapshots.db")
    snap = prepare(store, snapshot("s1", 100))
    store.import_snapshot(snap)
    store.begin_projection("source-test", "s1")
    store.fail_projection("source-test", "s1", reason="receipt lost")
    with pytest.raises(SnapshotStateError):
        store.complete_projection("source-test", "s1", projected_at=105)
    recovered = store.complete_projection(
        "source-test", "s1", projected_at=105, recovery=True,
        validation={"marker_hash": snap.content_hash, "exact": True},
    )
    assert recovered.status == "projected"
    assert store.audit("source-test")[-1]["event_type"] == "projection_recovered"


def test_concurrent_duplicate_import_has_one_side_effect(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "snapshots.db")
    snap = prepare(store, snapshot("s1", 100))
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: store.import_snapshot(snap), range(16)))
    assert sum(not result.duplicate for result in results) == 1
    assert sum(result.duplicate for result in results) == 15
    assert len(store.list("source-test")) == 1
    assert len(store.audit("source-test")) == 17  # 一次 capture_started 加 16 次导入审计。


def test_capture_generation_is_allocated_atomically_under_concurrency(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "generations.db")
    with ThreadPoolExecutor(max_workers=16) as pool:
        generations = list(pool.map(lambda _: store.begin_capture("source-test"), range(64)))
    assert sorted(generations) == list(range(1, 65))
    assert len(set(generations)) == 64


def test_concurrent_capture_old_starts_first_finishes_last_new_stays_active(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "capture-race.db")
    old_generation = store.begin_capture("source-test", started_at=90)
    new_generation = store.begin_capture("source-test", started_at=100)
    old = snapshot("old", 150, make_ir(data_type="text"), generation=old_generation)
    new = snapshot("new", 200, make_ir(extra_column=True), generation=new_generation)
    new_completed = threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        old_completion = pool.submit(lambda: (new_completed.wait(2), store.import_snapshot(old))[1])
        activate(store, new, 204, allocated=True)
        new_completed.set()
        assert old_completion.result().status == "late_superseded"
    with pytest.raises(SnapshotStateError, match="旧|晚到"):
        store.begin_projection("source-test", "old")
    assert store.get_active("source-test").snapshot.snapshot_id == "new"
    assert store.get_active("source-test").snapshot.capture_generation == new_generation


def test_generation_order_dominates_wall_clock_when_old_capture_has_later_timestamp(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "generation-vs-time.db")
    old_generation = store.begin_capture("source-test", started_at=90)
    new_generation = store.begin_capture("source-test", started_at=100)
    # 旧采集晚完成，甚至得到更大的 captured_at；仍必须按 generation 判旧。
    old = snapshot("old", 300, make_ir(data_type="text"), generation=old_generation)
    new = snapshot("new", 200, make_ir(extra_column=True), generation=new_generation)
    activate(store, new, 204, allocated=True)
    assert store.import_snapshot(old, imported_at=304).status == "late_superseded"
    assert store.get_active("source-test").snapshot.snapshot_id == "new"
    assert store.get_active("source-test").snapshot.capture_generation == new_generation


def test_unallocated_generation_cannot_be_imported(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "unallocated.db")
    with pytest.raises(SnapshotStateError, match="begin_capture"):
        store.import_snapshot(snapshot("bypass", 100, generation=1))



def test_stale_projecting_snapshot_cannot_win_active_generation_cas(tmp_path):
    store = MetadataSnapshotStore(tmp_path / "active-cas.db")
    old_generation = store.begin_capture("source-test", started_at=90)
    new_generation = store.begin_capture("source-test", started_at=100)
    old = snapshot("old", 150, make_ir(data_type="text"), generation=old_generation)
    new = snapshot("new", 200, make_ir(extra_column=True), generation=new_generation)
    store.import_snapshot(old)
    assert store.begin_projection("source-test", "old")
    # 旧投影仍在 projecting 时，新采集先完成并推进 active。
    activate(store, new, 204, allocated=True)
    with pytest.raises(SnapshotStateError, match="generation"):
        store.complete_projection("source-test", "old", projected_at=304)
    active = store.get_active("source-test").snapshot
    assert active.snapshot_id == "new"
    assert active.capture_generation == new_generation
