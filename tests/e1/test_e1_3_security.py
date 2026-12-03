"""E1.3 真实运行角色与 Checkpoint 多租户隔离测试。"""
from __future__ import annotations

import os
import uuid

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from core.agents.base import AgentInput
from core.agents.registry import AgentRegistry
from core.agents.response import AgentResponse, AgentStatus
from core.agents.router import RouterAgent
from core.workflow.graph import DataTalkWorkflowRunner
from core.workflow.postgres import (
    AuthorizedPostgresSaver, TenantAccessError, WorkflowThreadStore, make_runtime_pool,
)
from core.workflow.state import build_initial_state


ROLE_PREFIX = "datatalk_e1"
MIGRATION_ROLE = f"{ROLE_PREFIX}_migration"
APP_ROLE = f"{ROLE_PREFIX}_app"
CHECKPOINT_ROLE = f"{ROLE_PREFIX}_checkpoint"
BUSINESS_TABLES = [
    "conversation", "conversation_context", "conversation_message", "workflow_thread",
    "business_task", "task_run", "task_approval", "idempotency_record", "artifact_ref",
    "audit_event_index", "remote_agent_registry",
]
CHECKPOINT_TABLES = ["checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"]


class Agent:
    name = "metadata_qa_agent"
    supported_intents = ("metadata_qa",)

    def execute(self, agent_input: AgentInput):
        return AgentResponse(
            conversation_id=agent_input.conversation_id, message_id=agent_input.message_id,
            intent=agent_input.intent, agent=self.name, status=AgentStatus.COMPLETED,
            content="ok",
        )


def role_dsn(role: str) -> str:
    return _replace_user(os.environ["E1_POSTGRESQL_DSN"], role)


def _replace_user(dsn: str, role: str) -> str:
    from urllib.parse import urlsplit, urlunsplit
    parts = urlsplit(dsn)
    host = parts.hostname or "127.0.0.1"
    port = f":{parts.port}" if parts.port else ""
    return urlunsplit((parts.scheme, f"{role}@{host}{port}", parts.path, parts.query, parts.fragment))


@pytest.fixture(scope="module")
def runtime_schema():
    if not os.environ.get("E1_POSTGRESQL_DSN"):
        pytest.skip("需要真实 E1 PostgreSQL DSN")
    from langgraph.checkpoint.postgres import PostgresSaver

    admin_dsn = os.environ["E1_POSTGRESQL_DSN"]
    admin = psycopg.connect(admin_dsn, autocommit=True, row_factory=dict_row)
    schema = f"e1_secure_{uuid.uuid4().hex[:10]}"
    try:
        for role in (MIGRATION_ROLE, APP_ROLE, CHECKPOINT_ROLE):
            exists = admin.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone()
            if not exists:
                admin.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
            admin.execute(sql.SQL(
                "ALTER ROLE {} NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT"
            ).format(sql.Identifier(role)))
        admin.execute(sql.SQL("GRANT CREATE ON DATABASE datatalk_e1 TO {}").format(sql.Identifier(MIGRATION_ROLE)))
        migration = psycopg.connect(role_dsn(MIGRATION_ROLE), autocommit=True, row_factory=dict_row)
        try:
            migration.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            migration.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            migration.execute(open("docs/e0/postgresql-core-ddl.sql", encoding="utf-8").read())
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
        yield schema
    finally:
        admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        admin.close()


def test_real_runtime_role_attributes_and_ownership(runtime_schema):
    admin = psycopg.connect(os.environ["E1_POSTGRESQL_DSN"], row_factory=dict_row)
    try:
        rows = admin.execute(
            "SELECT rolname, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname=ANY(%s)",
            ([MIGRATION_ROLE, APP_ROLE, CHECKPOINT_ROLE],),
        ).fetchall()
        assert len(rows) == 3
        assert all(not row["rolsuper"] and not row["rolbypassrls"] for row in rows)
        assert all(not row["rolcreatedb"] and not row["rolcreaterole"] for row in rows)
        owned = admin.execute(
            """SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
               WHERE n.nspname=%s AND pg_get_userbyid(c.relowner)=ANY(%s)""",
            (runtime_schema, [APP_ROLE, CHECKPOINT_ROLE]),
        ).fetchall()
        assert owned == []
    finally:
        admin.close()


def test_application_runtime_actual_login_rls_and_ddl(runtime_schema):
    app_pool = make_runtime_pool(role_dsn(APP_ROLE), schema=runtime_schema)
    store = WorkflowThreadStore(app_pool)
    try:
        store.ensure_thread(tenant_id="tenant-a", conversation_id="conv-a", thread_id="thread-a")
        store.ensure_thread(tenant_id="tenant-b", conversation_id="conv-b", thread_id="thread-b")
        conn = psycopg.connect(role_dsn(APP_ROLE), autocommit=True)
        try:
            conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(runtime_schema)))
            with conn.transaction():
                conn.execute("SELECT set_config('datatalk.tenant_id', 'tenant-a', true)")
                assert conn.execute("SELECT COUNT(*) FROM conversation WHERE conversation_id='conv-a'").fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM conversation WHERE conversation_id='conv-b'").fetchone()[0] == 0
                cur = conn.execute("UPDATE conversation SET title='illegal' WHERE conversation_id='conv-b'")
                assert cur.rowcount == 0
                cur = conn.execute("DELETE FROM conversation WHERE conversation_id='conv-b'")
                assert cur.rowcount == 0
            with conn.transaction():
                assert conn.execute("SELECT COUNT(*) FROM conversation").fetchone()[0] == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("CREATE TABLE forbidden_runtime_ddl (id integer)")
        finally:
            conn.close()
    finally:
        app_pool.close()


def test_checkpointer_get_put_list_delete_resume_isolation(runtime_schema):
    app_pool = make_runtime_pool(role_dsn(APP_ROLE), schema=runtime_schema)
    store = WorkflowThreadStore(app_pool)
    saver = AuthorizedPostgresSaver.from_dsn(role_dsn(CHECKPOINT_ROLE), schema=runtime_schema)
    thread_id = f"secure-{uuid.uuid4().hex}"
    conversation_id = f"conv-{uuid.uuid4().hex}"
    store.ensure_thread(tenant_id="tenant-a", conversation_id=conversation_id, thread_id=thread_id)
    registry = AgentRegistry()
    registry.register(Agent())
    runner = DataTalkWorkflowRunner(router=RouterAgent(llm=None), registry=registry, checkpointer=saver)
    state = build_initial_state(
        user_query="有多少张表", conversation_id=conversation_id, tenant_id="tenant-a",
        thread_id=thread_id,
    )
    try:
        with saver.bind_identity(tenant_id="tenant-a", conversation_id=conversation_id):
            assert runner.invoke(state).status == AgentStatus.COMPLETED
        config_a = {"configurable": {"thread_id": thread_id, "checkpoint_ns": "", "tenant_id": "tenant-a"}}
        config_b = {"configurable": {"thread_id": thread_id, "checkpoint_ns": "", "tenant_id": "tenant-b"}}
        latest = saver.get_tuple(config_a)
        assert latest is not None
        assert len(list(saver.list(config_a))) >= 3

        with pytest.raises(TenantAccessError):
            saver.get_tuple(config_b)
        with pytest.raises(TenantAccessError):
            list(saver.list(config_b))
        with pytest.raises(TenantAccessError):
            saver.put(config_b, latest.checkpoint, latest.metadata, {})
        with pytest.raises(TenantAccessError):
            saver.put_writes(config_b, [], "task-write")
        with pytest.raises(TenantAccessError):
            saver.delete_thread(config_b)
        with pytest.raises(TenantAccessError):
            runner.graph.invoke(None, config_b)  # resume 路径
        assert saver.get_tuple(config_a) is not None

        saver.delete_thread(config_a)
        assert saver.get_tuple(config_a) is None
        with saver.authorizer.pool.connection() as conn:
            assert conn.execute("SELECT current_setting('datatalk.tenant_id', true)").fetchone()["current_setting"] == ""
    finally:
        saver.close()
        app_pool.close()


def test_checkpointer_runtime_cannot_setup_or_read_business_rows(runtime_schema):
    saver = AuthorizedPostgresSaver.from_dsn(role_dsn(CHECKPOINT_ROLE), schema=runtime_schema)
    try:
        with pytest.raises(PermissionError):
            saver.setup()
        with saver.authorizer.pool.connection() as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT * FROM business_task")
    finally:
        saver.close()
