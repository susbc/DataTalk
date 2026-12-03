"""Metadata Snapshot 到 Neo4j 的单事务投影、失效治理与精确对账。"""
from __future__ import annotations

import time
from typing import Any

from core.graph_builder.loader.neo4j_writer import Neo4jGraphBuilder
from core.metadata.schema_diff import (
    _database_key, _key, _table_key, object_index,
)
from core.metadata.snapshot import MetadataSnapshot, canonical_json, sha256_text
from core.metadata.snapshot_store import MetadataSnapshotStore
from core.observability.metrics import metrics

NODE_LABELS = {
    "databases": "Database", "tables": "Table", "columns": "Column",
    "concepts": "BusinessConcept",
}
STRUCTURAL_RELATIONSHIPS = {
    "databases": ["HAS_TABLE"],
    "tables": ["HAS_TABLE", "HAS_COLUMN", "BELONGS_TO", "MAPPED_TO"],
    "columns": ["HAS_COLUMN", "BELONGS_TO"],
    "concepts": ["MAPPED_TO"],
}


class ProjectionValidationError(RuntimeError):
    def __init__(self, report: dict[str, Any]):
        super().__init__("Neo4j 快照精确验证失败，事务必须回滚")
        self.report = report


def _hash(value: dict[str, Any]) -> str:
    return sha256_text(canonical_json(value))


def build_expectation(snapshot: MetadataSnapshot) -> dict[str, Any]:
    """生成图身份、对象 Hash 与版本期望；对象键与 Schema Diff 完全一致。"""
    index = object_index(snapshot.content)
    entities: dict[str, dict[str, dict[str, Any]]] = {
        kind: {} for kind in (*NODE_LABELS, "relationships")
    }
    for item in snapshot.content["databases"]:
        key = _database_key(item)
        entities["databases"][key] = {
            "object_hash": index["databases"][key] and _hash(index["databases"][key]),
            "identity": {"database_id": item.get("database_id", item.get("id"))},
        }
    for table in snapshot.content["tables"]:
        table_key = _table_key(table)
        entities["tables"][table_key] = {
            "object_hash": _hash(index["tables"][table_key]),
            "identity": {"name": table["name"], "database_id": table.get("database_id")},
        }
        for column in table["columns"]:
            key = _key([table_key, column.get("name")])
            entities["columns"][key] = {
                "object_hash": _hash(index["columns"][key]),
                "identity": {
                    "name": column["name"], "table_name": table["name"],
                    "database_id": table.get("database_id"),
                },
            }
    for item in snapshot.content["concepts"]:
        key = _key(item.get("name"))
        entities["concepts"][key] = {
            "object_hash": _hash(index["concepts"][key]), "identity": {"name": item["name"]},
        }
    # 与现有 GraphBuilder 的端点消歧一致：缺省 database_id 时选最小 ID。
    for item in snapshot.content["relationships"]:
        from_db = item.get("from_database_id")
        to_db = item.get("to_database_id")
        if from_db is None:
            candidates = [t.get("database_id") for t in snapshot.content["tables"]
                          if t["name"] == item["from_table"]]
            from_db = min(candidates, key=lambda value: str(value)) if candidates else None
        if to_db is None:
            candidates = [t.get("database_id") for t in snapshot.content["tables"]
                          if t["name"] == item["to_table"]]
            to_db = min(candidates, key=lambda value: str(value)) if candidates else None
        matching = [key for key, value in index["relationships"].items() if value is item]
        if not matching:
            # json.loads 规范化后身份仍一致；此分支只防御未来索引实现变化。
            matching = [key for key, value in index["relationships"].items() if value == item]
        key = matching[0]
        entities["relationships"][key] = {
            "object_hash": _hash(index["relationships"][key]),
            "identity": {
                "from_table": item["from_table"], "from_database_id": from_db,
                "from_column": item["from_column"], "to_table": item["to_table"],
                "to_database_id": to_db, "to_column": item["to_column"],
            },
        }
    return {
        "data_source_id": snapshot.data_source_id, "snapshot_id": snapshot.snapshot_id,
        "capture_generation": snapshot.capture_generation,
        "schema_version": snapshot.schema_version, "content_hash": snapshot.content_hash,
        "captured_at": snapshot.captured_at, "entities": entities,
    }


def evaluate_reconciliation(
    expectation: dict[str, Any], actual_entities: dict[str, list[dict[str, Any]]],
    marker: dict[str, Any] | None, *, unmanaged_relationships: list[dict[str, Any]] | None = None,
    projected_at: float | None = None,
) -> dict[str, Any]:
    missing: dict[str, list[str]] = {}
    extra: dict[str, list[str]] = {}
    hash_mismatch: dict[str, list[dict[str, str]]] = {}
    version_mismatch: dict[str, list[str]] = {}
    duplicates: dict[str, list[str]] = {}
    expected_counts: dict[str, int] = {}
    actual_counts: dict[str, int] = {}
    for kind, expected in expectation["entities"].items():
        rows = actual_entities.get(kind, [])
        expected_counts[kind] = len(expected)
        actual_counts[kind] = len(rows)
        by_key: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_key.setdefault(row["object_key"], []).append(row)
        missing[kind] = sorted(set(expected) - set(by_key))
        extra[kind] = sorted(set(by_key) - set(expected))
        duplicates[kind] = sorted(key for key, values in by_key.items() if len(values) > 1)
        hash_mismatch[kind] = []
        version_mismatch[kind] = []
        for key in sorted(set(expected) & set(by_key)):
            row = by_key[key][0]
            if row.get("content_hash") != expected[key]["object_hash"]:
                hash_mismatch[kind].append({
                    "key": key, "expected": expected[key]["object_hash"],
                    "actual": row.get("content_hash") or "",
                })
            if (row.get("snapshot_id") != expectation["snapshot_id"]
                    or row.get("capture_generation") != expectation["capture_generation"]
                    or row.get("schema_version") != expectation["schema_version"]):
                version_mismatch[kind].append(key)
    marker_mismatches: dict[str, dict[str, Any]] = {}
    expected_marker = {
        "snapshot_id": expectation["snapshot_id"], "content_hash": expectation["content_hash"],
        "capture_generation": expectation["capture_generation"],
        "schema_version": expectation["schema_version"], "captured_at": expectation["captured_at"],
        "is_complete": True,
    }
    for key, expected in expected_marker.items():
        actual = marker.get(key) if marker else None
        if actual != expected:
            marker_mismatches[key] = {"expected": expected, "actual": actual}
    consistent = not any([
        marker is None, marker_mismatches,
        *[missing.values() and any(missing.values())],
        *[extra.values() and any(extra.values())],
        *[duplicates.values() and any(duplicates.values())],
        *[hash_mismatch.values() and any(hash_mismatch.values())],
        *[version_mismatch.values() and any(version_mismatch.values())],
    ])
    actual_projected_at = (marker or {}).get("projected_at", projected_at)
    return {
        "consistent": consistent, "data_source_id": expectation["data_source_id"],
        "snapshot_id": expectation["snapshot_id"], "content_hash": expectation["content_hash"],
        "capture_generation": expectation["capture_generation"],
        "expected_counts": expected_counts, "actual_counts": actual_counts,
        "missing": missing, "extra": extra, "content_hash_mismatch": hash_mismatch,
        "snapshot_version_mismatch": version_mismatch, "duplicates": duplicates,
        "marker": marker, "marker_mismatch": marker_mismatches,
        "unmanaged_relationships": unmanaged_relationships or [],
        "projected_at": actual_projected_at,
        "projection_lag_seconds": (
            max(0.0, actual_projected_at - expectation["captured_at"])
            if actual_projected_at is not None else None
        ),
    }


class Neo4jSnapshotProjector:
    """复用 Neo4jGraphBuilder，并追加受管投影和事务内精确 validator。"""

    def __init__(self, client):
        self.client = client
        self.builder = Neo4jGraphBuilder(client)

    @staticmethod
    def _params(expectation: dict[str, Any], projected_at: float) -> dict[str, Any]:
        return {
            "data_source_id": expectation["data_source_id"],
            "snapshot_id": expectation["snapshot_id"],
            "capture_generation": expectation["capture_generation"],
            "schema_version": expectation["schema_version"],
            "content_hash": expectation["content_hash"],
            "captured_at": expectation["captured_at"], "projected_at": projected_at,
        }

    @staticmethod
    def _objects(expectation: dict[str, Any], kind: str) -> list[dict[str, Any]]:
        return [
            {"object_key": key, "object_hash": value["object_hash"], "identity": value["identity"]}
            for key, value in expectation["entities"][kind].items()
        ]

    def _queue_stamp(self, expectation: dict[str, Any], kind: str, projected_at: float) -> None:
        objects = self._objects(expectation, kind)
        if not objects:
            return
        common = self._params(expectation, projected_at)
        if kind == "relationships":
            query = """
            UNWIND $objects AS obj
            MATCH (from:Table {name: obj.identity.from_table,
                               database_id: obj.identity.from_database_id})
            MATCH (to:Table {name: obj.identity.to_table,
                             database_id: obj.identity.to_database_id})
            MATCH (from)-[r:CONNECTS {from_column: obj.identity.from_column,
                                      to_column: obj.identity.to_column}]->(to)
            SET r.snapshot_managed=true, r.data_source_id=$data_source_id,
                r.snapshot_id=$snapshot_id, r.capture_generation=$capture_generation,
                r.schema_version=$schema_version,
                r.snapshot_captured_at=$captured_at, r.object_key=obj.object_key,
                r.content_hash=obj.object_hash, r.object_kind='relationships'
            """
        else:
            query = f"""
            UNWIND $objects AS obj
            MATCH (n:{NODE_LABELS[kind]})
            WHERE n.name = obj.identity.name AND n.database_id = obj.identity.database_id
            SET n.snapshot_managed=true, n.data_source_id=$data_source_id,
                n.snapshot_id=$snapshot_id, n.capture_generation=$capture_generation,
                n.schema_version=$schema_version,
                n.snapshot_captured_at=$captured_at, n.object_key=obj.object_key,
                n.content_hash=obj.object_hash, n.object_kind=$object_kind
            """
            if kind == "databases":
                query = query.replace(
                    "WHERE n.name = obj.identity.name AND n.database_id = obj.identity.database_id",
                    "WHERE n.database_id = obj.identity.database_id",
                )
            elif kind == "columns":
                query = query.replace(
                    "WHERE n.name = obj.identity.name AND n.database_id = obj.identity.database_id",
                    "WHERE n.name = obj.identity.name AND n.database_id = obj.identity.database_id "
                    "AND n.table_name = obj.identity.table_name",
                )
            elif kind == "concepts":
                query = query.replace(
                    "WHERE n.name = obj.identity.name AND n.database_id = obj.identity.database_id",
                    "WHERE n.name = obj.identity.name",
                )
            common = {**common, "object_kind": kind}
        self.client._execute_write(query, {**common, "objects": objects})

    def _queue_cleanup(self, expectation: dict[str, Any], projected_at: float) -> None:
        common = self._params(expectation, projected_at)
        expected_keys = {
            kind: sorted(expectation["entities"][kind]) for kind in (*NODE_LABELS, "relationships")
        }
        # CONNECTS、DERIVES_TO、DEPENDS_ON 及其他显式受管关系统一失效。
        self.client._execute_write("""
        MATCH (from)-[r]->(to)
        WHERE r.snapshot_managed=true AND r.data_source_id=$data_source_id
          AND NOT r.object_key IN $expected_relationship_keys
        CREATE (t:GraphTombstone) SET t.tombstone_id=randomUUID(),
            t.data_source_id=$data_source_id, t.source=$data_source_id,
            t.object_kind=coalesce(r.object_kind,type(r)), t.object_key=r.object_key,
            t.old_snapshot_id=r.snapshot_id, t.new_snapshot_id=$snapshot_id,
            t.old_content_hash=r.content_hash, t.new_snapshot_hash=$content_hash,
            t.old_captured_at=r.snapshot_captured_at, t.new_captured_at=$captured_at,
            t.invalidated_at=$projected_at, t.reason='snapshot_relationship_removed',
            t.from_object_key=from.object_key, t.to_object_key=to.object_key
        """, {**common, "expected_relationship_keys": expected_keys["relationships"]})
        self.client._execute_write("""
        MATCH ()-[r]->()
        WHERE r.snapshot_managed=true AND r.data_source_id=$data_source_id
          AND NOT r.object_key IN $expected_relationship_keys
        DELETE r
        """, {**common, "expected_relationship_keys": expected_keys["relationships"]})
        for kind in ("columns", "tables", "concepts", "databases"):
            label = NODE_LABELS[kind]
            params = {**common, "expected_keys": expected_keys[kind],
                      "structural_types": STRUCTURAL_RELATIONSHIPS[kind]}
            self.client._execute_write(f"""
            MATCH (n:{label})
            WHERE n.snapshot_managed=true AND n.data_source_id=$data_source_id
              AND NOT n.object_key IN $expected_keys
            CREATE (t:GraphTombstone) SET t.tombstone_id=randomUUID(),
                t.data_source_id=$data_source_id, t.source=$data_source_id,
                t.object_kind=$object_kind, t.object_key=n.object_key,
                t.old_snapshot_id=n.snapshot_id, t.new_snapshot_id=$snapshot_id,
                t.old_content_hash=n.content_hash, t.new_snapshot_hash=$content_hash,
                t.old_captured_at=n.snapshot_captured_at, t.new_captured_at=$captured_at,
                t.invalidated_at=$projected_at, t.reason='snapshot_object_removed'
            """, {**params, "object_kind": kind})
            self.client._execute_write(f"""
            MATCH (n:{label})
            WHERE n.snapshot_managed=true AND n.data_source_id=$data_source_id
              AND NOT n.object_key IN $expected_keys
            OPTIONAL MATCH ()-[structural]-(n)
            WHERE type(structural) IN $structural_types
            WITH collect(structural) AS relationships
            FOREACH (relationship IN relationships | DELETE relationship)
            """, params)
            # 无 DETACH DELETE：手工或历史关系存在时保留节点，随后精确校验失败并回滚。
            self.client._execute_write(f"""
            MATCH (n:{label})
            WHERE n.snapshot_managed=true AND n.data_source_id=$data_source_id
              AND NOT n.object_key IN $expected_keys AND NOT (n)--()
            DELETE n
            """, params)

    def _queue_marker(self, expectation: dict[str, Any], projected_at: float) -> None:
        self.client._execute_write("""
        MERGE (p:MetadataProjection {data_source_id:$data_source_id})
        ON CREATE SET p.snapshot_id=$snapshot_id, p.content_hash=$content_hash,
            p.capture_generation=$capture_generation,
            p.schema_version=$schema_version, p.captured_at=$captured_at,
            p.projected_at=$projected_at, p.is_complete=true, p.snapshot_managed=true
        ON MATCH SET
            p.snapshot_id=CASE WHEN coalesce(p.capture_generation,-1) < $capture_generation OR
                (p.capture_generation=$capture_generation AND p.snapshot_id=$snapshot_id)
                THEN $snapshot_id ELSE p.snapshot_id END,
            p.content_hash=CASE WHEN coalesce(p.capture_generation,-1) < $capture_generation OR
                (p.capture_generation=$capture_generation AND p.snapshot_id=$snapshot_id)
                THEN $content_hash ELSE p.content_hash END,
            p.capture_generation=CASE WHEN coalesce(p.capture_generation,-1) < $capture_generation OR
                (p.capture_generation=$capture_generation AND p.snapshot_id=$snapshot_id)
                THEN $capture_generation ELSE p.capture_generation END,
            p.schema_version=CASE WHEN coalesce(p.capture_generation,-1) < $capture_generation OR
                (p.capture_generation=$capture_generation AND p.snapshot_id=$snapshot_id)
                THEN $schema_version ELSE p.schema_version END,
            p.projected_at=CASE WHEN coalesce(p.capture_generation,-1) < $capture_generation OR
                (p.capture_generation=$capture_generation AND p.snapshot_id=$snapshot_id)
                THEN $projected_at ELSE p.projected_at END,
            p.captured_at=CASE WHEN coalesce(p.capture_generation,-1) < $capture_generation OR
                (p.capture_generation=$capture_generation AND p.snapshot_id=$snapshot_id)
                THEN $captured_at ELSE p.captured_at END
        """, self._params(expectation, projected_at))

    @staticmethod
    def _records(result) -> list[dict[str, Any]]:
        return [record.data() for record in result]

    def _read(self, source, query: str, params: dict[str, Any], *, transaction: bool) -> list[dict[str, Any]]:
        if transaction:
            return self._records(source.run(query, params))
        return self.client.execute_query(query, params, raise_on_error=True)

    def _read_actual(self, source, expectation: dict[str, Any], *, transaction: bool) -> tuple[
        dict[str, list[dict[str, Any]]], dict[str, Any] | None, list[dict[str, Any]]
    ]:
        params = {"data_source_id": expectation["data_source_id"]}
        actual: dict[str, list[dict[str, Any]]] = {}
        for kind, label in NODE_LABELS.items():
            actual[kind] = self._read(source, f"""
                MATCH (n:{label} {{data_source_id:$data_source_id,snapshot_managed:true}})
                RETURN n.object_key AS object_key, n.content_hash AS content_hash,
                       n.snapshot_id AS snapshot_id, n.capture_generation AS capture_generation,
                       n.schema_version AS schema_version
            """, params, transaction=transaction)
        actual["relationships"] = self._read(source, """
            MATCH ()-[r {data_source_id:$data_source_id,snapshot_managed:true}]->()
            RETURN r.object_key AS object_key, r.content_hash AS content_hash,
                   r.snapshot_id AS snapshot_id, r.capture_generation AS capture_generation,
                   r.schema_version AS schema_version, type(r) AS relationship_type
        """, params, transaction=transaction)
        markers = self._read(source, """
            MATCH (p:MetadataProjection {data_source_id:$data_source_id})
            RETURN p.snapshot_id AS snapshot_id, p.content_hash AS content_hash,
                   p.capture_generation AS capture_generation,
                   p.schema_version AS schema_version, p.captured_at AS captured_at,
                   p.projected_at AS projected_at, p.is_complete AS is_complete
        """, params, transaction=transaction)
        unmanaged = self._read(source, """
            MATCH (from)-[r]->(to)
            WHERE ((from.data_source_id=$data_source_id AND from.snapshot_managed=true)
                OR (to.data_source_id=$data_source_id AND to.snapshot_managed=true))
              AND NOT coalesce(r.snapshot_managed,false)
            RETURN type(r) AS relationship_type, coalesce(r.source,'unknown') AS source,
                   from.object_key AS from_object_key, to.object_key AS to_object_key
            LIMIT 100
        """, params, transaction=transaction)
        return actual, markers[0] if markers else None, unmanaged

    def reconcile(self, snapshot: MetadataSnapshot) -> dict[str, Any]:
        expectation = build_expectation(snapshot)
        actual, marker, unmanaged = self._read_actual(self.client, expectation, transaction=False)
        report = evaluate_reconciliation(expectation, actual, marker, unmanaged_relationships=unmanaged)
        difference = sum(
            len(values) for group in (
                report["missing"], report["extra"], report["content_hash_mismatch"],
                report["snapshot_version_mismatch"], report["duplicates"],
            ) for values in group.values()
        )
        metrics.set_gauge("datatalk_snapshot_version_difference", difference,
                          operation="reconcile", status="success" if report["consistent"] else "error")
        if report["projection_lag_seconds"] is not None:
            metrics.set_gauge("datatalk_graph_projection_lag_seconds", report["projection_lag_seconds"],
                              operation="reconcile")
        metrics.set_gauge("datatalk_metadata_snapshot_freshness_seconds",
                          max(0.0, time.time() - snapshot.captured_at), operation="reconcile")
        return report

    def project(self, snapshot: MetadataSnapshot, *, projected_at: float | None = None) -> dict[str, Any]:
        started = time.perf_counter()
        status = "error"
        try:
            if not snapshot.is_complete:
                raise ValueError("不完整快照禁止投影")
            projected_at = time.time() if projected_at is None else projected_at
            if projected_at < snapshot.snapshot_created_at:
                raise ValueError("projected_at 不能早于 snapshot_created_at")
            expectation = build_expectation(snapshot)

            def validate(tx) -> None:
                actual, marker, unmanaged = self._read_actual(tx, expectation, transaction=True)
                report = evaluate_reconciliation(
                    expectation, actual, marker, unmanaged_relationships=unmanaged,
                    projected_at=projected_at,
                )
                if not report["consistent"]:
                    raise ProjectionValidationError(report)

            with self.client.atomic_writes(chunk_size=2000, validator=validate):
                self.builder.build(snapshot.to_ir())
                for kind in (*NODE_LABELS, "relationships"):
                    self._queue_stamp(expectation, kind, projected_at)
                self._queue_cleanup(expectation, projected_at)
                self._queue_marker(expectation, projected_at)
            report = self.reconcile(snapshot)
            status = "success" if report["consistent"] else "error"
            return report
        finally:
            metrics.inc("datatalk_graph_projections_total", operation="snapshot", status=status)
            metrics.observe("datatalk_graph_projection_duration_seconds",
                            time.perf_counter() - started, operation="snapshot", status=status)


class SnapshotProjectionService:
    """协调 SQLite 状态机与 Neo4j；跨库失败以真实只读对账恢复。"""

    def __init__(self, store: MetadataSnapshotStore, projector: Neo4jSnapshotProjector):
        self.store = store
        self.projector = projector

    def project(
        self, snapshot: MetadataSnapshot, *, projected_at: float | None = None, rebuild: bool = False,
    ) -> dict[str, Any]:
        imported = self.store.import_snapshot(snapshot)
        snapshot = imported.snapshot
        if not self.store.begin_projection(
            snapshot.data_source_id, snapshot.snapshot_id, rebuild=rebuild,
        ):
            return {"snapshot_id": snapshot.snapshot_id, "status": "duplicate_active",
                    "recovered": False, "report": self.projector.reconcile(snapshot)}
        try:
            report = self.projector.project(snapshot, projected_at=projected_at)
            if not report["consistent"]:
                raise ProjectionValidationError(report)
            self.store.complete_projection(
                snapshot.data_source_id, snapshot.snapshot_id,
                projected_at=report["projected_at"],
                validation={"consistent": True, "actual_counts": report["actual_counts"]},
            )
            return {"snapshot_id": snapshot.snapshot_id, "status": "projected",
                    "recovered": False, "report": report}
        except Exception as original_error:
            # 无论异常来自图提交还是 SQLite 回执，都以真实图状态决定恢复或失败。
            try:
                report = self.projector.reconcile(snapshot)
            except Exception as reconcile_error:
                original_error.add_note(f"故障后的只读对账也不可用：{type(reconcile_error).__name__}")
                record = self.store.get(snapshot.data_source_id, snapshot.snapshot_id)
                if record and record.status == "projecting":
                    self.store.fail_projection(
                        snapshot.data_source_id, snapshot.snapshot_id,
                        reason="投影异常且只读对账不可用；旧 active 保持不变",
                    )
                raise original_error
            if report["consistent"]:
                self.store.complete_projection(
                    snapshot.data_source_id, snapshot.snapshot_id,
                    projected_at=report["projected_at"], recovery=True,
                    validation={"consistent": True, "actual_counts": report["actual_counts"],
                                "read_after_failure": True},
                )
                metrics.inc("datatalk_task_recoveries_total", operation="snapshot_receipt", status="recovered")
                return {"snapshot_id": snapshot.snapshot_id, "status": "projected",
                        "recovered": True, "report": report}
            record = self.store.get(snapshot.data_source_id, snapshot.snapshot_id)
            if record and record.status == "projecting":
                self.store.fail_projection(
                    snapshot.data_source_id, snapshot.snapshot_id,
                    reason="Neo4j 投影或精确校验失败；旧 active 保持不变",
                )
            raise

    def recover_receipt(self, data_source_id: str, snapshot_id: str) -> dict[str, Any]:
        record = self.store.get(data_source_id, snapshot_id)
        if not record:
            raise ValueError("快照不存在")
        report = self.projector.reconcile(record.snapshot)
        if not report["consistent"]:
            raise ProjectionValidationError(report)
        recovered = self.store.complete_projection(
            data_source_id, snapshot_id, projected_at=report["projected_at"], recovery=True,
            validation={"consistent": True, "actual_counts": report["actual_counts"],
                        "read_after_failure": True},
        )
        metrics.inc("datatalk_task_recoveries_total", operation="snapshot_receipt", status="recovered")
        return {"snapshot_id": snapshot_id, "status": recovered.status,
                "recovered": True, "report": report}

    def rebuild_active(self, data_source_id: str, *, projected_at: float | None = None) -> dict[str, Any]:
        active = self.store.get_active(data_source_id)
        if not active:
            raise ValueError("没有可重建的 active 权威快照")
        # 去掉旧 projected_at，重建会生成新的投影时间和审计。
        snapshot = MetadataSnapshot.from_dict({**active.snapshot.to_dict(), "projected_at": None})
        return self.project(snapshot, projected_at=projected_at, rebuild=True)
