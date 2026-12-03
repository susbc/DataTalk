"""E1 FW-01～FW-05：真实 PostgreSQL、Checkpoint、HTTP 副作用与 SIGKILL 恢复验证。"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.workflow.operation_graph import ReliableOperationRunner, build_operation_state
from core.workflow.postgres import AuthorizedPostgresSaver, WorkflowThreadStore, make_runtime_pool
from core.workflow.reliability import BusinessStateStore, sha256_json
from scripts.e1.external_operation_service import prepare_external_schema

MIGRATION_ROLE = "datatalk_e1_migration"
APP_ROLE = "datatalk_e1_app"
CHECKPOINT_ROLE = "datatalk_e1_checkpoint"
BUSINESS_TABLES = [
    "conversation", "conversation_context", "conversation_message", "workflow_thread",
    "business_task", "task_run", "task_approval", "idempotency_record", "artifact_ref",
    "audit_event_index", "remote_agent_registry",
]
CHECKPOINT_TABLES = ["checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"]
SCENARIOS = {
    "FW-01": {"crash": "AFTER_EXTERNAL_BEFORE_BUSINESS", "behavior": "normal"},
    "FW-02": {"crash": "AFTER_BUSINESS_BEFORE_CHECKPOINT", "behavior": "normal"},
    "FW-03": {"crash": "AFTER_UNKNOWN_BEFORE_CHECKPOINT", "behavior": "disconnect"},
    "FW-04": {"crash": "AFTER_APPROVAL_BEFORE_RESUME", "behavior": "normal"},
    "FW-05": {"crash": "AFTER_EXTERNAL_BEFORE_BUSINESS", "behavior": "normal"},
}


def role_dsn(dsn: str, role: str) -> str:
    parts = urlsplit(dsn)
    host = parts.hostname or "127.0.0.1"
    port = f":{parts.port}" if parts.port else ""
    return urlunsplit((parts.scheme, f"{role}@{host}{port}", parts.path, parts.query, parts.fragment))


def json_safe(value):
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def wait_for_health(process: subprocess.Popen, base_url: str, log_path: Path) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"外部服务提前退出：{process.returncode}；{log_path.read_text(encoding='utf-8')}")
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=0.5) as response:
                if json.loads(response.read())["status"] == "ok":
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("外部服务健康检查超时")


def prepare_schema(dsn: str, schema: str) -> None:
    from langgraph.checkpoint.postgres import PostgresSaver

    admin = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        for role in (MIGRATION_ROLE, APP_ROLE, CHECKPOINT_ROLE):
            if not admin.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
                admin.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
            admin.execute(sql.SQL(
                "ALTER ROLE {} NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT"
            ).format(sql.Identifier(role)))
        admin.execute(sql.SQL("GRANT CREATE ON DATABASE datatalk_e1 TO {}").format(sql.Identifier(MIGRATION_ROLE)))
    finally:
        admin.close()
    migration = psycopg.connect(role_dsn(dsn, MIGRATION_ROLE), autocommit=True, row_factory=dict_row)
    try:
        migration.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        migration.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
        migration.execute((ROOT / "docs/e0/postgresql-core-ddl.sql").read_text(encoding="utf-8"))
        migration.execute((ROOT / "core/workflow/e1_migration.sql").read_text(encoding="utf-8"))
        PostgresSaver(migration).setup()
        migration.execute(sql.SQL("REVOKE CREATE ON SCHEMA {} FROM PUBLIC").format(sql.Identifier(schema)))
        migration.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}, {}").format(
            sql.Identifier(schema), sql.Identifier(APP_ROLE), sql.Identifier(CHECKPOINT_ROLE)
        ))
        for table in BUSINESS_TABLES:
            migration.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {}.{} TO {}").format(
                sql.Identifier(schema), sql.Identifier(table), sql.Identifier(APP_ROLE)
            ))
        for table in CHECKPOINT_TABLES:
            migration.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {}.{} TO {}").format(
                sql.Identifier(schema), sql.Identifier(table), sql.Identifier(CHECKPOINT_ROLE)
            ))
        migration.execute(sql.SQL("GRANT SELECT ON TABLE {}.workflow_thread TO {}").format(
            sql.Identifier(schema), sql.Identifier(CHECKPOINT_ROLE)
        ))
    finally:
        migration.close()


class FaultRun:
    def __init__(self, *, dsn: str, schema: str, external_schema: str, base_url: str,
                 app_pool, saver, log_root: Path):
        self.dsn = dsn
        self.schema = schema
        self.external_schema = external_schema
        self.base_url = base_url
        self.app_pool = app_pool
        self.saver = saver
        self.business = BusinessStateStore(app_pool)
        self.log_root = log_root

    def worker(self, window: str, label: str, state_path: Path, action: str,
               crash_point: str | None = None) -> tuple[subprocess.CompletedProcess, dict | None, Path]:
        log_path = self.log_root / window / f"{label}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        marker = self.log_root / window / f"{label}-crash.json"
        env = os.environ.copy()
        env["DATATALK_E1_TEST_MODE"] = "1"
        env.pop("E1_CRASH_POINT", None)
        env.pop("E1_CRASH_MARKER", None)
        if crash_point:
            env["E1_CRASH_POINT"] = crash_point
            env["E1_CRASH_MARKER"] = str(marker)
        command = [
            sys.executable, str(ROOT / "scripts/e1/fault_worker.py"),
            "--dsn", self.dsn, "--schema", self.schema,
            "--external-base-url", self.base_url, "--state-file", str(state_path),
            "--action", action,
        ]
        completed = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        log_path.write_text(json.dumps({
            "pid": None, "action": action, "crash_point": crash_point,
            "returncode": completed.returncode, "stdout": completed.stdout,
            "stderr": completed.stderr,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        payload = None
        observed_pid = None
        if completed.returncode == 0:
            payload = json.loads(completed.stdout.strip().splitlines()[-1])
            observed_pid = payload["worker_pid"]
            content = json.loads(log_path.read_text(encoding="utf-8"))
            content["pid"] = observed_pid
            log_path.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if crash_point:
            assert completed.returncode == -signal.SIGKILL, (window, completed.returncode, completed.stderr)
            assert marker.exists(), f"{window} 未到达确定的强杀点"
            crash = json.loads(marker.read_text(encoding="utf-8"))
            assert crash["point"] == crash_point and crash["pid"] > 0
            observed_pid = crash["pid"]
            content = json.loads(log_path.read_text(encoding="utf-8"))
            content["pid"] = observed_pid
            content["crash_marker"] = crash
            log_path.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            assert completed.returncode == 0, (window, completed.stdout, completed.stderr)
        # subprocess.run 默认不暴露子进程 PID；保留实际 worker／强杀标记中的 PID 供报告核对。
        completed.pid = observed_pid
        return completed, payload, log_path

    def external_snapshot(self, state) -> dict:
        conn = psycopg.connect(self.dsn, row_factory=dict_row)
        try:
            conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(self.external_schema)))
            operations = conn.execute(
                "SELECT * FROM external_operation WHERE operation=%s AND idempotency_key=%s",
                (state["operation"], state["idempotency_key"]),
            ).fetchall()
            attempts = conn.execute(
                "SELECT outcome, COUNT(*) AS n FROM external_attempt WHERE operation=%s AND idempotency_key=%s GROUP BY outcome",
                (state["operation"], state["idempotency_key"]),
            ).fetchall()
            return {"operations": json_safe([dict(row) for row in operations]),
                    "attempts": json_safe([dict(row) for row in attempts])}
        finally:
            conn.close()

    def snapshot(self, state) -> dict:
        task = self.business.get_task(tenant_id=state["tenant_id"], task_id=state["task_id"])
        record = self.business.get_operation(
            tenant_id=state["tenant_id"], operation=state["operation"],
            idempotency_key=state["idempotency_key"],
        )
        run = self.business.get_run(tenant_id=state["tenant_id"], run_id=state["run_id"])
        approval = self.business.get_approval(
            tenant_id=state["tenant_id"], approval_id=state["approval_id"]
        )
        artifact = self.business.get_artifact(
            tenant_id=state["tenant_id"], artifact_id=record["response_artifact_id"]
        ) if record and record["response_artifact_id"] else None
        with self.app_pool.connection() as conn:
            with conn.transaction():
                conn.execute("SELECT set_config('datatalk.tenant_id', %s, true)", (state["tenant_id"],))
                artifact_count = conn.execute(
                    "SELECT COUNT(*) FROM artifact_ref WHERE task_id=%s", (state["task_id"],)
                ).fetchone()["count"]
        config = ReliableOperationRunner.config(state)
        checkpoint = self.saver.get_tuple(config)
        return json_safe({
            "task": task, "run": run, "idempotency": record, "approval": approval,
            "artifact": artifact, "artifact_count": artifact_count,
            "checkpoint_id": checkpoint.config["configurable"]["checkpoint_id"] if checkpoint else None,
            "external": self.external_snapshot(state),
        })


def verify_scenario(run: FaultRun, window: str, spec: dict) -> dict:
    scenario_dir = run.log_root / window
    scenario_dir.mkdir(parents=True, exist_ok=True)
    state_path = scenario_dir / "state.json"
    run_id = f"run-{window.lower()}-{uuid.uuid4().hex}"
    payload = {"business_key": f"business-{uuid.uuid4().hex}"}
    if spec["behavior"] != "normal":
        payload["test_behavior"] = spec["behavior"]
    state = build_operation_state(
        tenant_id=f"tenant-{window.lower()}", conversation_id=f"conv-{window.lower()}-{uuid.uuid4().hex}",
        thread_id=f"thread-{window.lower()}-{uuid.uuid4().hex}", run_id=run_id,
        operation="generic_external_side_effect", request_payload=payload,
        requested_by="e1-fault-test", approval_required=window == "FW-04",
    )
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    worker_logs = []

    if window == "FW-04":
        _, started, log = run.worker(window, "01-start", state_path, "start")
        worker_logs.append(str(log.relative_to(ROOT)))
        assert started["status"] == "waiting_for_approval"
        run.business.decide_approval(
            tenant_id=state["tenant_id"], approval_id=state["approval_id"], approved=True,
            decided_by="real-approver", expected_request_sha256=state["request_payload_sha256"],
        )
        crashed, _, log = run.worker(window, "02-crash-before-resume", state_path, "resume", spec["crash"])
        worker_logs.append(str(log.relative_to(ROOT)))
    else:
        crashed, _, log = run.worker(window, "01-crash", state_path, "start", spec["crash"])
        worker_logs.append(str(log.relative_to(ROOT)))
    before = run.snapshot(state)
    assert before["checkpoint_id"], f"{window} 强杀前没有真实 Checkpoint"

    if window == "FW-01" or window == "FW-05":
        assert before["task"]["status"] == "running"
        assert before["idempotency"]["state"] == "reserved"
        assert before["artifact_count"] == 0
        assert len(before["external"]["operations"]) == 1
    elif window == "FW-02":
        assert before["task"]["status"] == "completed"
        assert before["idempotency"]["state"] == "succeeded"
        assert before["artifact_count"] == 1
        assert len(before["external"]["operations"]) == 1
    elif window == "FW-03":
        assert before["task"]["status"] == "unknown"
        assert before["idempotency"]["state"] == "unknown"
        assert before["artifact_count"] == 0
        assert len(before["external"]["operations"]) == 1
    else:
        assert before["approval"]["status"] == "approved"
        assert before["approval"]["consumed_at"] is None
        assert before["external"]["operations"] == []

    recovery_action = "resume" if window == "FW-04" else "recover"
    _, recovered, log = run.worker(window, "03-recover-new-process", state_path, recovery_action)
    worker_logs.append(str(log.relative_to(ROOT)))
    assert recovered["status"] == "completed", recovered
    assert recovered["worker_pid"] != crashed.pid
    after = run.snapshot(state)

    second_recovery = None
    if window == "FW-05":
        _, second_recovery, log = run.worker(window, "04-repeat-recover-new-process", state_path, "recover")
        worker_logs.append(str(log.relative_to(ROOT)))
        assert second_recovery["status"] == "completed"
        repeated = run.snapshot(state)
        assert repeated["external"] == after["external"]
        assert repeated["artifact"]["artifact_id"] == after["artifact"]["artifact_id"]
        assert repeated["artifact"]["sha256"] == after["artifact"]["sha256"]
        assert repeated["checkpoint_id"] == after["checkpoint_id"]
        after = repeated

    record = after["idempotency"]
    artifact = after["artifact"]
    assert after["task"]["status"] == "completed"
    assert after["run"]["status"] == "completed"
    assert after["run"]["latest_checkpoint_id"] == after["checkpoint_id"]
    assert after["checkpoint_id"] != before["checkpoint_id"]
    assert record["state"] == "succeeded"
    assert len(after["external"]["operations"]) == 1
    assert after["external"]["operations"][0]["external_operation_id"] == record["external_operation_id"]
    assert sum(row["n"] for row in after["external"]["attempts"] if row["outcome"] == "attempt") == 1
    assert after["artifact_count"] == 1
    assert artifact["artifact_id"] == f"artifact-{state['task_id']}"
    assert artifact["sha256"] == record["result_sha256"]
    assert artifact["sha256"] == sha256_json(recovered["state"]["response"]["receipt"]["result"])
    if before["external"]["operations"]:
        assert before["external"]["operations"][0]["external_operation_id"] == record["external_operation_id"]
    if window == "FW-04":
        assert after["approval"]["consumed_at"] is not None
        assert after["approval"]["consumed_run_id"] == state["run_id"]

    return json_safe({
        "window": window, "passed": True, "crash_point": spec["crash"],
        "kill_mechanism": "SIGKILL", "observed_returncode": crashed.returncode,
        "crashed_pid": crashed.pid, "recovery_pid": recovered["worker_pid"],
        "repeat_recovery_pid": second_recovery["worker_pid"] if second_recovery else None,
        "thread_id": state["thread_id"], "run_id": state["run_id"], "task_id": state["task_id"],
        "idempotency_key": state["idempotency_key"], "before": before, "after": after,
        "recovery_action": recovery_action, "worker_logs": worker_logs,
        "scope_note": "通用 HTTP 外部副作用恢复验证，不是 A2A 验收" if window == "FW-03" else None,
    })


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dsn", default=os.environ.get("E1_POSTGRESQL_DSN", ""))
    parser.add_argument("--output", default=str(ROOT / "docs/e1/failure-window-real-results.json"))
    args = parser.parse_args()
    if not args.dsn:
        raise SystemExit("需要 --dsn 或 E1_POSTGRESQL_DSN")
    suffix = uuid.uuid4().hex[:10]
    schema = f"e1_fault_{suffix}"
    external_schema = f"e1_fault_external_{suffix}"
    log_root = ROOT / "logs" / "e1" / f"fault-{suffix}"
    log_root.mkdir(parents=True, exist_ok=True)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    service_log_path = log_root / "external-service.log"
    service_log = service_log_path.open("w", encoding="utf-8")
    process = app_pool = saver = None
    admin = psycopg.connect(args.dsn, autocommit=True)
    try:
        prepare_schema(args.dsn, schema)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts/e1/external_operation_service.py"),
             "--dsn", args.dsn, "--schema", external_schema, "--port", str(port)],
            cwd=ROOT, stdout=service_log, stderr=subprocess.STDOUT, text=True,
        )
        base_url = f"http://127.0.0.1:{port}"
        wait_for_health(process, base_url, service_log_path)
        app_pool = make_runtime_pool(role_dsn(args.dsn, APP_ROLE), schema=schema)
        saver = AuthorizedPostgresSaver.from_dsn(role_dsn(args.dsn, CHECKPOINT_ROLE), schema=schema)
        run = FaultRun(dsn=args.dsn, schema=schema, external_schema=external_schema,
                       base_url=base_url, app_pool=app_pool, saver=saver, log_root=log_root)
        results = [verify_scenario(run, window, spec) for window, spec in SCENARIOS.items()]
        report = {
            "suite": "DataTalk E1 真实进程故障窗口验证",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "database": "真实 PostgreSQL；应用与 Checkpoint 使用独立非超级用户、NOBYPASSRLS 运行角色",
            "checkpoint": "真实 langgraph-checkpoint-postgres；恢复均发生在全新 Python 进程",
            "kill_verification": "所有故障子进程由 SIGKILL 终止，观察退出码 -9，并核对强杀点标记",
            "fw03_boundary": "FW-03 仅验证通用 HTTP 外部副作用的提交后断连与结果核对；真实 A2A 故障注入属于 E3，不在本报告验收范围",
            "schema": schema, "external_schema": external_schema,
            "log_root": str(log_root.relative_to(ROOT)), "passed": len(results) == 5,
            "results": results,
        }
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"passed": True, "windows": [r["window"] for r in results], "output": str(output)}, ensure_ascii=False))
        return 0
    finally:
        if saver is not None:
            saver.close()
        if app_pool is not None:
            app_pool.close()
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        service_log.close()
        for name in (schema, external_schema):
            admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name)))
        admin.close()


if __name__ == "__main__":
    raise SystemExit(main())
