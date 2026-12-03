"""E3 test identity and loopback transports against PG-03 deployment databases."""
from __future__ import annotations

import json
import os
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from unittest.mock import patch
from uuid import uuid4

import httpx
import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa

from core.a2a_agents.client import AsyncMetadataA2AClient, SyncMetadataA2AClient
from core.a2a_agents.deployment import (
    build_mcp_backed_metadata_agent, build_oidc_mcp_server, mcp_streamable_http_application,
)
from core.a2a_agents.operations import postgres_task_stores
from core.a2a_agents.registry import RemoteAgentRegistration, RemoteAgentRegistry
from core.a2a_agents.remote_agent import RemoteMetadataQAAgent
from core.a2a_agents.security import OIDCVerifier
from core.a2a_agents.server import AGENT_VERSION, build_metadata_a2a_application, owner_from_context
from core.agents.base import AgentContext
from core.agents.registry import AgentRegistry
from core.agents.router import RouteResult
from core.mcp_tools.client import HttpClientConfig, MCPClient, SyncMCPClient
from core.mcp_tools.services import DomainServices
from core.metadata.service import MetadataService
from core.workflow.graph import DataTalkWorkflowRunner
from core.workflow.postgres import AuthorizedPostgresSaver, WorkflowThreadStore, make_runtime_pool
from core.workflow.state import build_initial_state
from scripts.e5.accept_pg03 import APP_DSN, APP_SCHEMA, A2A_DSN, A2A_SCHEMA, CHECKPOINT_DSN
from scripts.e5.pg03_checks import _hash, require


class _TestIdentity:
    """Short-lived E3 tokens accepted only by this run's loopback endpoints."""

    def __init__(self, database_id: str):
        self.database_id = database_id
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.issuer = "https://oidc.pg03.datatalk.test"
        self.audience = "metadata_qa_agent"
        self.kid = "pg03-ephemeral"
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        public.update(kid=self.kid, use="sig", alg="RS256")
        self.jwks = {"keys": [public]}

    def verifier(self):
        return OIDCVerifier(
            issuer=self.issuer, audience=self.audience, jwks_provider=lambda: self.jwks,
        )

    def issue(self, task: str, run: str, tenant: str):
        now = int(time.time())
        return jwt.encode({
            "iss": self.issuer, "aud": self.audience, "sub": "pg03-acceptance",
            "act": {"sub": "pg03-metadata-node"}, "tenant_id": tenant,
            "scope": "metadata:read", "task_id": task, "run_id": run,
            "allowed_databases": [self.database_id], "allowed_tables": ["*"],
            "allowed_datasources": [], "allow_global_graph_stats": False,
            "iat": now, "nbf": now - 1, "exp": now + 120, "jti": uuid4().hex,
        }, self.key, algorithm="RS256", headers={"kid": self.kid})


@contextmanager
def _http_server(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(
            app, log_config=None, access_log=False, timeout_graceful_shutdown=5,
        ))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        base = f"http://127.0.0.1:{listener.getsockname()[1]}"
        thread.start()
        try:
            deadline = time.monotonic() + 10
            with httpx.Client(trust_env=False, timeout=0.3) as client:
                while time.monotonic() < deadline and thread.is_alive():
                    try:
                        if client.get(f"{base}/health").status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.05)
                else:
                    require(False, "LOOPBACK_HEALTH_CHECK_FAILED")
            yield base
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            require(not thread.is_alive(), "LOOPBACK_SHUTDOWN_FAILED")


@dataclass(frozen=True)
class _Router:
    database_id: str
    table: str

    def route(self, *_args, **_kwargs):
        return RouteResult(
            intent="metadata_qa", confidence=1, agent="metadata_qa_agent", action="table_schema",
            parameters={"database_connection": self.database_id, "table_names": [self.table]},
        )


def _projection(result: dict) -> dict:
    return {
        "table": result["table"]["name"],
        "columns": sorted(
            [(item["name"], item.get("data_type"), item.get("is_primary_key"), item.get("is_nullable"))
             for item in result["columns"]],
            key=lambda item: item[0],
        ),
    }


def _provenance(info: dict) -> float:
    require(
        info["source"] == "live_db" and info["is_complete"] is True
        and type(info.get("updated_at")) in {int, float},
        "INVALID_METADATA_PROVENANCE",
    )
    return info["updated_at"]


def _http_mcp(base, identity, tenant, arguments):
    client = SyncMCPClient(MCPClient(
        HttpClientConfig(f"{base}/mcp"),
        access_token_provider=lambda: identity.issue("pg03-mcp", "pg03-mcp-run", tenant),
    ))
    try:
        return client.call_tool("get_table_schema", arguments)
    finally:
        client.close()


def _a2a_result(env, base, identity, config, table):
    pool = make_runtime_pool(env[APP_DSN], schema=env[APP_SCHEMA])
    saver = None
    try:
        saver = AuthorizedPostgresSaver.from_dsn(env[CHECKPOINT_DSN], schema=env[APP_SCHEMA])
        state = build_initial_state(
            user_query="PG-03 元数据验收", conversation_id=str(uuid4()),
            tenant_id=config.tenant_id, thread_id=f"pg03-{uuid4().hex}", run_id=f"pg03-{uuid4().hex}",
        )
        WorkflowThreadStore(pool).ensure_thread(
            tenant_id=config.tenant_id, conversation_id=state["conversation_id"],
            thread_id=state["thread_id"],
        )
        registry = RemoteAgentRegistry({
            "metadata_qa_agent": RemoteAgentRegistration("metadata_qa_agent", base, AGENT_VERSION),
        })
        client = SyncMetadataA2AClient(AsyncMetadataA2AClient(
            registry, lambda task, run: identity.issue(task, run, config.tenant_id),
        ))
        try:
            agents = AgentRegistry()
            agents.register(RemoteMetadataQAAgent(AgentContext(), client))
            runner = DataTalkWorkflowRunner(
                router=_Router(config.database_connection_id, table), registry=agents,
                checkpointer=saver,
            )
            with saver.bind_identity(
                tenant_id=config.tenant_id, conversation_id=state["conversation_id"],
            ):
                response = runner.invoke(state)
        finally:
            client.close()
    finally:
        if saver is not None:
            saver.close()
        pool.close()
    require(response.status.value == "completed" and bool(response.data), "A2A_METADATA_NOT_COMPLETED")
    require(response.diagnostics.get("workflow_engine") == "langgraph", "LANGGRAPH_NOT_OBSERVED")
    require(response.diagnostics.get("a2a", {}).get("transport") == "JSONRPC", "A2A_NOT_OBSERVED")
    return response.data, response.diagnostics.get("source_info", {})


def metadata_chain(env, manager, config, table) -> dict:
    service = MetadataService(live_manager=manager)
    target = config.database_connection_id
    direct = service.get_table_schema(target, table, tenant_id=config.tenant_id).to_dict()
    require(bool(direct["data"]), "DIRECT_TABLE_NOT_OBSERVED")
    expected = _projection(direct["data"])
    direct_at = _provenance(direct["source_info"])
    identity = _TestIdentity(target)
    mcp_server = build_oidc_mcp_server(
        DomainServices(metadata_service=service), identity.verifier(),
        host="127.0.0.1", port=0, enabled_tools={"get_table_schema"},
    )
    # The temporary endpoints are local. This does not change the caller or any deployment service.
    local_environ = {
        key: value for key, value in os.environ.items()
        if key.lower() not in {"http_proxy", "https_proxy", "all_proxy"}
    }
    with patch.dict(os.environ, local_environ, clear=True):
        with _http_server(mcp_streamable_http_application(mcp_server)) as mcp_base:
            arguments = {"database_id": target, "table_name": table}
            mcp = _http_mcp(mcp_base, identity, config.tenant_id, arguments)
            require(mcp["ok"] and bool(mcp["data"]["data"]), "MCP_TABLE_NOT_OBSERVED")
            mcp_at = _provenance(mcp["source_info"])
            require(_projection(mcp["data"]["data"]) == expected, "DIRECT_MCP_SCHEMA_MISMATCH")
            denied = _http_mcp(mcp_base, identity, f"pg03-denied-{uuid4().hex}", arguments)
            require(
                not denied["ok"] and denied["error"]["code"] == "PERMISSION_DENIED",
                "MCP_WRONG_TENANT_NOT_DENIED",
            )

            remote, remote_mcp = build_mcp_backed_metadata_agent(f"{mcp_base}/mcp")
            try:
                engine, store_type, operation_store = postgres_task_stores(env[A2A_DSN], schema=env[A2A_SCHEMA])
                operation_store.create_table = False
                task_store = store_type(
                    engine, create_table=False, table_name="datatalk_a2a_tasks",
                    owner_resolver=owner_from_context,
                )
                app = build_metadata_a2a_application(
                    remote, base_url="http://127.0.0.1", verifier=identity.verifier(),
                    task_store=task_store, operation_store=operation_store,
                )
                with _http_server(app) as a2a_base:
                    app.state.agent_card.supported_interfaces[0].url = f"{a2a_base}/rpc"
                    a2a, a2a_source = _a2a_result(env, a2a_base, identity, config, table)
            finally:
                remote_mcp.close()
    require(_projection(a2a) == expected, "DIRECT_A2A_SCHEMA_MISMATCH")
    a2a_at = _provenance(a2a_source)
    require(mcp["source_info"].get("schema_version") == "metadata.v1", "METADATA_SCHEMA_VERSION")
    snapshot = mcp["source_info"].get("snapshot_id")
    return {
        "identity_mode": "ephemeral_e3_oidc", "source": "live_db", "is_complete": True,
        "direct_observed_at": direct_at, "mcp_observed_at": mcp_at, "a2a_observed_at": a2a_at,
        "snapshot_id": _hash(snapshot) if snapshot else None, "source_updated_at": None,
        "schema_version": "metadata.v1", "metadata_projection_sha256": _hash(expected),
        "column_count": len(expected["columns"]), "direct_matches_mcp_and_a2a": True,
        "mcp_cross_tenant_denied": True, "control_plane_persistence_used": True,
    }
