"""E4.1 真实 Neo4j 性能采样；只写隔离测试对象并输出脱敏 JSON。"""
# ruff: noqa: E402
from __future__ import annotations

import json
import math
import statistics
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.graph_builder.loader.neo4j_writer import Neo4jGraphBuilder
from core.graph_builder.loader.weight_initializer import rebalance_with_history
from core.graph_builder.models import ColumnIR, DatabaseIR, RelationshipIR, SchemaExtractResult, TableIR
from core.graph_builder.snapshot_projection import Neo4jSnapshotProjector, SnapshotProjectionService
from core.knowledge.neo4j_client import Neo4jClient
from core.metadata.service import MetadataService
from core.metadata.snapshot import MetadataSnapshot
from core.metadata.snapshot_store import MetadataSnapshotStore
from core.observability.metrics import metrics

TABLES = 20
COLUMNS_PER_TABLE = 8


def summary(samples: list[float]) -> dict:
    ordered = sorted(samples)
    return {
        "samples": len(samples), "min_ms": round(min(ordered) * 1000, 3),
        "median_ms": round(statistics.median(ordered) * 1000, 3),
        "p95_ms": round(ordered[max(0, math.ceil(len(ordered) * 0.95) - 1)] * 1000, 3),
        "p99_ms": round(ordered[max(0, math.ceil(len(ordered) * 0.99) - 1)] * 1000, 3),
        "max_ms": round(max(ordered) * 1000, 3),
    }


def make_schema(database_id: str) -> SchemaExtractResult:
    tables = []
    relationships = []
    for index in range(TABLES):
        name = f"bench_{index}_{database_id}"
        tables.append(TableIR(
            name=name, database=f"sales_{database_id}", database_id=database_id,
            columns=[ColumnIR(name="id", data_type="bigint")] + [
                ColumnIR(name=f"value_{column}", data_type="text")
                for column in range(1, COLUMNS_PER_TABLE)
            ],
        ))
        if index:
            previous = f"bench_{index - 1}_{database_id}"
            relationships.append(RelationshipIR(
                from_database=f"sales_{database_id}", from_database_id=database_id,
                from_table=previous, from_column="id",
                to_database=f"sales_{database_id}", to_database_id=database_id,
                to_table=name, to_column="id",
            ))
    return SchemaExtractResult(
        databases=[DatabaseIR(id=database_id, database_id=database_id,
                              name=f"sales_{database_id}", db_type="postgresql")],
        tables=tables, relationships=relationships,
    )


def main() -> None:
    import config

    suffix = uuid.uuid4().hex[:12]
    data_source_id = f"e4_1_bench_{suffix}"
    database_id = f"e4_1_bench_db_{suffix}"
    store_path = ROOT / ".tmp/e4_1-benchmark" / f"store-{suffix}.db"
    store_path.parent.mkdir(parents=True, exist_ok=True)
    client = Neo4jClient(
        config.NEO4J_URI, config.NEO4J_USER, config.NEO4J_PASSWORD,
        config.NEO4J_DATABASE, connection_timeout=3,
    )
    if not client.connect():
        raise ConnectionError("真实 Neo4j 不可用")
    metrics.reset()
    result = make_schema(database_id)
    samples: dict[str, list[float]] = {
        "legacy_loader_write_commit": [], "snapshot_initial_project": [],
        "snapshot_rebuild_exact_validate": [], "snapshot_reconcile": [],
        "join_duplicate_rejected": [], "metrics_inc_observe_1000_batch": [],
    }
    try:
        builder = Neo4jGraphBuilder(client)
        for _ in range(5):
            started = time.perf_counter()
            with client.atomic_writes():
                builder.build(result)
            samples["legacy_loader_write_commit"].append(time.perf_counter() - started)

        captured = time.time() - 2
        store = MetadataSnapshotStore(store_path)
        generation = store.begin_capture(data_source_id, started_at=captured - 1)
        snapshot = MetadataSnapshot.capture(
            data_source_id, result, capture_generation=generation,
            source_updated_at=None, observed_at=captured - 1,
            captured_at=captured, snapshot_created_at=captured + 1, snapshot_id=f"bench_{suffix}",
        )
        service = SnapshotProjectionService(store, Neo4jSnapshotProjector(client))
        started = time.perf_counter()
        initial = service.project(snapshot)
        samples["snapshot_initial_project"].append(time.perf_counter() - started)
        if not initial["report"]["consistent"]:
            raise RuntimeError("初始快照投影不一致")
        for _ in range(5):
            started = time.perf_counter()
            rebuilt = service.rebuild_active(data_source_id)
            samples["snapshot_rebuild_exact_validate"].append(time.perf_counter() - started)
            if not rebuilt["report"]["consistent"]:
                raise RuntimeError("重建快照投影不一致")
        for _ in range(10):
            started = time.perf_counter()
            report = service.projector.reconcile(snapshot)
            samples["snapshot_reconcile"].append(time.perf_counter() - started)
            if not report["consistent"]:
                raise RuntimeError("只读对账不一致")

        join = [{
            "left_table": f"bench_0_{database_id}", "right_table": f"bench_1_{database_id}",
            "from_column": "customer_id", "to_column": "id", "join_type": "LEFT JOIN",
        }]
        rebalance_with_history(
            join, client, source_sql_id=f"{data_source_id}:join", sql_sha256="c" * 64,
        )
        for _ in range(10):
            started = time.perf_counter()
            duplicate = rebalance_with_history(
                join, client, source_sql_id=f"{data_source_id}:join", sql_sha256="c" * 64,
            )
            samples["join_duplicate_rejected"].append(time.perf_counter() - started)
            if not duplicate["duplicate"]:
                raise RuntimeError("重复 JOIN 未被拒绝")
        started = time.perf_counter()
        for _ in range(1000):
            metrics.inc("datatalk_benchmark_requests_total", operation="benchmark", status="success")
            metrics.observe("datatalk_benchmark_duration_seconds", 0.001,
                            operation="benchmark", status="success")
        samples["metrics_inc_observe_1000_batch"].append(time.perf_counter() - started)
        # 真实 Metadata 入口采样，结果本身不写入报告。
        MetadataService(neo4j_client=client).list_databases()
    finally:
        client.execute_query("""
            MATCH (n) WHERE n.database_id=$database_id OR n.data_source_id=$data_source_id
            DETACH DELETE n
        """, {"database_id": database_id, "data_source_id": data_source_id}, raise_on_error=True)
        client.execute_query("""
            MATCH (b:JoinLearningBatch) WHERE b.source_sql_id STARTS WITH $prefix
            DETACH DELETE b
        """, {"prefix": data_source_id}, raise_on_error=True)
        client.close()

    operations = {name: summary(values) for name, values in samples.items()}
    legacy_median = operations["legacy_loader_write_commit"]["median_ms"]
    snapshot_median = operations["snapshot_rebuild_exact_validate"]["median_ms"]
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "data_class": "test", "environment": "本机真实 Neo4j；非生产集群",
        "schema": {"databases": 1, "tables": TABLES,
                   "columns": TABLES * COLUMNS_PER_TABLE, "relationships": TABLES - 1},
        "operations": operations,
        "snapshot_vs_legacy_median_ratio": round(snapshot_median / legacy_median, 3),
        "metrics_batch_average_microseconds_per_inc_observe": round(
            operations["metrics_inc_observe_1000_batch"]["median_ms"] * 1000 / 1000, 3,
        ),
        "notes": [
            "样本量较小，p95/p99 为最近秩估计，只用于当前环境回归比较。",
            "快照路径包含版本标记、失效治理、事务内精确键集合/Hash 校验和提交后对账。",
            "所有测试对象已按隔离 ID 清理；source_updated_at 未知保持 null。",
        ],
    }
    output = ROOT / "docs/e4_1/real-neo4j-performance.json"
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    metrics_output = ROOT / "docs/e4_1/test-metrics-snapshot.json"
    metrics_output.write_text(json.dumps(metrics.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
