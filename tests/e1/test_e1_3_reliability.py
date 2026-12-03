"""E1.3 审批、取消、有限重试、幂等和 Artifact 的正常路径验证。"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from core.workflow.operation_graph import ReliableOperationRunner, build_operation_state
from core.workflow.postgres import (
    AuthorizedPostgresSaver, WorkflowThreadStore, make_runtime_pool,
)
from core.workflow.reliability import BusinessStateStore, HttpExternalOperationGateway, sha256_json

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_ROLE = "datatalk_e1_migration"
APP_ROLE = "datatalk_e1_app"
CHECKPOINT_ROLE = "datatalk_e1_checkpoint"
BUSINESS_TABLES = [
    "conversation", "conversation_context", "conversation_message", "workflow_thread",
    "business_task", "task_run", "task_approval", "idempotency_record", "artifact_ref",
    "audit_event_index", "remote_agent_registry",
]
CHECKPOINT_TABLES = ["checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"]


def role_dsn(role: str) -> str:
    parts = urlsplit(os.environ["E1_POSTGRESQL_DSN"])
    host = parts.hostname or "127.0.0.1"
    port = f":{parts.port}" if parts.port else ""
    return urlunsplit((parts.scheme, f"{role}@{host}{port}", parts.path, parts.query, parts.fragment))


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
    raise RuntimeError(f"外部服务健康检查超时；{log_path.read_text(encoding='utf-8')}")


@pytest.fixture(scope="module")
def reliability_runtime():
    if not os.environ.get("E1_POSTGRESQL_DSN"):
        pytest.skip("需要真实 E1 PostgreSQL DSN")
    from langgraph.checkpoint.postgres import PostgresSaver

    admin_dsn = os.environ["E1_POSTGRESQL_DSN"]
    suffix = uuid.uuid4().hex[:10]
    schema = f"e1_reliable_{suffix}"
    external_schema = f"e1_external_{suffix}"
    admin = psycopg.connect(admin_dsn, autocommit=True, row_factory=dict_row)
    app_pool = saver = process = None
    log_path = ROOT / "logs" / "e1" / "external-service-reliability.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_handle = log_path.open("w", encoding="utf-8")
    try:
        for role in (MIGRATION_ROLE, APP_ROLE, CHECKPOINT_ROLE):
            if not admin.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
                admin.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
            admin.execute(sql.SQL(
                "ALTER ROLE {} NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT"
            ).format(sql.Identifier(role)))
        admin.execute(sql.SQL("GRANT CREATE ON DATABASE datatalk_e1 TO {}").format(sql.Identifier(MIGRATION_ROLE)))
        migration = psycopg.connect(role_dsn(MIGRATION_ROLE), autocommit=True, row_factory=dict_row)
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

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts/e1/external_operation_service.py"),
             "--dsn", admin_dsn, "--schema", external_schema, "--port", str(port)],
            cwd=ROOT, stdout=log_handle, stderr=subprocess.STDOUT, text=True,
        )
        wait_for_health(process, base_url, log_path)
        app_pool = make_runtime_pool(role_dsn(APP_ROLE), schema=schema)
        saver = AuthorizedPostgresSaver.from_dsn(role_dsn(CHECKPOINT_ROLE), schema=schema)
        yield SimpleNamespace(
            schema=schema, external_schema=external_schema, base_url=base_url,
            thread_store=WorkflowThreadStore(app_pool), business_store=BusinessStateStore(app_pool),
            saver=saver, gateway=HttpExternalOperationGateway(base_url), process=process,
        )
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
        log_handle.close()
        for name in (schema, external_schema):
            admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name)))
        admin.close()


def make_runner(runtime, **kwargs) -> ReliableOperationRunner:
    return ReliableOperationRunner(
        checkpointer=runtime.saver, business_store=runtime.business_store,
        gateway=runtime.gateway, thread_store=runtime.thread_store,
        retry_delay_seconds=0.01, **kwargs,
    )


def make_state(label: str, *, approval_required: bool = True, behavior: str | None = None):
    run_id = f"run-{label}-{uuid.uuid4().hex}"
    payload = {"business_key": f"{label}-{uuid.uuid4().hex}"}
    if behavior:
        payload["test_behavior"] = behavior
    return build_operation_state(
        tenant_id="tenant-reliability", conversation_id=f"conv-{label}-{uuid.uuid4().hex}",
        thread_id=f"thread-{label}-{uuid.uuid4().hex}", run_id=run_id,
        operation="generic_external_side_effect", request_payload=payload,
        requested_by="e1-test", approval_required=approval_required,
    )


def external_counts(runtime, state) -> tuple[int, int]:
    conn = psycopg.connect(os.environ["E1_POSTGRESQL_DSN"], row_factory=dict_row)
    try:
        conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(runtime.external_schema)))
        operations = conn.execute(
            "SELECT COUNT(*) AS n FROM external_operation WHERE operation=%s AND idempotency_key=%s",
            (state["operation"], state["idempotency_key"]),
        ).fetchone()["n"]
        attempts = conn.execute(
            "SELECT COUNT(*) AS n FROM external_attempt WHERE operation=%s AND idempotency_key=%s AND outcome='attempt'",
            (state["operation"], state["idempotency_key"]),
        ).fetchone()["n"]
        return operations, attempts
    finally:
        conn.close()


def assert_success_evidence(runtime, state, result) -> dict:
    assert result.status == "completed", result.state
    task = runtime.business_store.get_task(tenant_id=state["tenant_id"], task_id=state["task_id"])
    record = runtime.business_store.get_operation(
        tenant_id=state["tenant_id"], operation=state["operation"], idempotency_key=state["idempotency_key"]
    )
    assert task["status"] == "completed"
    assert record["state"] == "succeeded"
    assert record["external_operation_id"] == result.state["external_operation_id"]
    assert record["result_sha256"] == sha256_json(result.response["receipt"]["result"])
    artifact = runtime.business_store.get_artifact(
        tenant_id=state["tenant_id"], artifact_id=record["response_artifact_id"]
    )
    assert artifact["artifact_id"] == f"artifact-{state['task_id']}"
    assert artifact["run_id"] == state["run_id"]
    assert artifact["sha256"] == record["result_sha256"]
    assert artifact["schema_version"] == "e1.v1"
    assert artifact["size_bytes"] > 0
    return {"task": task, "record": record, "artifact": artifact}


def test_approval_resume_and_single_consumption(reliability_runtime):
    runtime = reliability_runtime
    runner = make_runner(runtime)
    state = make_state("approval")
    started = runner.start(state)
    assert started.status == "waiting_for_approval"
    approval = runtime.business_store.get_approval(
        tenant_id=state["tenant_id"], approval_id=state["approval_id"]
    )
    assert approval["status"] == "pending" and approval["consumed_at"] is None
    decided = runtime.business_store.decide_approval(
        tenant_id=state["tenant_id"], approval_id=state["approval_id"], approved=True,
        decided_by="real-approver", expected_request_sha256=state["request_payload_sha256"],
    )
    assert decided["status"] == "approved"
    result = runner.resume(state, approval_id=state["approval_id"])
    evidence = assert_success_evidence(runtime, state, result)
    approval = runtime.business_store.get_approval(
        tenant_id=state["tenant_id"], approval_id=state["approval_id"]
    )
    assert approval["consumed_at"] is not None
    assert approval["consumed_run_id"] == state["run_id"]
    assert external_counts(runtime, state) == (1, 1)

    # 已完成后恢复不得再次执行外部副作用或创建第二个 Artifact。
    recovered = runner.recover(state)
    recovered_evidence = assert_success_evidence(runtime, state, recovered)
    assert recovered_evidence["artifact"]["artifact_id"] == evidence["artifact"]["artifact_id"]
    assert external_counts(runtime, state) == (1, 1)


def test_cancel_pending_approval_prevents_external_operation(reliability_runtime):
    runtime = reliability_runtime
    runner = make_runner(runtime)
    state = make_state("cancel")
    assert runner.start(state).status == "waiting_for_approval"
    canceled = runner.cancel(state)
    assert canceled["status"] == "canceled"
    result = runner.resume(state, approval_id=state["approval_id"])
    assert result.status == "canceled"
    approval = runtime.business_store.get_approval(
        tenant_id=state["tenant_id"], approval_id=state["approval_id"]
    )
    assert approval["status"] == "canceled" and approval["consumed_at"] is None
    assert external_counts(runtime, state) == (0, 0)


def test_explicit_retryable_failures_use_bounded_retries(reliability_runtime):
    runtime = reliability_runtime
    runner = make_runner(runtime, max_retries=2)
    state = make_state("retry", approval_required=False, behavior="flaky_2")
    result = runner.start(state)
    evidence = assert_success_evidence(runtime, state, result)
    assert result.response["receipt"]["attempt_count"] == 3
    assert evidence["record"]["state"] == "succeeded"
    assert external_counts(runtime, state) == (1, 3)


def test_recover_completed_workflow_reconciles_without_new_side_effect(reliability_runtime):
    runtime = reliability_runtime
    runner = make_runner(runtime)
    state = make_state("recover", approval_required=False)
    first = runner.start(state)
    first_evidence = assert_success_evidence(runtime, state, first)
    first_checkpoint = runtime.saver.get_tuple(runner.config(state)).config["configurable"]["checkpoint_id"]
    second = runner.recover(state)
    second_evidence = assert_success_evidence(runtime, state, second)
    second_checkpoint = runtime.saver.get_tuple(runner.config(state)).config["configurable"]["checkpoint_id"]
    assert second.response == first.response
    assert second_evidence["artifact"]["sha256"] == first_evidence["artifact"]["sha256"]
    assert second_evidence["artifact"]["artifact_id"] == first_evidence["artifact"]["artifact_id"]
    assert second_checkpoint == first_checkpoint
    assert external_counts(runtime, state) == (1, 1)
