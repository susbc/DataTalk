"""CLI contract for blocked and redacted PG-03 evidence."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.e5.accept_pg03 import ACCEPTANCE, REQUIRED_ENV, TARGET

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def injected(tmp_path):
    env = {**os.environ, **dict.fromkeys(REQUIRED_ENV, "unused-on-this-path")}
    directory = tmp_path / "secrets"
    directory.mkdir()
    for version in ("current", "next", "revoked"):
        (directory / version).write_text(f"synthetic-{version}-secret", encoding="utf-8")
    target = {
        "dialect": "postgresql", "tenant_id": "tenant-test", "data_source_id": "business",
        "database_connection_id": "live:postgresql", "schema": "business",
        "connection_config_version": 1, "secret_version": "current",
        "permission_policy_version": 1, "statement_timeout_ms": 1000, "secret_ref": str(directory),
    }
    acceptance = {
        "isolated_acceptance": True, "review_ref": "review", "migration_role": "migration",
        "sample_table": "orders", "denied_schema": "other", "denied_table": "orders",
        "business_select": "SELECT id FROM orders", "business_join": "approved_join",
        "business_distribution": "approved_distribution",
        "rotation_secret_version": "next", "revoked_secret_version": "revoked",
        "concurrency": 2, "max_rows": 10,
    }
    for key, name, config in ((TARGET, "target", target), (ACCEPTANCE, "approved", acceptance)):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        env[key] = str(path)
    return env, directory, tmp_path / "evidence.json"


def run_probe(env, output, *, child=None):
    entry = ["-m", "scripts.e5.accept_pg03"] if child is None else ["-c", child]
    return subprocess.run(
        [sys.executable, *entry, "--output", str(output)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
    )


def test_missing_environment_only_prints_key_names(tmp_path):
    env = {key: value for key, value in os.environ.items() if key not in REQUIRED_ENV}
    output = tmp_path / "evidence.json"
    result = run_probe(env, output)
    assert result.returncode == 2
    assert result.stdout.splitlines() == list(REQUIRED_ENV)
    assert result.stderr == ""
    assert not output.exists()


def test_missing_secret_mount_only_prints_configuration_key(injected):
    env, directory, output = injected
    (directory / "next").write_text(" \n", encoding="utf-8")
    result = run_probe(env, output)
    assert result.returncode == 2
    assert result.stdout.splitlines() == [f"{ACCEPTANCE}.rotation_secret_version"]
    assert result.stderr == ""
    assert not output.exists()


def test_failed_driver_diagnostics_are_redacted(injected):
    env, _, output = injected
    child = """
import logging
import sys
from unittest.mock import patch
from scripts.e5 import accept_pg03
from scripts.e5 import pg03_checks

def failing(*_):
    print("synthetic-stdout-secret")
    print("synthetic-stderr-secret", file=sys.stderr)
    logging.error("synthetic-log-secret")
    raise RuntimeError("synthetic-driver-secret")

with patch.object(pg03_checks, "run_checks", failing):
    raise SystemExit(accept_pg03.main())
"""
    result = run_probe(env, output, child=child)
    assert result.returncode == 1
    assert result.stdout == "PG-03 failed\n"
    assert result.stderr == ""
    contents = output.read_text(encoding="utf-8")
    assert "synthetic-" not in contents
    assert json.loads(contents)["error_type"] == "RuntimeError"
    assert stat.S_IMODE(output.stat().st_mode) == 0o600


def test_existing_evidence_stops_before_database_checks(injected):
    env, _, output = injected
    output.write_text("previous evidence", encoding="utf-8")
    result = run_probe(env, output)
    assert result.returncode == 3
    assert result.stdout == "PG03_OUTPUT\n"
    assert result.stderr == ""
    assert output.read_text(encoding="utf-8") == "previous evidence"
