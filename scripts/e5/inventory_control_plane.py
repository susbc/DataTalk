"""Read-only inventory for the configured E5.0 control-plane schemas."""
from __future__ import annotations

import json
import os

import psycopg

from core.workflow.factory import APP_DSN_ENV, CHECKPOINT_DSN_ENV, SCHEMA_ENV
from scripts.e0.validate_postgresql_ddl import EXPECTED_TABLES as E0_TABLES
from scripts.e3.metadata_agent_server import A2A_POSTGRESQL_DSN_ENV, A2A_POSTGRESQL_SCHEMA_ENV

CHECKPOINT_TABLES = {"checkpoint_migrations", "checkpoint_blobs", "checkpoint_writes", "checkpoints"}
A2A_TABLES = {"datatalk_a2a_tasks", "datatalk_a2a_operations"}
APPROVAL_COLUMNS = {"consumed_at", "consumed_run_id", "connection_binding"}


def inventory(dsn: str, schema: str, expected: set[str], *, approvals: bool = False) -> dict:
    with psycopg.connect(dsn, connect_timeout=5) as connection:
        connection.execute("SET TRANSACTION READ ONLY")
        connection.execute("SET LOCAL statement_timeout = '5s'")
        version, schema_exists = connection.execute(
            "SELECT current_setting('server_version_num'), "
            "EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s)",
            (schema,),
        ).fetchone()
        rows = connection.execute("""
            SELECT c.relname
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relkind IN ('r', 'p')
        """, (schema,)).fetchall()
        present = {row[0] for row in rows}
        missing_columns = set()
        missing_execution_context = False
        if approvals:
            rows = connection.execute("""
                SELECT c.relname, a.attname FROM pg_attribute a
                JOIN pg_class c ON c.oid = a.attrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = %s AND c.relname IN ('task_approval', 'task_run')
                  AND a.attnum > 0 AND NOT a.attisdropped
            """, (schema,)).fetchall()
            missing_columns = APPROVAL_COLUMNS - {
                column for table, column in rows if table == "task_approval"
            }
            missing_execution_context = ("task_run", "execution_context") not in rows
    complete = schema_exists and not (expected - present or missing_columns or missing_execution_context)
    return {
        "status": "complete" if complete else "gap",
        "server_version_num": version,
        "schema_exists": schema_exists,
        "present_expected_tables": sorted(expected & present),
        "missing_tables": sorted(expected - present),
        "other_table_count": len(present - expected),
        "missing_approval_columns": sorted(missing_columns),
        "missing_execution_context": missing_execution_context,
    }


def main() -> int:
    targets = (
        ("app", APP_DSN_ENV, SCHEMA_ENV, E0_TABLES),
        ("checkpoint", CHECKPOINT_DSN_ENV, SCHEMA_ENV, CHECKPOINT_TABLES),
        ("a2a", A2A_POSTGRESQL_DSN_ENV, A2A_POSTGRESQL_SCHEMA_ENV, A2A_TABLES),
    )
    report = {}
    for label, dsn_var, schema_var, expected in targets:
        missing = [key for key in (dsn_var, schema_var) if not os.environ.get(key, "").strip()]
        if missing:
            report[label] = {"status": "not_configured", "missing_environment": missing}
            continue
        try:
            report[label] = inventory(
                os.environ[dsn_var], os.environ[schema_var], expected, approvals=label == "app",
            )
        except (psycopg.Error, ValueError) as exc:
            report[label] = {"status": "failed", "error_type": type(exc).__name__}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if all(result["status"] == "complete" for result in report.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
