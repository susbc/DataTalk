"""E4.1.5 低基数指标、采集边界和统一入口插桩测试。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from core.graph_builder.snapshot_projection import Neo4jSnapshotProjector, build_expectation
from core.metadata.service import MetadataService
from core.observability.instrumentation import measure_a2a, measure_join_learning, measure_sql
from core.observability.metrics import MetricsRegistry, configured_data_class, metrics
from tests.e2.test_e2_2_metadata_graph import gateway, make_identity
from tests.e4_1.test_e4_1_3_projection import actual_from, marker_from, snapshot


@pytest.fixture(autouse=True)
def clean_metrics():
    metrics.reset()
    yield
    metrics.reset()


def series(registry, group, name):
    return registry.snapshot()[group][name]


def test_data_class_is_explicit_and_invalid_configuration_is_unknown(monkeypatch):
    monkeypatch.delenv("DATATALK_DATA_CLASS", raising=False)
    assert configured_data_class() == "unknown"
    for value in ("test", "manual", "business", "unknown"):
        monkeypatch.setenv("DATATALK_DATA_CLASS", value)
        assert configured_data_class() == value
    monkeypatch.setenv("DATATALK_DATA_CLASS", "production-looking-guess")
    assert configured_data_class() == "unknown"


def test_sensitive_and_high_cardinality_labels_are_rejected():
    registry = MetricsRegistry()
    for key in ("sql", "prompt", "token", "user_query", "tenant_id", "snapshot_id", "event_id"):
        with pytest.raises(ValueError, match="白名单"):
            registry.inc("datatalk_safe_total", **{key: "secret-or-high-cardinality"})
    with pytest.raises(ValueError, match="标签值"):
        registry.inc("datatalk_safe_total", operation="x" * 1000)


def test_counter_gauge_histogram_and_prometheus_are_consistent(monkeypatch):
    monkeypatch.setenv("DATATALK_DATA_CLASS", "test")
    registry = MetricsRegistry()
    registry.inc("datatalk_requests_total", operation="op", status="success")
    registry.inc("datatalk_requests_total", operation="op", status="success")
    registry.set_gauge("datatalk_backlog", 3, operation="op")
    registry.observe("datatalk_latency_seconds", 0.003, operation="op")
    registry.observe("datatalk_latency_seconds", 2.0, operation="op")
    histogram = series(registry, "histograms", "datatalk_latency_seconds")[0]
    assert histogram["count"] == 2
    assert histogram["buckets"][-1] == 2
    assert histogram["buckets"][0] == 0
    assert histogram["buckets"][1] == 1
    assert histogram["buckets"][-2] == 2
    assert all(item["labels"]["data_class"] == "test"
               for item in series(registry, "counters", "datatalk_requests_total"))
    text = registry.prometheus()
    assert 'datatalk_requests_total{data_class="test",operation="op",status="success"} 2.0' in text
    assert 'le="+Inf"} 2' in text
    assert "# TYPE datatalk_latency_seconds histogram" in text


def test_concurrent_counter_is_exact():
    registry = MetricsRegistry()
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda _: registry.inc("datatalk_concurrent_total", operation="op"), range(1000)))
    assert series(registry, "counters", "datatalk_concurrent_total")[0]["value"] == 1000


def test_sql_sync_async_and_error_instrumentation():
    @measure_sql("datatalk_sql_generation", "sync")
    def generated():
        return {"status": "success", "sql": "SELECT 1"}

    @measure_sql("datatalk_sql_generation", "async")
    async def failed():
        return {"status": "error", "error": "fixed"}

    assert generated()["status"] == "success"
    assert asyncio.run(failed())["status"] == "error"
    rows = series(metrics, "counters", "datatalk_sql_generation_requests_total")
    assert {(row["labels"]["operation"], row["labels"]["status"], row["value"]) for row in rows} == {
        ("sync", "success", 1), ("async", "error", 1),
    }


def test_metadata_count_tables_does_not_double_count_list_tables():
    service = MetadataService()
    result = service.count_tables()
    assert result.data == 0
    rows = series(metrics, "counters", "datatalk_metadata_queries_total")
    assert len(rows) == 1
    assert rows[0]["labels"]["operation"] == "list_tables"
    assert rows[0]["labels"]["status"] == "unavailable"


def test_mcp_gateway_records_actual_tool_result_without_sensitive_labels():
    gw = gateway()
    response = gw.invoke("list_databases", {}, make_identity())
    assert response["ok"] is True
    rows = series(metrics, "counters", "datatalk_mcp_tool_invocations_total")
    assert rows[0]["labels"]["operation"] == "list_databases"
    assert rows[0]["labels"]["status"] == "success"
    assert not (set(rows[0]["labels"]) & {"sql", "user_query", "token", "tenant_id"})


def test_snapshot_reconcile_sets_freshness_lag_and_version_difference():
    snap = snapshot()
    expectation = build_expectation(snap)
    projector = Neo4jSnapshotProjector(object())
    projector._read_actual = lambda *args, **kwargs: (
        actual_from(expectation), marker_from(expectation), [],
    )
    report = projector.reconcile(snap)
    assert report["consistent"] is True
    assert series(metrics, "gauges", "datatalk_snapshot_version_difference")[0]["value"] == 0
    assert series(metrics, "gauges", "datatalk_graph_projection_lag_seconds")[0]["value"] == 4
    assert series(metrics, "gauges", "datatalk_metadata_snapshot_freshness_seconds")[0]["value"] >= 0


def test_join_duplicate_and_a2a_recovery_metrics_have_fixed_labels():
    @measure_join_learning
    def learn(duplicate):
        return {"duplicate": int(duplicate), "event_id": "not-a-label"}

    learn(False)
    learn(True)
    assert series(metrics, "counters", "datatalk_join_learning_duplicates_total")[0]["value"] == 1

    @measure_a2a
    async def execute():
        return SimpleNamespace(status=SimpleNamespace(value="completed"))

    asyncio.run(execute())
    rows = series(metrics, "counters", "datatalk_a2a_requests_total")
    assert rows[0]["labels"]["transport"] == "jsonrpc"
    assert rows[0]["labels"]["status"] == "success"
