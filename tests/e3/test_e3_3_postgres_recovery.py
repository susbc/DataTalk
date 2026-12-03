"""E3.3：真实 PostgreSQL DatabaseTaskStore 与独立进程 SIGKILL 恢复。"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest

from core.a2a_agents.client import AsyncMetadataA2AClient, stable_metadata_task_id
from core.a2a_agents.operations import remote_task_id
from core.a2a_agents.registry import RemoteAgentRegistration, RemoteAgentRegistry
from core.a2a_agents.server import AGENT_VERSION
from tests.e3.helpers import LocalOIDC, free_port
from tests.e3.test_e3_3_lifecycle import request

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def postgres_schema():
    dsn = os.environ.get("E3_POSTGRESQL_DSN", "")
    if not dsn:
        pytest.skip("需要真实 E3 PostgreSQL DSN；不以 SQLite 或内存替代")
    import psycopg
    from psycopg import sql

    schema = f"e3_a2a_{uuid.uuid4().hex[:10]}"
    admin = psycopg.connect(dsn, autocommit=True)
    admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        yield dsn, schema
    finally:
        admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        admin.close()


def start_server(dsn, schema, port, oidc, marker, log_path):
    environment = os.environ.copy()
    environment.update({
        "E3_TEST_JWKS": json.dumps(oidc.jwks), "E3_TEST_ISSUER": oidc.issuer,
        "E3_TEST_DOMAIN_MARKER": str(marker), "E3_TEST_DOMAIN_DELAY": "5",
    })
    log = log_path.open("a", encoding="utf-8")
    process = subprocess.Popen([
        sys.executable, str(ROOT / "scripts/e3/fault_agent_server.py"),
        "--dsn", dsn, "--schema", schema, "--port", str(port),
    ], cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT)
    process._datatalk_log = log
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"A2A 故障测试服务提前退出：{log_path.read_text(encoding='utf-8')}")
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.2).status_code == 200:
                return process
        except httpx.HTTPError:
            time.sleep(0.05)
    process.kill()
    raise RuntimeError("A2A 故障测试服务启动超时")


def stop_server(process, *, killed=False):
    if process.poll() is None:
        if killed:
            process.kill()
        else:
            process.terminate()
    process.wait(timeout=10)
    process._datatalk_log.close()


@pytest.mark.asyncio
async def test_sigkill_restart_recovers_same_persistent_task_and_artifact(postgres_schema, tmp_path):
    dsn, schema = postgres_schema
    oidc = LocalOIDC()
    port = free_port()
    marker = tmp_path / "domain-entered.txt"
    log_path = tmp_path / "a2a-process.log"
    process = start_server(dsn, schema, port, oidc, marker, log_path)
    execution = None
    try:
        base_url = f"http://127.0.0.1:{port}"
        discovery = RemoteAgentRegistry({
            "metadata_qa_agent": RemoteAgentRegistration("metadata_qa_agent", base_url, AGENT_VERSION)
        })
        client = AsyncMetadataA2AClient(
            discovery, lambda task, run: oidc.issue(task, run),
            timeout_seconds=2, recovery_timeout_seconds=15, poll_interval_seconds=0.05,
        )
        events = []
        execution = asyncio.create_task(client.execute(
            request("postgres-crash"), run_id="postgres-crash-run", progress=events.append,
        ))
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert marker.exists(), "服务未进入真实领域查询"
        first_pid = int(marker.read_text(encoding="utf-8"))
        assert process.pid == first_pid
        stop_server(process, killed=True)

        process = start_server(dsn, schema, port, oidc, marker, log_path)
        response = await execution
        execution = None
        operation_id = stable_metadata_task_id(request("postgres-crash"))
        expected_task = remote_task_id("tenant-a", operation_id)
        assert response.status.value == "completed", response.to_dict()
        assert response.diagnostics["a2a"]["task_id"] == expected_task
        assert response.diagnostics["a2a"]["disconnected"] is True
        assert response.diagnostics["a2a"]["artifact_sha256"]
        assert any(event["event"] == "resume_original" for event in events)
        assert int(marker.read_text(encoding="utf-8")) == process.pid

        duplicate = await client.execute(request("postgres-crash"), run_id="postgres-crash-run")
        assert duplicate.diagnostics["a2a"]["task_id"] == expected_task
        assert duplicate.diagnostics["a2a"]["artifact_sha256"] == response.diagnostics["a2a"]["artifact_sha256"]
        await client.close()

        import psycopg
        from psycopg import sql
        with psycopg.connect(dsn) as connection:
            connection.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            assert connection.execute("SELECT COUNT(*) FROM datatalk_a2a_operations").fetchone()[0] == 1
            row = connection.execute(
                "SELECT id, status, artifacts, metadata FROM datatalk_a2a_tasks"
            ).fetchone()
            assert row[0] == expected_task
            assert row[1]["state"] == "TASK_STATE_COMPLETED"
            assert len(row[2]) == 1
            assert row[3]["datatalk"]["idempotency_key"] == operation_id
    finally:
        if execution is not None:
            execution.cancel()
        stop_server(process)
