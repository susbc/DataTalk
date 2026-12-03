"""Managed execution binding through the real approval store and operation graph."""
from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from core.live_db import LiveDbManager
from core.live_db.execution_binding import ExecutionBindingError
from core.live_db.manager import POSTGRESQL_CONFIG_FILE_ENV
from core.workflow.operation_graph import ReliableOperationRunner, build_operation_state
from core.workflow.postgres import AuthorizedPostgresSaver, WorkflowThreadStore, make_runtime_pool
from core.workflow.reliability import BusinessStateStore, RetryableOperationError

ROOT = Path(__file__).resolve().parents[2]
DATABASE_ID = "live:postgresql"
VERSIONS = [
    ("connection_config_version", 2),
    ("secret_version", "v2"),
    ("permission_policy_version", 2),
]


@pytest.fixture(scope="module")
def control_plane():
    from langgraph.checkpoint.postgres import PostgresSaver

    dsn = os.environ.get("E50_TEST_POSTGRESQL_ADMIN_DSN")
    if not dsn:
        pytest.skip("需要显式提供隔离 PostgreSQL 测试环境")
    parts = urlsplit(dsn)
    schema = f"e50_binding_{uuid4().hex[:10]}"
    app_role, checkpoint_role = f"{schema}_app", f"{schema}_checkpoint"

    def role_dsn(role):
        return urlunsplit(parts._replace(netloc=f"{role}@{parts.netloc.rsplit('@', 1)[-1]}"))

    app_pool = saver = None
    with psycopg.connect(dsn, autocommit=True) as admin:
        try:
            admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            admin.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            for migration in (
                "docs/e0/postgresql-core-ddl.sql",
                "core/workflow/e1_migration.sql",
                "migrations/e5/001_execution_connection_binding.sql",
            ):
                admin.execute((ROOT / migration).read_text(encoding="utf-8"))
            PostgresSaver(admin).setup()
            for role in (app_role, checkpoint_role):
                admin.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS").format(
                    sql.Identifier(role),
                ))
                admin.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(role),
                ))
            for table in (
                "conversation", "workflow_thread", "business_task", "task_run",
                "task_approval", "idempotency_record", "artifact_ref",
            ):
                admin.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(app_role),
                ))
            for table in ("checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                admin.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(checkpoint_role),
                ))
            admin.execute(sql.SQL("GRANT SELECT ON workflow_thread TO {}").format(
                sql.Identifier(checkpoint_role),
            ))
            app_pool = make_runtime_pool(role_dsn(app_role), schema=schema)
            saver = AuthorizedPostgresSaver.from_dsn(role_dsn(checkpoint_role), schema=schema)
            yield app_pool, saver
        finally:
            if saver is not None:
                saver.close()
            if app_pool is not None:
                app_pool.close()
            admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
            for role in (app_role, checkpoint_role):
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


class RecordingGateway:
    def __init__(self):
        self.executions = []
        self.before_execute = None
        self.before_query = None

    def query(self, **_):
        if self.before_query is not None:
            self.before_query()
        return None

    def execute(self, **request):
        self.executions.append(request)
        if self.before_execute is not None:
            self.before_execute()
        return {
            "external_operation_id": request["idempotency_key"],
            "request_payload_sha256": request["request_payload_sha256"],
            "result": {"finished": True},
        }


@pytest.fixture
def execution(control_plane, tmp_path):
    app_pool, saver = control_plane
    config_file = tmp_path / "managed.json"
    config = {
        "dialect": "postgresql", "tenant_id": "tenant-version-binding",
        "data_source_id": "orders", "database_connection_id": DATABASE_ID,
        "schema": "orders", "statement_timeout_ms": 1000,
        "connection_config_version": 1, "secret_version": "v1",
        "permission_policy_version": 1, "secret_ref": str(tmp_path / "not-mounted"),
    }

    def publish(**versions):
        config.update(versions)
        temporary = config_file.with_suffix(".new")
        temporary.write_text(json.dumps(config), encoding="utf-8")
        temporary.replace(config_file)

    publish()
    manager = LiveDbManager(environ={POSTGRESQL_CONFIG_FILE_ENV: str(config_file)})
    store = BusinessStateStore(app_pool, resolve_connection_binding=manager.resolve_execution_binding)
    gateway = RecordingGateway()
    runner = ReliableOperationRunner(
        business_store=store, checkpointer=saver, thread_store=WorkflowThreadStore(app_pool),
        gateway=gateway, retry_delay_seconds=0,
    )
    return runner, store, gateway, publish


def new_state(*, approval_required=True):
    return build_operation_state(
        tenant_id="tenant-version-binding", conversation_id=f"conv-{uuid4().hex}",
        thread_id=f"thread-{uuid4().hex}", operation="sql_execute",
        database_connection_id=DATABASE_ID, request_payload={"sql": "SELECT id FROM orders"},
        requested_by="server-user", approval_required=approval_required,
    )


def approve(store, state):
    return store.decide_approval(
        tenant_id=state["tenant_id"], approval_id=state["approval_id"],
        approved=True, decided_by="reviewer", expected_request_sha256=state["request_payload_sha256"],
    )


def assert_denied(result, code):
    assert result.status == "security_denied"
    assert result.response["error"] == {"code": code}


@pytest.mark.parametrize("field, version", VERSIONS)
def test_approval_and_resume_reject_each_changed_version(execution, field, version):
    runner, store, gateway, publish = execution
    state = runner.bind_execution_context(new_state())
    started = runner.start(state)
    assert started.status == "waiting_for_approval"
    binding = state["execution_context"]["connection_binding"]
    assert started.interrupt["connection_binding"] == binding
    assert approve(store, state)["connection_binding"] == binding
    run = store.get_run(tenant_id=state["tenant_id"], run_id=state["run_id"])
    assert run["execution_context"] == state["execution_context"]
    assert "secret_ref" not in binding

    publish(**{field: version})
    with pytest.raises(ExecutionBindingError, match="CONNECTION_BINDING_STALE"):
        approve(store, state)
    with pytest.raises(ExecutionBindingError, match="CONNECTION_BINDING_STALE"):
        store.consume_approval(
            tenant_id=state["tenant_id"], approval_id=state["approval_id"],
            run_id=state["run_id"], request_payload_sha256=state["request_payload_sha256"],
        )
    assert_denied(runner.resume(state, approval_id=state["approval_id"]), "CONNECTION_BINDING_STALE")
    assert store.get_approval(
        tenant_id=state["tenant_id"], approval_id=state["approval_id"],
    )["consumed_at"] is None
    assert gateway.executions == []

    fresh = runner.bind_execution_context(new_state())
    assert runner.start(fresh).status == "waiting_for_approval"
    assert approve(store, fresh)["connection_binding"][field] == version
    assert runner.resume(fresh, approval_id=fresh["approval_id"]).status == "completed"
    assert len(gateway.executions) == 1


@pytest.mark.parametrize("field, version", VERSIONS)
def test_unapproved_execution_cannot_dispatch_with_stale_context(execution, field, version):
    runner, _, gateway, publish = execution
    state = runner.bind_execution_context(new_state(approval_required=False))
    publish(**{field: version})
    assert_denied(runner.start(state), "CONNECTION_BINDING_STALE")
    assert gateway.executions == []


def test_versions_are_rechecked_on_retry_after_approval_consumption(execution):
    runner, store, gateway, publish = execution
    state = runner.bind_execution_context(new_state())
    assert runner.start(state).status == "waiting_for_approval"
    approve(store, state)

    def reject_and_rotate():
        publish(secret_version="v2")
        raise RetryableOperationError("test retry")

    gateway.before_execute = reject_and_rotate
    result = runner.resume(state, approval_id=state["approval_id"])
    assert_denied(result, "CONNECTION_BINDING_STALE")
    assert len(gateway.executions) == 1
    assert store.get_approval(
        tenant_id=state["tenant_id"], approval_id=state["approval_id"],
    )["consumed_run_id"] == state["run_id"]


def test_rotation_between_consumption_and_first_dispatch_rejects_execution(execution):
    runner, store, gateway, publish = execution
    state = runner.bind_execution_context(new_state())
    assert runner.start(state).status == "waiting_for_approval"
    approve(store, state)

    gateway.before_query = lambda: publish(connection_config_version=2)
    result = runner.resume(state, approval_id=state["approval_id"])
    assert_denied(result, "CONNECTION_BINDING_STALE")
    assert gateway.executions == []
    assert store.get_approval(
        tenant_id=state["tenant_id"], approval_id=state["approval_id"],
    )["consumed_run_id"] == state["run_id"]


def test_missing_approval_binding_cannot_be_recreated_from_current_versions(execution):
    runner, store, gateway, _ = execution
    state = runner.bind_execution_context(new_state())
    assert runner.start(state).status == "waiting_for_approval"
    with store._transaction(state["tenant_id"]) as connection:
        connection.execute(
            "UPDATE task_approval SET connection_binding=NULL WHERE approval_id=%s",
            (state["approval_id"],),
        )
    with pytest.raises(ExecutionBindingError, match="APPROVAL_BINDING_MISMATCH"):
        approve(store, state)
    assert_denied(runner.resume(state, approval_id=state["approval_id"]), "APPROVAL_BINDING_MISMATCH")
    assert gateway.executions == []


def test_unbound_and_forged_current_contexts_fail_closed(execution):
    runner, _, gateway, publish = execution
    assert_denied(runner.start(new_state()), "CONNECTION_BINDING_REQUIRED")
    state = runner.bind_execution_context(new_state())
    publish(permission_policy_version=2)
    forged = deepcopy(state)
    forged["execution_context"]["connection_binding"]["permission_policy_version"] = 2
    assert_denied(runner.start(forged), "EXECUTION_CONTEXT_MISMATCH")
    assert gateway.executions == []
