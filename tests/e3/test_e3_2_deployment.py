"""E3.2：独立 Metadata QA → A2A → MCP → 原领域服务与 LangGraph 集成。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from core.a2a_agents.client import AsyncMetadataA2AClient, SyncMetadataA2AClient
from core.a2a_agents.deployment import (
    build_mcp_backed_metadata_agent, build_oidc_mcp_server, mcp_streamable_http_application,
)
from core.a2a_agents.registry import RemoteAgentRegistration, RemoteAgentRegistry
from core.a2a_agents.remote_agent import RemoteMetadataQAAgent
from core.a2a_agents.server import AGENT_VERSION, build_metadata_a2a_application
from core.agents.base import AgentContext, AgentInput
from core.agents.metadata_qa import MetadataQAAgent
from core.agents.router import RouteResult
from core.agents.service import build_default_agent_service
from core.mcp_tools.services import DomainServices
from core.workflow.a2a import build_a2a_agent_registry
from core.workflow.graph import DataTalkWorkflowRunner
from core.workflow.state import build_initial_state
from tests.e2.test_e2_2_metadata_graph import FakeMetadata
from tests.e3.helpers import LocalOIDC, running_uvicorn

ROOT = Path(__file__).resolve().parents[2]


class StaticRouter:
    def route(self, user_query, context_snapshot=None, recent_messages=""):
        return RouteResult(
            intent="metadata_qa", confidence=1.0, agent="metadata_qa_agent",
            action="table_schema", parameters={"database_id": "db-1", "table_names": ["orders"]},
        )


def state(run_id: str):
    return build_initial_state(
        user_query="orders 表有哪些字段？", conversation_id=f"conversation-{run_id}",
        tenant_id="tenant-a", thread_id=f"thread-{run_id}", run_id=run_id,
        message_id=f"message-{run_id}",
    )


def test_independent_a2a_mcp_langgraph_chain_and_direct_parity():
    oidc = LocalOIDC()
    domain = FakeMetadata()
    mcp_server = build_oidc_mcp_server(
        DomainServices(metadata_service=domain), oidc.verifier(), host="127.0.0.1", port=0,
    )
    with running_uvicorn(mcp_streamable_http_application(mcp_server)) as (mcp_base, _):
        remote_agent, mcp_client = build_mcp_backed_metadata_agent(f"{mcp_base}/mcp")
        a2a_app = build_metadata_a2a_application(
            remote_agent, base_url="http://127.0.0.1", verifier=oidc.verifier(),
        )
        try:
            with running_uvicorn(a2a_app) as (a2a_base, _):
                a2a_app.state.agent_card.supported_interfaces[0].url = f"{a2a_base}/rpc"
                discovery = RemoteAgentRegistry({
                    "metadata_qa_agent": RemoteAgentRegistration(
                        "metadata_qa_agent", a2a_base, AGENT_VERSION,
                    )
                })
                a2a_client = SyncMetadataA2AClient(AsyncMetadataA2AClient(
                    discovery, lambda task, run: oidc.issue(task, run), recovery_timeout_seconds=2,
                ))
                try:
                    direct_context = AgentContext(metadata_service=FakeMetadata())
                    legacy = build_default_agent_service(direct_context)
                    remote_registry = build_a2a_agent_registry(
                        direct_context, legacy.orchestrator.registry, a2a_client,
                    )
                    remote = DataTalkWorkflowRunner(
                        router=StaticRouter(), registry=remote_registry, checkpointer=InMemorySaver(),
                    ).invoke(state("remote"))
                    direct = DataTalkWorkflowRunner(
                        router=StaticRouter(), registry=legacy.orchestrator.registry,
                        checkpointer=InMemorySaver(),
                    ).invoke(state("direct"))
                    assert remote.status == direct.status
                    assert remote.status.value == "completed"
                    assert remote.content == direct.content
                    assert remote.data == direct.data
                    assert [(a.type, a.data) for a in remote.artifacts] == [
                        (a.type, a.data) for a in direct.artifacts
                    ]
                    assert remote.diagnostics["workflow_engine"] == "langgraph"
                    assert remote.diagnostics["a2a"]["agent_version"] == AGENT_VERSION
                    assert remote.diagnostics["run_id"] == "remote"
                    assert domain.calls == [("get_table_schema", "db-1", "orders")]
                    # Registry 仅发现；业务流量由 Client 直接发往 A2A Endpoint。
                    assert not hasattr(discovery, "send") and not hasattr(discovery, "invoke")
                finally:
                    a2a_client.close()
        finally:
            mcp_client.close()


def test_remote_failure_isolated_and_fallback_requires_explicit_opt_in():
    class BrokenClient:
        def execute(self, *_args, **_kwargs):
            raise ConnectionError("independent service unavailable")

    request = AgentInput(
        user_query="orders 表有哪些字段？", conversation_id="c", message_id="m",
        intent="metadata_qa", parameters={
            "action": "table_schema", "database_id": "db-1", "table_names": ["orders"],
        }, context={"_workflow": {"run_id": "run", "thread_id": "thread"}},
    )
    context = AgentContext(metadata_service=FakeMetadata())
    closed = RemoteMetadataQAAgent(context, BrokenClient()).execute(request)
    assert closed.status.value == "failed"
    assert closed.error == "A2A_REMOTE_METADATA_UNAVAILABLE"
    assert closed.diagnostics["fallback_used"] is False

    fallback = RemoteMetadataQAAgent(context, BrokenClient(), fallback_enabled=True).execute(request)
    assert fallback.status.value == "completed"
    assert fallback.diagnostics["a2a_fallback"]["used"] is True
    assert fallback.diagnostics["a2a_fallback"]["remote_error_type"] == "ConnectionError"


def test_independent_server_stops_and_default_legacy_does_not_import_a2a():
    oidc = LocalOIDC()
    app = build_metadata_a2a_application(
        MetadataQAAgent(AgentContext(metadata_service=FakeMetadata())),
        base_url="http://127.0.0.1", verifier=oidc.verifier(),
    )
    with running_uvicorn(app) as (base_url, _):
        assert httpx.get(f"{base_url}/health").json()["status"] == "ok"
    with pytest.raises(httpx.HTTPError):
        httpx.get(f"{base_url}/health", timeout=0.2)

    code = """
import builtins
real_import = builtins.__import__
def guarded(name, *args, **kwargs):
    if name.startswith(('langgraph', 'a2a')):
        raise AssertionError('默认 Legacy 不得导入 LangGraph 或 A2A SDK')
    return real_import(name, *args, **kwargs)
builtins.__import__ = guarded
from core.agents.base import AgentContext
from core.workflow.factory import build_feature_flagged_agent_service
service = build_feature_flagged_agent_service(AgentContext(llm=None), environ={})
assert service.orchestrator.registry.get('metadata_qa_agent') is not None
print('legacy-default-ok')
"""
    completed = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "legacy-default-ok"


def test_independent_entrypoints_compile():
    for path in (
        ROOT / "scripts/e3/metadata_agent_server.py",
        ROOT / "scripts/e3/mcp_server.py",
    ):
        subprocess.run([sys.executable, "-m", "py_compile", str(path)], check=True, timeout=30)
