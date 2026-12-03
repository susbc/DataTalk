"""真实 StateGraph → 现有 Agent → MCP Stdio → 领域服务调用链。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver

from core.agents.base import AgentContext
from core.agents.router import RouteResult
from core.agents.service import build_default_agent_service
from core.mcp_tools.client import MCPClient, StdioClientConfig, SyncMCPClient
from core.mcp_tools.metadata_client import MCPMetadataService
from core.workflow.graph import DataTalkWorkflowRunner
from core.workflow.mcp import build_mcp_agent_registry
from core.workflow.state import build_initial_state
from scripts.e2.test_domain_server import TOKEN
from tests.e2.test_e2_2_metadata_graph import FakeMetadata

ROOT = Path(__file__).resolve().parents[2]


class StaticRouter:
    def route(self, user_query, context_snapshot=None, recent_messages=""):
        return RouteResult(
            intent="metadata_qa", confidence=1.0, agent="metadata_qa_agent",
            action="table_schema", parameters={"database_id": "db-1", "table_names": ["orders"]},
        )


def domain_client():
    return MCPClient(
        StdioClientConfig(
            command=sys.executable, args=(str(ROOT / "scripts/e2/test_domain_server.py"),),
            cwd=str(ROOT), env=dict(os.environ),
        ),
        test_token=TOKEN, timeout_seconds=5,
    )


def test_real_langgraph_agent_mcp_metadata_chain_and_rollback(tmp_path):
    audit_path = tmp_path / "mcp-audit.jsonl"
    client = SyncMCPClient(MCPClient(
        StdioClientConfig(
            command=sys.executable, args=(str(ROOT / "scripts/e2/test_domain_server.py"),),
            cwd=str(ROOT), env={**os.environ, "E2_AUDIT_PATH": str(audit_path)},
        ), test_token=TOKEN, timeout_seconds=5,
    ))
    try:
        direct_service = FakeMetadata()
        context = AgentContext(llm=None, metadata_service=direct_service)
        legacy = build_default_agent_service(context)
        registry = build_mcp_agent_registry(context, legacy.orchestrator.registry, client)
        assert registry.get("metadata_qa_agent") is not legacy.orchestrator.registry.get("metadata_qa_agent")
        assert registry.get("fallback_agent") is legacy.orchestrator.registry.get("fallback_agent")
        assert isinstance(registry.get("metadata_qa_agent").context.metadata_service, MCPMetadataService)

        runner = DataTalkWorkflowRunner(
            router=StaticRouter(), registry=registry, checkpointer=InMemorySaver(),
        )
        state = build_initial_state(
            user_query="orders 表有哪些字段？", conversation_id="e2-mcp-conversation",
            tenant_id="tenant-e2", thread_id="e2-mcp-thread", run_id="e2-mcp-run",
        )
        response = runner.invoke(state)
        assert response.status.value == "completed", response.to_dict()
        assert response.data["columns"][0]["name"] == "amount"
        assert response.diagnostics["source_info"]["source"] == "neo4j"
        assert response.diagnostics["workflow_engine"] == "langgraph"

        records = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
        assert records[-1]["tool"] == "get_table_schema"
        assert records[-1]["tenant_id"] == "tenant-e2"
        assert records[-1]["user_subject"] == "e2-user"
        assert records[-1]["service_subject"] == "e2-service"
        assert len(records[-1]["trace_id"]) == 32

        # 回滚只切回原注册表，不重写 Agent，也不需要停止领域能力。
        direct_runner = DataTalkWorkflowRunner(
            router=StaticRouter(), registry=legacy.orchestrator.registry,
            checkpointer=InMemorySaver(),
        )
        direct = direct_runner.invoke(build_initial_state(
            user_query="orders 表有哪些字段？", conversation_id="e2-direct",
            tenant_id="tenant-e2", thread_id="e2-direct-thread",
        ))
        assert direct.data["columns"] == response.data["columns"]
        assert direct.status == response.status
    finally:
        client.close()


def test_mcp_error_becomes_existing_agent_safe_response():
    class DeniedClient:
        def call_tool(self, name, arguments):
            return {
                "ok": False, "trace_id": "f" * 32,
                "error": {"code": "PERMISSION_DENIED", "message": "拒绝访问"},
            }
        def close(self):
            pass

    context = AgentContext(llm=None, metadata_service=FakeMetadata())
    legacy = build_default_agent_service(context)
    registry = build_mcp_agent_registry(context, legacy.orchestrator.registry, DeniedClient())
    runner = DataTalkWorkflowRunner(router=StaticRouter(), registry=registry, checkpointer=InMemorySaver())
    response = runner.invoke(build_initial_state(
        user_query="orders 表结构", conversation_id="denied", tenant_id="tenant-e2", thread_id="denied-thread",
    ))
    assert response.status.value == "failed"
    assert response.diagnostics["workflow_engine"] == "langgraph"
    assert "MCPServiceError" in response.error
