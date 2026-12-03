"""E3.4：真实 Neo4j 的 LangGraph → A2A → MCP HTTP／Stdio 对照。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from core.a2a_agents.client import AsyncMetadataA2AClient, SyncMetadataA2AClient
from core.a2a_agents.deployment import (
    build_mcp_backed_metadata_agent, build_oidc_mcp_server, mcp_streamable_http_application,
)
from core.a2a_agents.registry import RemoteAgentRegistration, RemoteAgentRegistry
from core.a2a_agents.security import current_delegation_token
from core.a2a_agents.server import AGENT_VERSION, build_metadata_a2a_application
from core.agents.base import AgentContext, AgentInput
from core.agents.metadata_qa import MetadataQAAgent
from core.agents.registry import AgentRegistry
from core.agents.router import RouteResult
from core.mcp_tools.client import MCPClient, StdioClientConfig, SyncMCPClient
from core.mcp_tools.metadata_client import MCPMetadataService
from core.mcp_tools.services import DomainServices
from core.workflow.graph import DataTalkWorkflowRunner
from core.workflow.state import build_initial_state
from tests.e3.helpers import LocalOIDC, running_uvicorn

ROOT = Path(__file__).resolve().parents[2]


class GraphRouter:
    def route(self, user_query, context_snapshot=None, recent_messages=""):
        return RouteResult(intent="metadata_qa", confidence=1, agent="metadata_qa_agent", action="graph_stats")


@pytest.fixture
def real_neo4j_service():
    try:
        import config
        from neo4j import GraphDatabase
        from core.knowledge.neo4j_client import Neo4jClient
        from core.metadata.service import MetadataService
        driver = GraphDatabase.driver(
            config.NEO4J_URI, auth=(config.NEO4J_USER, config.NEO4J_PASSWORD), connection_timeout=3,
        )
        driver.verify_connectivity()
    except Exception as exc:
        pytest.skip(f"真实 Neo4j 不可用：{type(exc).__name__}")
        return None
    client = Neo4jClient(config.NEO4J_URI, config.NEO4J_USER, config.NEO4J_PASSWORD, config.NEO4J_DATABASE)
    client.driver = driver
    try:
        yield MetadataService(neo4j_client=client)
    finally:
        driver.close()


@pytest.mark.parametrize("transport", ["streamable-http", "stdio"])
def test_real_neo4j_full_chain_transport_parity(real_neo4j_service, transport):
    oidc = LocalOIDC()
    direct = MetadataQAAgent(AgentContext(metadata_service=real_neo4j_service)).execute(AgentInput(
        user_query="图谱统计", conversation_id="real-direct", message_id="real-direct",
        intent="metadata_qa", parameters={"action": "graph_stats"},
    ))
    assert direct.status.value == "completed"
    assert direct.diagnostics["source_info"]["source"] == "neo4j"

    mcp_client = None
    if transport == "streamable-http":
        mcp_server = build_oidc_mcp_server(
            DomainServices(metadata_service=real_neo4j_service), oidc.verifier(),
            host="127.0.0.1", port=0, enabled_tools={"get_graph_stats"},
        )
        mcp_context = running_uvicorn(mcp_streamable_http_application(mcp_server))
    else:
        mcp_context = None

    if mcp_context is not None:
        with mcp_context as (mcp_base, _):
            remote_agent, mcp_client = build_mcp_backed_metadata_agent(f"{mcp_base}/mcp")
            _assert_remote_chain(remote_agent, mcp_client, oidc, direct, transport)
    else:
        environment = os.environ.copy()
        environment.update({"E3_TEST_JWKS": json.dumps(oidc.jwks), "E3_TEST_ISSUER": oidc.issuer})
        mcp_client = SyncMCPClient(MCPClient(
            StdioClientConfig(
                command=sys.executable, args=(str(ROOT / "scripts/e3/test_neo4j_mcp_server.py"),),
                cwd=str(ROOT), env=environment,
            ), access_token_provider=current_delegation_token, timeout_seconds=10,
        ))
        remote_agent = MetadataQAAgent(AgentContext(metadata_service=MCPMetadataService(mcp_client)))
        _assert_remote_chain(remote_agent, mcp_client, oidc, direct, transport)


def _assert_remote_chain(remote_agent, mcp_client, oidc, direct, transport):
    app = build_metadata_a2a_application(
        remote_agent, base_url="http://127.0.0.1", verifier=oidc.verifier(), timeout_seconds=15,
    )
    try:
        with running_uvicorn(app) as (base_url, _):
            app.state.agent_card.supported_interfaces[0].url = f"{base_url}/rpc"
            discovery = RemoteAgentRegistry({
                "metadata_qa_agent": RemoteAgentRegistration("metadata_qa_agent", base_url, AGENT_VERSION)
            })
            client = SyncMetadataA2AClient(AsyncMetadataA2AClient(
                discovery,
                lambda task, run: oidc.issue(
                    task, run, scope="metadata:read graph:read", global_stats=True,
                ),
                timeout_seconds=15, recovery_timeout_seconds=3,
            ))
            try:
                registry = AgentRegistry()
                from core.a2a_agents.remote_agent import RemoteMetadataQAAgent
                registry.register(RemoteMetadataQAAgent(AgentContext(), client))
                response = DataTalkWorkflowRunner(
                    router=GraphRouter(), registry=registry, checkpointer=InMemorySaver(),
                ).invoke(build_initial_state(
                    user_query="图谱统计", conversation_id=f"real-{transport}",
                    tenant_id="tenant-a", thread_id=f"thread-{transport}", run_id=f"run-{transport}",
                ))
                assert response.status.value == "completed", response.diagnostics
                assert response.data["tables"] == direct.data["tables"]
                assert response.data["columns"] == direct.data["columns"]
                assert response.diagnostics["source_info"]["source"] == "neo4j"
                assert response.diagnostics["workflow_engine"] == "langgraph"
                assert response.diagnostics["a2a"]["transport"] == "JSONRPC"
            finally:
                client.close()
    finally:
        mcp_client.close()
