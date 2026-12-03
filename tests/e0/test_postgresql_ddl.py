import os
from pathlib import Path

import pytest

from scripts.e0.validate_postgresql_ddl import DDL_PATH, EXPECTED_TABLES, run_validation


def test_core_ddl_declares_all_entities_and_tenant_policies():
    ddl = DDL_PATH.read_text(encoding="utf-8")
    for table in EXPECTED_TABLES:
        assert f"CREATE TABLE {table} (" in ddl
        assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;" in ddl
    assert "thread_id text PRIMARY KEY" in ddl
    assert "UNIQUE (tenant_id, task_type, idempotency_key)" in ddl
    assert "CREATE TABLE checkpoints" not in ddl


@pytest.mark.skipif(not os.environ.get("E0_POSTGRESQL_DSN"), reason="Set E0_POSTGRESQL_DSN for live DDL validation")
def test_live_postgresql_ddl_validation():
    result = run_validation()
    assert result["passed"], [check for check in result["checks"] if not check["passed"]]
    assert result["residual_schema"] is False
