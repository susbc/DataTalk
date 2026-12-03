"""E5.0 integration tests against an explicitly supplied disposable PostgreSQL."""
from __future__ import annotations

import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.live_db import LiveDbError, LiveDbManager
from core.live_db.manager import POSTGRESQL_CONFIG_FILE_ENV
from core.metadata.service import MetadataService

DATABASE_ID = "live:postgresql"


@pytest.fixture
def target(tmp_path):
    dsn = os.environ.get("E50_TEST_POSTGRESQL_ADMIN_DSN")
    if not dsn:
        pytest.skip("需要显式提供隔离 PostgreSQL 测试环境")
    import psycopg
    from psycopg import sql
    from sqlalchemy.engine import make_url

    suffix = uuid.uuid4().hex[:10]
    schema = f"e50_{suffix}"
    owner = f"{schema}_owner"
    runtimes = [f"{schema}_reader_{version}" for version in (1, 2)]
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(mode=0o700)
    config_path = tmp_path / "connection.json"
    connection = psycopg.connect(dsn, autocommit=True)
    config = {
        "dialect": "postgresql", "tenant_id": "tenant-a", "data_source_id": "e50-target",
        "database_connection_id": DATABASE_ID, "schema": schema,
        "connection_config_version": 1, "secret_version": "v1",
        "permission_policy_version": 1, "statement_timeout_ms": 1000,
        "secret_ref": str(secrets_dir),
    }

    def publish(**versions):
        config.update(versions)
        temporary = config_path.with_suffix(".new")
        temporary.write_text(json.dumps(config), encoding="utf-8")
        temporary.replace(config_path)

    manager = LiveDbManager(environ={POSTGRESQL_CONFIG_FILE_ENV: str(config_path)})
    try:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(owner)))
        connection.execute(
            sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(
                sql.Identifier(schema), sql.Identifier(owner),
            )
        )
        connection.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(owner)))
        for number in range(32):
            connection.execute(sql.SQL("CREATE TABLE {}.{} (id integer PRIMARY KEY)").format(
                sql.Identifier(schema), sql.Identifier(f"orders_{number:02}"),
            ))
        connection.execute("RESET ROLE")
        for version, role in enumerate(runtimes, 1):
            password = uuid.uuid4().hex
            connection.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password),
            ))
            connection.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier(schema), sql.Identifier(role),
            ))
            for number in range(32):
                connection.execute(sql.SQL("GRANT SELECT ON {}.{} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(f"orders_{number:02}"),
                    sql.Identifier(role),
                ))
            url = make_url(dsn).set(username=role, password=password)
            secret_path = secrets_dir / f"v{version}"
            secret_path.write_text(url.render_as_string(hide_password=False), encoding="utf-8")
            secret_path.chmod(0o600)
        connection.execute(sql.SQL("CREATE TABLE {}.internal_only (id integer)").format(
            sql.Identifier(schema),
        ))
        publish()
        yield manager, publish, runtimes, schema
    finally:
        manager.dispose()
        connection.execute("RESET ROLE")
        connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        for role in (*runtimes, owner):
            connection.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
        connection.close()


def test_secret_rotation_drains_real_checked_out_connections(target):
    from sqlalchemy.exc import DBAPIError

    manager, publish, roles, schema = target

    def current_role():
        with manager._connection("postgresql", tenant_id="tenant-a") as (connection, selected):
            assert selected == schema
            return connection.exec_driver_sql("SELECT current_user").scalar_one()

    with manager._connection("postgresql", tenant_id="tenant-a") as (previous, _):
        raw = previous.connection.driver_connection
        assert previous.exec_driver_sql("SELECT current_user").scalar_one() == roles[0]
        assert previous.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"
        publish(secret_version="v2")
        with ThreadPoolExecutor(max_workers=2) as executor:
            assert list(executor.map(lambda _: current_role(), range(2))) == [roles[1], roles[1]]
        assert not raw.closed
    assert raw.closed

    publish(secret_version="missing")
    with pytest.raises(LiveDbError, match="预检失败"):
        current_role()
    publish(secret_version="v2", connection_config_version=2)
    assert current_role() == roles[1]
    assert not manager.require_postgres_scope(tenant_id="tenant-b", database_id=DATABASE_ID)
    with manager._connection("postgresql", tenant_id="tenant-a") as (connection, _):
        with pytest.raises(DBAPIError) as rejection:
            connection.exec_driver_sql(f'DELETE FROM "{schema}".orders_00')
        assert rejection.value.orig.pgcode == "25006"


def test_live_metadata_via_http_and_a2a(target):
    from langgraph.checkpoint.memory import InMemorySaver

    from core.a2a_agents.client import AsyncMetadataA2AClient, SyncMetadataA2AClient
    from core.a2a_agents.deployment import (
        build_mcp_backed_metadata_agent, build_oidc_mcp_server, mcp_streamable_http_application,
    )
    from core.a2a_agents.registry import RemoteAgentRegistration, RemoteAgentRegistry
    from core.a2a_agents.remote_agent import RemoteMetadataQAAgent
    from core.a2a_agents.server import AGENT_VERSION, build_metadata_a2a_application
    from core.agents.base import AgentContext
    from core.agents.registry import AgentRegistry
    from core.agents.router import RouteResult
    from core.mcp_tools.client import HttpClientConfig, MCPClient, SyncMCPClient
    from core.mcp_tools.services import DomainServices
    from core.workflow.graph import DataTalkWorkflowRunner
    from core.workflow.state import build_initial_state
    from tests.e3.helpers import LocalOIDC, running_uvicorn

    manager, _, _, _ = target
    service = MetadataService(live_manager=manager)
    direct = service.list_tables(DATABASE_ID, tenant_id="tenant-a")
    expected = {row.name for row in direct.data}
    assert len(expected) == 32
    assert direct.source_info.source.value == "live_db"
    assert direct.source_info.is_complete and direct.source_info.updated_at
    table = service.get_table_schema(DATABASE_ID, "orders_31", tenant_id="tenant-a")
    assert [column.name for column in table.data.columns] == ["id"]
    assert not service.list_tables(DATABASE_ID, tenant_id="tenant-b").source_info.is_complete

    oidc = LocalOIDC()
    mcp = build_oidc_mcp_server(
        DomainServices(metadata_service=service), oidc.verifier(),
        host="127.0.0.1", port=0, enabled_tools={"list_tables", "get_table_schema"},
    )
    with running_uvicorn(mcp_streamable_http_application(mcp)) as (mcp_url, _):
        token = oidc.issue("mcp-test", "mcp-run", databases={DATABASE_ID})
        client = SyncMCPClient(MCPClient(HttpClientConfig(f"{mcp_url}/mcp"), test_token=token))
        try:
            result = client.call_tool("list_tables", {"database_id": DATABASE_ID, "page_size": 50})
            assert {row["name"] for row in result["data"]["data"]} == expected
        finally:
            client.close()
        denied_token = oidc.issue("mcp-denied", "mcp-run", tenant="tenant-b", databases={DATABASE_ID})
        denied = SyncMCPClient(MCPClient(HttpClientConfig(f"{mcp_url}/mcp"), test_token=denied_token))
        try:
            result = denied.call_tool("list_tables", {"database_id": DATABASE_ID})
            assert result["ok"] is False
            assert result["error"]["code"] == "PERMISSION_DENIED"
        finally:
            denied.close()

        remote, remote_mcp = build_mcp_backed_metadata_agent(f"{mcp_url}/mcp")
        app = build_metadata_a2a_application(
            remote, base_url="http://127.0.0.1", verifier=oidc.verifier(),
        )
        try:
            with running_uvicorn(app) as (a2a_url, _):
                app.state.agent_card.supported_interfaces[0].url = f"{a2a_url}/rpc"
                discovery = RemoteAgentRegistry({
                    "metadata_qa_agent": RemoteAgentRegistration("metadata_qa_agent", a2a_url, AGENT_VERSION)
                })
                a2a = SyncMetadataA2AClient(AsyncMetadataA2AClient(
                    discovery, lambda task, run: oidc.issue(task, run, databases={DATABASE_ID}),
                ))
                try:
                    registry = AgentRegistry()
                    registry.register(RemoteMetadataQAAgent(AgentContext(), a2a))

                    class Router:
                        def route(self, *_args, **_kwargs):
                            return RouteResult(
                                intent="metadata_qa", confidence=1, agent="metadata_qa_agent",
                                action="list_tables", parameters={"database_connection": DATABASE_ID},
                            )

                    result = DataTalkWorkflowRunner(
                        router=Router(), registry=registry, checkpointer=InMemorySaver(),
                    ).invoke(build_initial_state(
                        user_query="列出表", tenant_id="tenant-a", conversation_id="e50",
                        thread_id="e50-thread", run_id="e50-run",
                    ))
                    assert result.status.value == "completed", result.diagnostics
                    assert {row["name"] for row in result.data["tables"]} == expected
                    assert result.diagnostics["source_info"]["source"] == "live_db"
                finally:
                    a2a.close()
        finally:
            remote_mcp.close()
