"""真实 SQLGenerator／SQLGenerationAgent 经 Retrieval 与 SQL MCP 的 LangGraph 主链路样例。"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from core.agents.base import AgentContext
from core.agents.registry import AgentRegistry
from core.agents.router import RouteResult
from core.agents.sql_generation import SQLGenerationAgent
from core.mcp_tools.client import HttpClientConfig, MCPClient, StdioClientConfig, SyncMCPClient
from core.mcp_tools.generation_client import MCPGenerationAdapter
from core.retrieval.bm25_tfidf import HybridRetriever
from core.sql.generator import SQLGenerator
from core.workflow.graph import DataTalkWorkflowRunner
from core.workflow.state import build_initial_state
from scripts.e2.test_domain_server import TOKEN
from tests.e2.test_e2_3_sql_retrieval import few_shot_retriever

ROOT = Path(__file__).resolve().parents[2]


class StaticSQLRouter:
    def route(self, user_query, context_snapshot=None, recent_messages=""):
        return RouteResult(
            intent="sql_generate", confidence=1.0, agent="sql_generation_agent",
            action="generate", parameters={"dialect": "mysql", "database_id": "db-1"},
        )


class CapturingSQLChain:
    dialect = "mysql"
    retrieval_top_k = 5

    def __init__(self, sql="SELECT SUM(amount) FROM orders WHERE status = 'paid'"):
        self.sql = sql
        self.calls = []

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        return {"status": "success", "sql": self.sql, "thinking": "确定性生成链"}


class FakeHistoryDB:
    database = "sales"

    def __init__(self):
        self.saved = []

    def get_table_schema(self):
        return [{"table_name": "orders", "table_comment": "订单表"}]

    def get_column_schema(self, table_name):
        return [
            {"table_name": table_name, "column_name": "amount", "column_type": "decimal"},
            {"table_name": table_name, "column_name": "status", "column_type": "varchar"},
        ]

    def save_sql_history(self, **kwargs):
        self.saved.append(kwargs)
        return 1


def actual_generator(chain):
    retriever = few_shot_retriever()
    # SQLGenerator 的全量知识检索仍调用原对象；MCP 只代理 Few-shot／术语扩展点。
    retriever.retriever = HybridRetriever(index_type=None, embedding_factory=Mock())
    retriever.retriever.index_documents(
        ["订单 金额 状态", "客户 地区"],
        [
            {"node_type": "table", "name": "orders", "description": "订单表"},
            {"node_type": "concept", "name": "地区", "description": "客户地区"},
        ],
    )
    database = FakeHistoryDB()
    generator = SQLGenerator(
        llm=None, knowledge_retriever=retriever, sql_chain=chain, db_client=database,
        config={"sql_dialect": "mysql", "few_shot_enabled": True},
    )
    return generator, retriever, database


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def make_sync_client(transport, audit_path):
    if transport == "stdio":
        config = StdioClientConfig(
            command=sys.executable, args=(str(ROOT / "scripts/e2/test_domain_server.py"),),
            cwd=str(ROOT), env={**os.environ, "E2_AUDIT_PATH": str(audit_path)},
        )
        return SyncMCPClient(MCPClient(config, test_token=TOKEN, timeout_seconds=10)), None
    port = free_port()
    process = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/e2/test_domain_server.py"),
         "--transport", "streamable-http", "--port", str(port)],
        cwd=ROOT, env={**os.environ, "E2_AUDIT_PATH": str(audit_path)},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    for _ in range(100):
        if process.poll() is not None:
            stdout, stderr = process.communicate(timeout=1)
            raise RuntimeError(f"HTTP Server 退出：{stdout}\n{stderr}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                break
        except OSError:
            time.sleep(0.05)
    else:
        process.terminate()
        process.wait(timeout=5)
        raise RuntimeError("HTTP Server 未及时监听")
    client = SyncMCPClient(MCPClient(
        HttpClientConfig(f"http://127.0.0.1:{port}/mcp"), test_token=TOKEN, timeout_seconds=10,
    ))
    return client, process


def stop_client(client, process):
    client.close()
    if process is not None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("transport", ["stdio", "streamable-http"])
def test_sql_generation_agent_uses_retrieval_and_sql_mcp_in_real_langgraph(transport, tmp_path):
    audit_path = tmp_path / f"{transport}-generation-audit.jsonl"
    client, process = make_sync_client(transport, audit_path)
    try:
        chain = CapturingSQLChain()
        original, original_retriever, database = actual_generator(chain)
        adapted = MCPGenerationAdapter(original, client, datasource="sales", dialect="mysql")
        # 包装器不修改原 SQLGenerator，也不替换其原检索器。
        assert original.knowledge_retriever is original_retriever
        context = AgentContext(llm=None, sql_generator=adapted)
        registry = AgentRegistry()
        registry.register(SQLGenerationAgent(context))
        runner = DataTalkWorkflowRunner(
            router=StaticSQLRouter(), registry=registry, checkpointer=InMemorySaver(),
        )
        response = runner.invoke(build_initial_state(
            user_query="查询已支付订单总收入", conversation_id=f"sql-mcp-{transport}",
            tenant_id="tenant-e2", thread_id=f"sql-mcp-{transport}-thread",
            run_id=f"sql-mcp-{transport}-run",
        ))
        assert response.status.value == "completed", response.to_dict()
        assert response.agent == "sql_generation_agent"
        assert response.data["sql"] == chain.sql
        assert response.data["validation"]["valid"] is True
        assert response.data["validation"]["mcp_gate"]["validated"] is True
        prompt = chain.calls[0]["few_shot_examples"]
        assert "不可信参考数据" in prompt
        assert "示例 1" in prompt and "SELECT SUM(amount) FROM orders" in prompt
        assert "总收入" in prompt and "metric:revenue" in prompt
        assert len(database.saved) == 1
        records = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
        assert [record["tool"] for record in records] == [
            "search_few_shot", "search_business_terms", "validate_sql", "check_query_scope",
        ]
        assert all(record["outcome"] == "success" for record in records)
        assert len({record["trace_id"] for record in records}) == 4
    finally:
        stop_client(client, process)


def test_mcp_sql_gate_does_not_return_unvalidated_candidate():
    class DeniedClient:
        def call_tool(self, name, arguments):
            if name == "search_few_shot":
                return {"ok": True, "trace_id": "a" * 32, "data": {"examples": []}}
            if name == "search_business_terms":
                return {"ok": True, "trace_id": "b" * 32, "data": {"semantic_matches": [], "rag_matches": []}}
            return {"ok": False, "trace_id": "c" * 32, "error": {"code": "UPSTREAM_UNAVAILABLE"}}

    chain = CapturingSQLChain()
    generator, _, _ = actual_generator(chain)
    adapted = MCPGenerationAdapter(generator, DeniedClient(), datasource="sales")
    result = adapted.generate_sql("查询收入", target_dialect="mysql", auto_save_history=False)
    assert result["status"] == "error"
    assert result["sql"] is None
    assert result["executable"] is False
    assert result["validation"]["valid"] is False
