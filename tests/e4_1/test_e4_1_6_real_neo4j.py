"""E4.1 真实 Neo4j 写场景；仅使用隔离 data_source/database ID。"""
from __future__ import annotations

import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.graph_builder.models import (
    ColumnIR, DatabaseIR, RelationshipIR, SchemaExtractResult, TableIR,
)
from core.graph_builder.snapshot_projection import (
    Neo4jSnapshotProjector, ProjectionValidationError, SnapshotProjectionService,
)
from core.graph_builder.loader.weight_initializer import rebalance_with_history
from core.metadata.snapshot import MetadataSnapshot
from core.metadata.snapshot_store import MetadataSnapshotStore, SnapshotStateError


@pytest.fixture
def real_neo4j_client():
    try:
        import config
        from core.knowledge.neo4j_client import Neo4jClient
        client = Neo4jClient(
            config.NEO4J_URI, config.NEO4J_USER, config.NEO4J_PASSWORD,
            config.NEO4J_DATABASE, connection_timeout=3,
        )
        if not client.connect():
            raise ConnectionError("connect returned false")
    except Exception as exc:
        pytest.skip(f"真实 Neo4j 不可用：{type(exc).__name__}")
        return None
    try:
        yield client
    finally:
        client.close()


def schema(database_id: str, version: int) -> SchemaExtractResult:
    orders_columns = [ColumnIR(name="id", data_type="bigint" if version == 1 else "numeric"),
                      ColumnIR(name="user_id", data_type="bigint")]
    if version >= 2:
        orders_columns.append(ColumnIR(name="amount", data_type="decimal"))
    tables = [TableIR(name=f"orders_{database_id}", database=f"sales_{database_id}",
                      database_id=database_id, columns=orders_columns)]
    if version == 1:
        tables.append(TableIR(name=f"users_{database_id}", database=f"sales_{database_id}",
                              database_id=database_id,
                              columns=[ColumnIR(name="id", data_type="bigint")]))
    else:
        tables.append(TableIR(name=f"products_{database_id}", database=f"sales_{database_id}",
                              database_id=database_id,
                              columns=[ColumnIR(name="id", data_type="bigint")]))
    relationships = []
    if version == 1:
        relationships.append(RelationshipIR(
            from_database=f"sales_{database_id}", from_database_id=database_id,
            from_table=f"orders_{database_id}", from_column="user_id",
            to_database=f"sales_{database_id}", to_database_id=database_id,
            to_table=f"users_{database_id}", to_column="id",
        ))
    return SchemaExtractResult(
        databases=[DatabaseIR(id=database_id, database_id=database_id,
                              name=f"sales_{database_id}", db_type="postgresql")],
        tables=tables, relationships=relationships,
    )


def snap(data_source_id: str, database_id: str, snapshot_id: str, version: int,
         captured_at: float, generation: int) -> MetadataSnapshot:
    return MetadataSnapshot.capture(
        data_source_id, schema(database_id, version), capture_generation=generation,
        source_updated_at=None, observed_at=captured_at - 1, captured_at=captured_at,
        snapshot_created_at=captured_at + 1, snapshot_id=snapshot_id,
    )


def managed_relation(client, database_id: str, from_column: str):
    return client.execute_query("""
        MATCH (from:Table {database_id:$database_id})-[r:CONNECTS {from_column:$from_column}]->()
        RETURN r.occurrence_count AS occurrence_count,
               coalesce(r.snapshot_managed,false) AS managed, r.content_hash AS content_hash
    """, {"database_id": database_id, "from_column": from_column}, raise_on_error=True)


def cleanup(client, data_source_id: str, database_id: str):
    # 所有条件均限定为本测试生成的 ID，禁止清空现有图谱。
    client.execute_query("""
        MATCH (n) WHERE n.database_id=$database_id OR n.data_source_id=$data_source_id
        DETACH DELETE n
    """, {"database_id": database_id, "data_source_id": data_source_id}, raise_on_error=True)
    client.execute_query("""
        MATCH (b:JoinLearningBatch) WHERE b.source_sql_id STARTS WITH $prefix
        DETACH DELETE b
    """, {"prefix": data_source_id}, raise_on_error=True)


def test_real_neo4j_snapshot_lifecycle_failures_rebuild_and_join_concurrency(
    real_neo4j_client, tmp_path,
):
    client = real_neo4j_client
    suffix = uuid.uuid4().hex[:12]
    data_source_id = f"e4_1_test_{suffix}"
    database_id = f"e4_1_db_{suffix}"
    base = time.time() - 30
    store = MetadataSnapshotStore(tmp_path / "real-snapshots.db")
    projector = Neo4jSnapshotProjector(client)
    service = SnapshotProjectionService(store, projector)
    late_generation = store.begin_capture(data_source_id, started_at=base - 20)
    first_generation = store.begin_capture(data_source_id, started_at=base - 1)
    second_generation = store.begin_capture(data_source_id, started_at=base + 9)
    third_generation = store.begin_capture(data_source_id, started_at=base + 19)
    s1 = snap(data_source_id, database_id, f"s1_{suffix}", 1, base, first_generation)
    s2 = snap(data_source_id, database_id, f"s2_{suffix}", 2, base + 10, second_generation)
    s3 = snap(data_source_id, database_id, f"s3_{suffix}", 3, base + 20, third_generation)
    try:
        first = service.project(s1, projected_at=base + 2)
        assert first["report"]["consistent"] is True
        assert first["report"]["actual_counts"] == {
            "databases": 1, "tables": 2, "columns": 3, "concepts": 0, "relationships": 1,
        }
        assert store.get_active(data_source_id).snapshot.snapshot_id == s1.snapshot_id
        duplicate = service.project(s1, projected_at=base + 3)
        assert duplicate["status"] == "duplicate_active"

        join = [{
            "left_table": f"orders_{database_id}", "right_table": f"users_{database_id}",
            "from_column": "customer_id", "to_column": "id", "join_type": "LEFT JOIN",
        }]
        learned = rebalance_with_history(
            join, client, source_sql_id=f"{data_source_id}:join", sql_sha256="a" * 64,
        )
        assert learned["created"] == 1 and learned["duplicate"] == 0
        repeated = rebalance_with_history(
            join, client, source_sql_id=f"{data_source_id}:join", sql_sha256="a" * 64,
        )
        assert repeated["duplicate"] == 1
        relation = managed_relation(client, database_id, "customer_id")
        assert relation[0]["occurrence_count"] == 1 and relation[0]["managed"] is False

        # 手工／历史关系阻止 stale users 节点删除：必须整批回滚并保留 s1。
        with pytest.raises(ProjectionValidationError):
            service.project(s2, projected_at=base + 12)
        assert store.get_active(data_source_id).snapshot.snapshot_id == s1.snapshot_id
        assert store.get(data_source_id, s2.snapshot_id).status == "failed"
        assert projector.reconcile(s1)["consistent"] is True
        assert client.execute_query(
            "MATCH (t:GraphTombstone {data_source_id:$id}) RETURN count(t) AS count",
            {"id": data_source_id}, raise_on_error=True,
        )[0]["count"] == 0

        # 只移除本测试的阻塞历史关系后重试，允许受管陈旧对象带 Tombstone 删除。
        client.execute_query("""
            MATCH (from:Table {database_id:$database_id})-[r:CONNECTS {from_column:'customer_id'}]->()
            WHERE NOT coalesce(r.snapshot_managed,false) DELETE r
        """, {"database_id": database_id}, raise_on_error=True)
        second = service.project(s2, projected_at=base + 13)
        assert second["report"]["consistent"] is True
        assert store.get_active(data_source_id).snapshot.snapshot_id == s2.snapshot_id
        assert client.execute_query(
            "MATCH (t:Table {database_id:$db,name:$name}) RETURN count(t) AS count",
            {"db": database_id, "name": f"users_{database_id}"}, raise_on_error=True,
        )[0]["count"] == 0
        tombstones = client.execute_query(
            "MATCH (t:GraphTombstone {data_source_id:$id}) RETURN count(t) AS count",
            {"id": data_source_id}, raise_on_error=True,
        )[0]["count"]
        assert tombstones >= 3  # 旧关系、旧 users 字段和 users 表。

        # 仓内晚到和绕过仓的旧投影都不能覆盖 s2。
        late = snap(data_source_id, database_id, f"s0_{suffix}", 1, base - 10, late_generation)
        with pytest.raises(SnapshotStateError):
            service.project(late, projected_at=base + 14)
        with pytest.raises(ProjectionValidationError):
            projector.project(s1, projected_at=base + 15)
        assert projector.reconcile(s2)["consistent"] is True

        # 人为破坏 Hash，精确对账必须发现；active 重建走同一验证路径修复。
        client.execute_query("""
            MATCH (t:Table {database_id:$db,snapshot_managed:true})
            SET t.content_hash=$bad
        """, {"db": database_id, "bad": "0" * 64}, raise_on_error=True)
        corrupted = projector.reconcile(s2)
        assert corrupted["consistent"] is False
        assert corrupted["content_hash_mismatch"]["tables"]
        rebuilt = service.rebuild_active(data_source_id, projected_at=base + 16)
        assert rebuilt["report"]["consistent"] is True

        # Neo4j 真实提交后注入 SQLite 回执丢失，read-after-failure 应恢复 s3。
        original_complete = store.complete_projection
        injected = {"done": False}

        def lose_receipt(*args, **kwargs):
            if not injected["done"] and not kwargs.get("recovery"):
                injected["done"] = True
                raise RuntimeError("injected receipt loss after real Neo4j commit")
            return original_complete(*args, **kwargs)

        store.complete_projection = lose_receipt
        recovered = service.project(s3, projected_at=base + 22)
        assert recovered["recovered"] is True
        assert recovered["report"]["consistent"] is True
        assert store.get_active(data_source_id).snapshot.snapshot_id == s3.snapshot_id
        store.complete_projection = original_complete

        # 8 路并发学习同一新事件：唯一约束只允许一批增加 occurrence_count。
        concurrent_join = [{
            "left_table": f"orders_{database_id}", "right_table": f"products_{database_id}",
            "from_column": "product_id", "to_column": "id", "join_type": "LEFT JOIN",
        }]
        def learn_once(_):
            return rebalance_with_history(
                concurrent_join, client, source_sql_id=f"{data_source_id}:concurrent",
                sql_sha256="b" * 64,
            )
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(learn_once, range(8)))
        assert sum(not outcome["duplicate"] for outcome in outcomes) == 1
        assert sum(bool(outcome["duplicate"]) for outcome in outcomes) == 7
        concurrent_relation = managed_relation(client, database_id, "product_id")
        assert concurrent_relation[0]["occurrence_count"] == 1

        # 最终对账可重复执行，且 Neo4j 子集不冒充实库统计。
        final_report = projector.reconcile(s3)
        assert final_report["consistent"] is True
        assert final_report["projection_lag_seconds"] is not None
        assert final_report["unmanaged_relationships"]
        assert s3.source_updated_at is None
    finally:
        cleanup(client, data_source_id, database_id)


def test_real_process_crash_after_graph_commit_recovers_without_duplicate_projection(
    real_neo4j_client, tmp_path,
):
    import subprocess
    import sys
    from pathlib import Path

    client = real_neo4j_client
    suffix = uuid.uuid4().hex[:12]
    data_source_id = f"e4_1_crash_{suffix}"
    database_id = f"e4_1_crash_db_{suffix}"
    store_path = tmp_path / "crash-store.db"
    store = MetadataSnapshotStore(store_path)
    captured_at = time.time() - 20
    generation = store.begin_capture(data_source_id, started_at=captured_at - 1)
    snapshot = snap(
        data_source_id, database_id, f"crash_s1_{suffix}", 1, captured_at, generation,
    )
    snapshot_path = tmp_path / "snapshot.json"
    snapshot_path.write_text(snapshot.to_json(), encoding="utf-8")
    script = Path(__file__).resolve().parents[2] / "scripts/e4_1/crash_after_graph_commit.py"
    try:
        completed = subprocess.run(
            [sys.executable, str(script), str(snapshot_path), str(store_path)],
            cwd=Path(__file__).resolve().parents[2], timeout=30, check=False,
            capture_output=True, text=True,
        )
        assert completed.returncode == 23, completed.stderr[-1000:]
        store = MetadataSnapshotStore(store_path)
        assert store.get_active(data_source_id) is None
        assert store.get(data_source_id, snapshot.snapshot_id).status == "projecting"
        projector = Neo4jSnapshotProjector(client)
        assert projector.reconcile(snapshot)["consistent"] is True
        recovered = SnapshotProjectionService(store, projector).recover_receipt(
            data_source_id, snapshot.snapshot_id,
        )
        assert recovered["recovered"] is True
        assert store.get_active(data_source_id).snapshot.snapshot_id == snapshot.snapshot_id
        assert projector.reconcile(snapshot)["consistent"] is True
        # 恢复后再次读取不会重复创建受管对象。
        assert recovered["report"]["actual_counts"] == {
            "databases": 1, "tables": 2, "columns": 3, "concepts": 0, "relationships": 1,
        }
    finally:
        cleanup(client, data_source_id, database_id)



def test_real_neo4j_generation_projector_race_and_stale_write_rejected(
    real_neo4j_client, tmp_path,
):
    import threading

    client = real_neo4j_client
    suffix = uuid.uuid4().hex[:12]
    data_source_id = f"e4_1_test_race_{suffix}"
    database_id = f"e4_1_db_race_{suffix}"
    base = time.time() - 20
    store = MetadataSnapshotStore(tmp_path / "race.db")
    old_generation = store.begin_capture(data_source_id, started_at=base - 1)
    new_generation = store.begin_capture(data_source_id, started_at=base + 9)
    old = snap(data_source_id, database_id, f"race_old_{suffix}", 1, base, old_generation)
    new = snap(data_source_id, database_id, f"race_new_{suffix}", 2, base + 10, new_generation)
    projector = Neo4jSnapshotProjector(client)
    barrier = threading.Barrier(3)

    def compete(snapshot):
        barrier.wait(timeout=5)
        try:
            return projector.project(snapshot)
        except ProjectionValidationError as exc:
            return exc

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            old_future = pool.submit(compete, old)
            new_future = pool.submit(compete, new)
            barrier.wait(timeout=5)
            old_outcome = old_future.result(timeout=30)
            new_outcome = new_future.result(timeout=30)
        assert isinstance(new_outcome, dict) and new_outcome["consistent"] is True
        assert isinstance(old_outcome, dict) or isinstance(old_outcome, ProjectionValidationError)
        final = projector.reconcile(new)
        assert final["consistent"] is True
        assert final["marker"]["capture_generation"] == new_generation

        # 新 generation 已提交后，旧投影者再次 stale write 必须事务回滚。
        with pytest.raises(ProjectionValidationError) as stale:
            projector.project(old)
        assert stale.value.report["consistent"] is False
        assert projector.reconcile(new)["consistent"] is True
    finally:
        cleanup(client, data_source_id, database_id)
