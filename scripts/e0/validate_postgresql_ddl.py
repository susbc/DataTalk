"""Execute and verify the E0 core DDL in a rollback-only PostgreSQL transaction."""
from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse

import psycopg2
from psycopg2 import sql

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DDL_PATH = ROOT / "docs/e0/postgresql-core-ddl.sql"
OUTPUT = ROOT / "docs/e0/postgresql-ddl-validation-results.json"
DEFAULT_DSN = "postgresql://datatalk_admin@127.0.0.1:55432/datatalk_e0"
EXPECTED_TABLES = {
    "conversation", "conversation_context", "conversation_message", "workflow_thread", "business_task",
    "task_run", "task_approval", "idempotency_record", "artifact_ref",
    "audit_event_index", "remote_agent_registry",
}
HASH = "a" * 64


def run_validation(dsn: str | None = None) -> dict:
    dsn = dsn or os.environ.get("E0_POSTGRESQL_DSN", DEFAULT_DSN)
    parsed = urlparse(dsn)
    schema = f"e0_ddl_{uuid.uuid4().hex[:12]}"
    checks: list[dict] = []

    def record(name: str, passed: bool, detail: object = "") -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    conn = psycopg2.connect(dsn, connect_timeout=10)
    conn.autocommit = False
    residual = None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('server_version'), current_user")
            server_version, connection_role = cur.fetchone()
            validation_role = f"{schema}_role"
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOSUPERUSER NOBYPASSRLS").format(
                sql.Identifier(validation_role)
            ))
            cur.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(
                sql.Identifier(schema), sql.Identifier(validation_role)
            ))
            cur.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(validation_role)))
            cur.execute("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user")
            bypasses_rls = cur.fetchone()[0]
            record("validation_role_cannot_bypass_rls", not bypasses_rls,
                   {"connection_role": connection_role, "temporary_validation_role": validation_role})

            cur.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(schema)))
            cur.execute(DDL_PATH.read_text(encoding="utf-8"))

            cur.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = %s ORDER BY tablename",
                (schema,),
            )
            tables = {row[0] for row in cur.fetchall()}
            record("all_core_tables_created", tables == EXPECTED_TABLES, sorted(tables))

            cur.execute(
                """SELECT c.relname FROM pg_class c
                   JOIN pg_namespace n ON n.oid = c.relnamespace
                   WHERE n.nspname = %s AND c.relkind = 'r'
                     AND (NOT c.relrowsecurity OR NOT c.relforcerowsecurity)""",
                (schema,),
            )
            unprotected = [row[0] for row in cur.fetchall()]
            record("rls_enabled_and_forced_on_every_table", not unprotected, unprotected)

            cur.execute(
                """SELECT indexname FROM pg_indexes
                   WHERE schemaname = %s AND indexname = ANY(%s) ORDER BY indexname""",
                (schema, [
                    "business_task_tenant_status_created_idx", "task_run_thread_created_idx",
                    "task_approval_one_pending_idx", "idempotency_expiry_idx",
                    "audit_event_trace_idx", "remote_agent_discovery_idx",
                ]),
            )
            indexes = [row[0] for row in cur.fetchall()]
            record("critical_query_indexes_present", len(indexes) == 6, indexes)

            cur.execute(
                """SELECT COUNT(*) FROM pg_constraint c
                   JOIN pg_namespace n ON n.oid = c.connamespace
                   WHERE n.nspname = %s AND c.contype = 'f'""",
                (schema,),
            )
            foreign_key_count = cur.fetchone()[0]
            record("foreign_keys_created", foreign_key_count >= 10, foreign_key_count)

            def set_tenant(value: str | None) -> None:
                if value is None:
                    cur.execute("SELECT set_config('datatalk.tenant_id', '', true)")
                else:
                    cur.execute("SELECT set_config('datatalk.tenant_id', %s, true)", (value,))

            def insert_conversation(tenant: str, conversation_id: str) -> None:
                set_tenant(tenant)
                cur.execute(
                    "INSERT INTO conversation (tenant_id, conversation_id) VALUES (%s, %s)",
                    (tenant, conversation_id),
                )

            def expect_rejection(name: str, statement: str, params: tuple = ()) -> None:
                cur.execute("SAVEPOINT expected_rejection")
                try:
                    cur.execute(statement, params)
                except psycopg2.Error as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT expected_rejection")
                    cur.execute("RELEASE SAVEPOINT expected_rejection")
                    record(name, True, exc.diag.sqlstate or type(exc).__name__)
                else:
                    cur.execute("RELEASE SAVEPOINT expected_rejection")
                    record(name, False, "statement unexpectedly succeeded")

            insert_conversation("tenant-a", "conversation-a")
            cur.execute(
                "INSERT INTO workflow_thread (tenant_id, conversation_id, thread_id) VALUES ('tenant-a', 'conversation-a', 'shared-thread')"
            )
            cur.execute(
                """INSERT INTO business_task
                   (tenant_id, conversation_id, thread_id, task_id, request_id, task_type, intent, status, idempotency_key)
                   VALUES ('tenant-a', 'conversation-a', 'shared-thread', 'task-a', 'request-a', 'sql_generate', 'sql_generate', 'running', 'idem-a')"""
            )
            cur.execute(
                """INSERT INTO task_run (tenant_id, task_id, thread_id, run_id, attempt_no, status)
                   VALUES ('tenant-a', 'task-a', 'shared-thread', 'run-a', 1, 'running')"""
            )
            cur.execute(
                "INSERT INTO conversation_message (tenant_id, conversation_id, message_id, sequence_no, role) VALUES ('tenant-a', 'conversation-a', 'message-a', 1, 'user')"
            )
            cur.execute(
                """INSERT INTO task_approval
                   (tenant_id, task_id, run_id, approval_id, action_type, status, requested_by, request_payload_sha256, expires_at)
                   VALUES ('tenant-a', 'task-a', 'run-a', 'approval-a', 'sql_execute', 'pending', 'user-a', %s, now() + interval '1 hour')""",
                (HASH,),
            )
            cur.execute(
                """INSERT INTO idempotency_record
                   (tenant_id, operation, idempotency_key, task_id, request_payload_sha256, state, external_operation_id, expires_at)
                   VALUES ('tenant-a', 'sql_execute', 'idem-a', 'task-a', %s, 'succeeded', 'external-a', now() + interval '30 days')""",
                (HASH,),
            )
            cur.execute(
                """INSERT INTO artifact_ref
                   (tenant_id, task_id, run_id, artifact_id, artifact_type, uri, sha256, size_bytes, schema_version)
                   VALUES ('tenant-a', 'task-a', 'run-a', 'artifact-a', 'sql_result', 'datatalk-artifact://result/a', %s, 12, '1.0.0')""",
                (HASH,),
            )

            insert_conversation("tenant-b", "conversation-b")
            cur.execute("SELECT COUNT(*) FROM conversation WHERE conversation_id = 'conversation-a'")
            record("cross_tenant_read_returns_zero", cur.fetchone()[0] == 0)
            cur.execute("UPDATE conversation SET title = 'illegal' WHERE conversation_id = 'conversation-a'")
            record("cross_tenant_update_affects_zero", cur.rowcount == 0)
            expect_rejection(
                "global_thread_id_collision_rejected",
                "INSERT INTO workflow_thread (tenant_id, conversation_id, thread_id) VALUES ('tenant-b', 'conversation-b', 'shared-thread')",
            )
            expect_rejection(
                "cross_tenant_foreign_key_rejected",
                "INSERT INTO conversation_message (tenant_id, conversation_id, message_id, sequence_no, role) VALUES ('tenant-b', 'conversation-a', 'illegal-message', 1, 'user')",
            )
            cur.execute("SELECT COUNT(*) FROM business_task WHERE task_id = 'task-a'")
            record("cross_tenant_task_read_returns_zero", cur.fetchone()[0] == 0)

            set_tenant("tenant-a")
            expect_rejection(
                "second_pending_approval_rejected",
                """INSERT INTO task_approval
                   (tenant_id, task_id, run_id, approval_id, action_type, status, requested_by, request_payload_sha256, expires_at)
                   VALUES ('tenant-a', 'task-a', 'run-a', 'approval-a2', 'sql_execute', 'pending', 'user-a', %s, now() + interval '1 hour')""",
                (HASH,),
            )
            expect_rejection(
                "inconsistent_approved_decision_rejected",
                """INSERT INTO task_approval
                   (tenant_id, task_id, run_id, approval_id, action_type, status, requested_by, request_payload_sha256, expires_at)
                   VALUES ('tenant-a', 'task-a', 'run-a', 'approval-invalid', 'sql_execute', 'approved', 'user-a', %s, now() + interval '1 hour')""",
                (HASH,),
            )
            expect_rejection(
                "succeeded_idempotency_without_external_id_rejected",
                """INSERT INTO idempotency_record
                   (tenant_id, operation, idempotency_key, task_id, request_payload_sha256, state, expires_at)
                   VALUES ('tenant-a', 'sql_execute', 'idem-invalid', 'task-a', %s, 'succeeded', now() + interval '30 days')""",
                (HASH,),
            )
            set_tenant(None)
            cur.execute("SELECT COUNT(*) FROM conversation")
            record("missing_tenant_context_returns_zero", cur.fetchone()[0] == 0)
    finally:
        conn.rollback()
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s)", (schema,))
            residual = cur.fetchone()[0]
        record("rollback_leaves_no_schema", not residual, {"schema": schema, "exists": residual})
        conn.close()

    return {
        "passed": all(check["passed"] for check in checks),
        "database": parsed.path.lstrip("/"),
        "host": parsed.hostname,
        "port": parsed.port,
        "server_version": server_version,
        "validation_role": validation_role,
        "transactional_validation": True,
        "residual_schema": residual,
        "check_count": len(checks),
        "passed_count": sum(check["passed"] for check in checks),
        "failed_count": sum(not check["passed"] for check in checks),
        "checks": checks,
        "scope": "Draft business DDL only; no production migration and no LangGraph internal DDL changes.",
    }


def main() -> int:
    result = run_validation()
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: result[key] for key in (
        "passed", "server_version", "check_count", "passed_count", "failed_count", "residual_schema"
    )}, ensure_ascii=False))
    if not result["passed"]:
        print(json.dumps([check for check in result["checks"] if not check["passed"]], ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
