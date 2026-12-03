"""SQLite 权威快照仓、投影回执和可审计状态机。

Neo4j 与 SQLite 不是同一个分布式事务：只有调用方在 Neo4j 事务内完成精确
验证后，才能调用 complete_projection。跨库提交失败可通过显式 recovery 回执
恢复，不能据此宣称全局 exactly-once。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .schema_diff import SchemaDiff, diff_snapshots
from .snapshot import MetadataSnapshot, canonical_json

SNAPSHOT_STATUSES = frozenset({"captured", "projecting", "projected", "failed", "late_superseded"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata_capture_generations (
    data_source_id TEXT PRIMARY KEY,
    last_allocated_generation INTEGER NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS metadata_capture_allocations (
    data_source_id TEXT NOT NULL,
    capture_generation INTEGER NOT NULL,
    started_at REAL NOT NULL,
    completed_snapshot_id TEXT,
    PRIMARY KEY (data_source_id, capture_generation)
);
CREATE TABLE IF NOT EXISTS metadata_snapshots (
    data_source_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    capture_generation INTEGER NOT NULL,
    schema_version TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    captured_at REAL NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('captured','projecting','projected','failed','late_superseded')),
    failure_reason TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (data_source_id, snapshot_id),
    UNIQUE (data_source_id, capture_generation)
);
CREATE INDEX IF NOT EXISTS metadata_snapshots_source_generation
    ON metadata_snapshots(data_source_id, capture_generation DESC);
CREATE TABLE IF NOT EXISTS metadata_active_snapshots (
    data_source_id TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    capture_generation INTEGER NOT NULL,
    activated_at REAL NOT NULL,
    FOREIGN KEY (data_source_id, snapshot_id)
        REFERENCES metadata_snapshots(data_source_id, snapshot_id)
);
CREATE TABLE IF NOT EXISTS metadata_snapshot_audit (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    data_source_id TEXT NOT NULL,
    snapshot_id TEXT,
    event_type TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT,
    event_at REAL NOT NULL,
    details_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS metadata_snapshot_audit_source
    ON metadata_snapshot_audit(data_source_id, event_id);
"""


class SnapshotStoreError(RuntimeError):
    pass


class SnapshotConflictError(SnapshotStoreError):
    pass


class SnapshotStateError(SnapshotStoreError):
    pass


@dataclass(frozen=True)
class SnapshotRecord:
    snapshot: MetadataSnapshot
    status: str
    failure_reason: str | None
    updated_at: float


@dataclass(frozen=True)
class SnapshotImportResult:
    snapshot: MetadataSnapshot
    status: str
    duplicate: bool
    active_snapshot_id: str | None


class MetadataSnapshotStore:
    """单实例／受控环境的 SQLite active 仓；不代表共享多实例存储。"""

    def __init__(self, path: str | os.PathLike[str] = "data/metadata_snapshots.db"):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=10000")
        return connection

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(_SCHEMA)

    @staticmethod
    def _audit(
        connection: sqlite3.Connection, data_source_id: str, snapshot_id: str | None,
        event_type: str, from_status: str | None, to_status: str | None,
        event_at: float, details: dict[str, Any] | None = None,
    ) -> None:
        connection.execute(
            """INSERT INTO metadata_snapshot_audit
               (data_source_id,snapshot_id,event_type,from_status,to_status,event_at,details_json)
               VALUES (?,?,?,?,?,?,?)""",
            (data_source_id, snapshot_id, event_type, from_status, to_status, event_at,
             canonical_json(details or {})),
        )

    @staticmethod
    def _active_id(connection: sqlite3.Connection, data_source_id: str) -> str | None:
        row = connection.execute(
            "SELECT snapshot_id FROM metadata_active_snapshots WHERE data_source_id=?",
            (data_source_id,),
        ).fetchone()
        return row["snapshot_id"] if row else None

    @staticmethod
    def _row(connection: sqlite3.Connection, data_source_id: str, snapshot_id: str) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM metadata_snapshots WHERE data_source_id=? AND snapshot_id=?",
            (data_source_id, snapshot_id),
        ).fetchone()

    def begin_capture(self, data_source_id: str, *, started_at: float | None = None) -> int:
        """在源端采集开始前原子发号；SQLite 仅承诺单实例／受控环境。"""
        now = time.time() if started_at is None else started_at
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """INSERT INTO metadata_capture_generations
                       (data_source_id,last_allocated_generation,updated_at) VALUES (?,?,?)
                       ON CONFLICT(data_source_id) DO UPDATE SET
                       last_allocated_generation=last_allocated_generation+1,updated_at=excluded.updated_at""",
                    (data_source_id, 1, now),
                )
                generation = connection.execute(
                    "SELECT last_allocated_generation FROM metadata_capture_generations WHERE data_source_id=?",
                    (data_source_id,),
                ).fetchone()[0]
                connection.execute(
                    """INSERT INTO metadata_capture_allocations
                       (data_source_id,capture_generation,started_at) VALUES (?,?,?)""",
                    (data_source_id, generation, now),
                )
                self._audit(connection, data_source_id, None, "capture_started", None, None, now,
                            {"capture_generation": generation, "started_at": now})
                connection.execute("COMMIT")
                return generation
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def import_snapshot(self, snapshot: MetadataSnapshot, *, imported_at: float | None = None) -> SnapshotImportResult:
        now = time.time() if imported_at is None else imported_at
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = self._row(connection, snapshot.data_source_id, snapshot.snapshot_id)
                active_id = self._active_id(connection, snapshot.data_source_id)
                if existing:
                    if (existing["content_hash"] != snapshot.content_hash
                            or existing["capture_generation"] != snapshot.capture_generation):
                        raise SnapshotConflictError("同一 snapshot_id 不允许对应不同内容或 generation")
                    stored = MetadataSnapshot.from_json(existing["payload_json"])
                    self._audit(connection, snapshot.data_source_id, snapshot.snapshot_id,
                                "duplicate_import", existing["status"], existing["status"], now,
                                {"content_hash": snapshot.content_hash,
                                 "capture_generation": snapshot.capture_generation})
                    connection.execute("COMMIT")
                    return SnapshotImportResult(stored, existing["status"], True, active_id)
                allocation = connection.execute(
                    """SELECT completed_snapshot_id FROM metadata_capture_allocations
                       WHERE data_source_id=? AND capture_generation=?""",
                    (snapshot.data_source_id, snapshot.capture_generation),
                ).fetchone()
                if allocation is None:
                    raise SnapshotStateError("capture_generation 必须由 begin_capture 在开始采集前分配")
                if allocation["completed_snapshot_id"] is not None:
                    raise SnapshotConflictError("同一 capture_generation 不允许完成多个快照")
                status = "captured"
                import_status = "captured" if snapshot.is_complete else "incomplete"
                if active_id:
                    active = self._row(connection, snapshot.data_source_id, active_id)
                    active_snapshot = MetadataSnapshot.from_json(active["payload_json"])
                    if snapshot.capture_generation < active_snapshot.capture_generation:
                        status = "late_superseded"
                        import_status = status
                connection.execute(
                    """INSERT INTO metadata_snapshots
                       (data_source_id,snapshot_id,capture_generation,schema_version,content_hash,captured_at,
                        payload_json,status,failure_reason,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (snapshot.data_source_id, snapshot.snapshot_id, snapshot.capture_generation,
                     snapshot.schema_version, snapshot.content_hash, snapshot.captured_at,
                     snapshot.to_json(), status,
                     None if snapshot.is_complete else "快照标记为不完整，禁止激活", now, now),
                )
                connection.execute(
                    """UPDATE metadata_capture_allocations SET completed_snapshot_id=?
                       WHERE data_source_id=? AND capture_generation=?""",
                    (snapshot.snapshot_id, snapshot.data_source_id, snapshot.capture_generation),
                )
                self._audit(connection, snapshot.data_source_id, snapshot.snapshot_id,
                            "import", None, status, now,
                            {"content_hash": snapshot.content_hash, "captured_at": snapshot.captured_at,
                             "capture_generation": snapshot.capture_generation,
                             "is_complete": snapshot.is_complete, "import_status": import_status})
                connection.execute("COMMIT")
                return SnapshotImportResult(snapshot, import_status, False, active_id)
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def get(self, data_source_id: str, snapshot_id: str) -> SnapshotRecord | None:
        with self._connect() as connection:
            row = self._row(connection, data_source_id, snapshot_id)
        return self._record(row) if row else None

    @staticmethod
    def _record(row: sqlite3.Row) -> SnapshotRecord:
        return SnapshotRecord(
            MetadataSnapshot.from_json(row["payload_json"]), row["status"],
            row["failure_reason"], row["updated_at"],
        )

    def get_active(self, data_source_id: str) -> SnapshotRecord | None:
        with self._connect() as connection:
            active_id = self._active_id(connection, data_source_id)
            row = self._row(connection, data_source_id, active_id) if active_id else None
        return self._record(row) if row else None

    def list(self, data_source_id: str) -> list[SnapshotRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM metadata_snapshots WHERE data_source_id=?
                   ORDER BY capture_generation DESC""", (data_source_id,),
            ).fetchall()
        return [self._record(row) for row in rows]

    def diff_from_active(self, snapshot: MetadataSnapshot) -> SchemaDiff:
        active = self.get_active(snapshot.data_source_id)
        return diff_snapshots(active.snapshot if active else None, snapshot)

    def begin_projection(
        self, data_source_id: str, snapshot_id: str, *, started_at: float | None = None,
        rebuild: bool = False,
    ) -> bool:
        """返回 False 表示无需重复投影；rebuild=True 显式重建当前 active。"""
        now = time.time() if started_at is None else started_at
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = self._row(connection, data_source_id, snapshot_id)
                if not row:
                    raise SnapshotStateError("快照不存在")
                snapshot = MetadataSnapshot.from_json(row["payload_json"])
                active_id = self._active_id(connection, data_source_id)
                is_rebuild = bool(rebuild and active_id == snapshot_id and row["status"] == "projected")
                if active_id == snapshot_id and row["status"] == "projected" and not rebuild:
                    connection.execute("COMMIT")
                    return False
                self._assert_projectable(connection, row, snapshot)
                connection.execute(
                    "UPDATE metadata_snapshots SET status='projecting',failure_reason=NULL,updated_at=? "
                    "WHERE data_source_id=? AND snapshot_id=?",
                    (now, data_source_id, snapshot_id),
                )
                self._audit(connection, data_source_id, snapshot_id,
                            "rebuild_begin" if is_rebuild else "projection_begin",
                            row["status"], "projecting", now,
                            {"content_hash": snapshot.content_hash, "captured_at": snapshot.captured_at,
                             "capture_generation": snapshot.capture_generation, "rebuild": is_rebuild})
                connection.execute("COMMIT")
                return True
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    @staticmethod
    def _assert_projectable(connection, row, snapshot: MetadataSnapshot) -> None:
        if not snapshot.is_complete:
            raise SnapshotStateError("不完整快照禁止投影或激活")
        if row["status"] == "late_superseded":
            raise SnapshotStateError("晚到的旧 generation 禁止覆盖当前投影")
        active_id = MetadataSnapshotStore._active_id(connection, snapshot.data_source_id)
        if active_id and active_id != snapshot.snapshot_id:
            active = MetadataSnapshot.from_json(
                MetadataSnapshotStore._row(connection, snapshot.data_source_id, active_id)["payload_json"]
            )
            if snapshot.capture_generation <= active.capture_generation:
                raise SnapshotStateError("快照 capture_generation 不新于 active，禁止投影")

    def complete_projection(
        self, data_source_id: str, snapshot_id: str, *, projected_at: float,
        recovery: bool = False, validation: dict[str, Any] | None = None,
    ) -> SnapshotRecord:
        """以 generation 单调 CAS 推进 active；recovery 必须有真实图对账证据。"""
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = self._row(connection, data_source_id, snapshot_id)
                if not row:
                    raise SnapshotStateError("快照不存在")
                snapshot = MetadataSnapshot.from_json(row["payload_json"])
                self._assert_projectable(connection, row, snapshot)
                if row["status"] != "projecting" and not (recovery and row["status"] in {"captured", "failed"}):
                    raise SnapshotStateError(f"状态 {row['status']} 不能记录投影完成回执")
                projected = MetadataSnapshot.from_dict({**snapshot.to_dict(), "projected_at": projected_at})
                connection.execute(
                    """UPDATE metadata_snapshots SET payload_json=?,status='projected',
                       failure_reason=NULL,updated_at=? WHERE data_source_id=? AND snapshot_id=?""",
                    (projected.to_json(), projected_at, data_source_id, snapshot_id),
                )
                cursor = connection.execute(
                    """INSERT INTO metadata_active_snapshots
                       (data_source_id,snapshot_id,capture_generation,activated_at)
                       VALUES (?,?,?,?) ON CONFLICT(data_source_id) DO UPDATE SET
                       snapshot_id=excluded.snapshot_id,
                       capture_generation=excluded.capture_generation,
                       activated_at=excluded.activated_at
                       WHERE metadata_active_snapshots.capture_generation <= excluded.capture_generation""",
                    (data_source_id, snapshot_id, snapshot.capture_generation, projected_at),
                )
                if cursor.rowcount != 1:
                    raise SnapshotStateError("active generation CAS 失败，拒绝旧 generation 覆盖")
                self._audit(connection, data_source_id, snapshot_id,
                            "projection_recovered" if recovery else "projection_complete",
                            row["status"], "projected", projected_at,
                            {"content_hash": snapshot.content_hash, "captured_at": snapshot.captured_at,
                             "capture_generation": snapshot.capture_generation,
                             "validation": validation or {}, "external_validation_required": recovery})
                connection.execute("COMMIT")
                return SnapshotRecord(projected, "projected", None, projected_at)
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def fail_projection(
        self, data_source_id: str, snapshot_id: str, *, failed_at: float | None = None, reason: str,
    ) -> None:
        now = time.time() if failed_at is None else failed_at
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = self._row(connection, data_source_id, snapshot_id)
                if not row or row["status"] != "projecting":
                    raise SnapshotStateError("仅 projecting 快照可记录投影失败")
                connection.execute(
                    "UPDATE metadata_snapshots SET status='failed',failure_reason=?,updated_at=? "
                    "WHERE data_source_id=? AND snapshot_id=?",
                    (reason[:1000], now, data_source_id, snapshot_id),
                )
                self._audit(connection, data_source_id, snapshot_id, "projection_failed",
                            "projecting", "failed", now, {"reason": reason[:1000]})
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def audit(self, data_source_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM metadata_snapshot_audit WHERE data_source_id=? ORDER BY event_id",
                (data_source_id,),
            ).fetchall()
        return [{
            "event_id": row["event_id"], "data_source_id": row["data_source_id"],
            "snapshot_id": row["snapshot_id"], "event_type": row["event_type"],
            "from_status": row["from_status"], "to_status": row["to_status"],
            "event_at": row["event_at"], "details": json.loads(row["details_json"]),
        } for row in rows]
