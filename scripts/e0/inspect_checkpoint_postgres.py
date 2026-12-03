"""Initialize and inspect the selected Checkpointer's real schema, then clean up."""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import uuid
from pathlib import Path
from urllib.parse import urlparse

import psycopg
from psycopg import sql
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.postgres.base import MIGRATIONS

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "docs/e0/checkpoint-postgres-schema-inventory.json"
DEFAULT_DSN = "postgresql://datatalk_admin@127.0.0.1:55432/datatalk_e0"
EXPECTED_TABLES = {"checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"}


def run_inspection() -> dict:
    dsn = os.environ.get("E0_POSTGRESQL_DSN", DEFAULT_DSN)
    parsed = urlparse(dsn)
    schema = f"e0_checkpoint_{uuid.uuid4().hex[:12]}"
    residual = None
    tables: dict[str, dict] = {}
    migration_versions: list[int] = []
    server_version = None
    error = None
    conn = psycopg.connect(dsn, autocommit=True)
    try:
        server_version = conn.execute("SELECT current_setting('server_version')").fetchone()[0]
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        PostgresSaver(conn).setup()
        migration_versions = [row[0] for row in conn.execute(
            "SELECT v FROM checkpoint_migrations ORDER BY v"
        ).fetchall()]
        table_rows = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = %s ORDER BY tablename", (schema,)
        ).fetchall()
        for (table,) in table_rows:
            columns = conn.execute(
                """SELECT column_name, data_type, is_nullable, column_default
                   FROM information_schema.columns
                   WHERE table_schema = %s AND table_name = %s
                   ORDER BY ordinal_position""",
                (schema, table),
            ).fetchall()
            primary_keys = conn.execute(
                """SELECT a.attname FROM pg_index i
                   JOIN pg_class c ON c.oid = i.indrelid
                   JOIN pg_namespace n ON n.oid = c.relnamespace
                   JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY(i.indkey)
                   WHERE n.nspname = %s AND c.relname = %s AND i.indisprimary
                   ORDER BY a.attnum""",
                (schema, table),
            ).fetchall()
            indexes = conn.execute(
                """SELECT indexname, indexdef FROM pg_indexes
                   WHERE schemaname = %s AND tablename = %s ORDER BY indexname""",
                (schema, table),
            ).fetchall()
            tables[table] = {
                "columns": [
                    {"name": name, "type": data_type, "nullable": nullable == "YES", "default": default}
                    for name, data_type, nullable, default in columns
                ],
                "primary_key": [row[0] for row in primary_keys],
                "indexes": [{"name": name, "definition": definition} for name, definition in indexes],
            }
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        residual = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s)", (schema,)
        ).fetchone()[0]
        conn.close()

    tenant_columns = {
        table: [column["name"] for column in detail["columns"] if column["name"] == "tenant_id"]
        for table, detail in tables.items()
    }
    passed = (
        error is None and set(tables) == EXPECTED_TABLES and not residual
        and migration_versions == list(range(len(MIGRATIONS)))
    )
    return {
        "passed": passed,
        "package_version": importlib.metadata.version("langgraph-checkpoint-postgres"),
        "langgraph_version": importlib.metadata.version("langgraph"),
        "server_version": server_version,
        "database": parsed.path.lstrip("/"),
        "host": parsed.hostname,
        "port": parsed.port,
        "migration_count": len(MIGRATIONS),
        "migration_versions": migration_versions,
        "migrations_sha256": hashlib.sha256("\n".join(MIGRATIONS).encode()).hexdigest(),
        "tables": tables,
        "tenant_id_columns": tenant_columns,
        "authorization_implication": "No tenant_id column is present. Application ownership checks through workflow_thread are mandatory before every get/put/list/delete/resume operation.",
        "cleanup": {"schema": schema, "residual": residual},
        "error": error,
        "scope": "Real package setup and catalog inspection only; no graph execution, business authorization adapter or production migration.",
    }


def main() -> int:
    result = run_inspection()
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: result[key] for key in (
        "passed", "package_version", "langgraph_version", "migration_count", "migration_versions", "cleanup", "error"
    )}, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
