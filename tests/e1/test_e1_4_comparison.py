"""E1.4 Legacy 与 LangGraph 隔离对照：业务响应、Artifacts、错误和会话状态。"""
from __future__ import annotations

import json
import os
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from core.agents.base import AgentContext
from core.agents.dialect_converter import DialectConversionAgent
from core.agents.fallback import FallbackAgent
from core.agents.metadata_qa import MetadataQAAgent
from core.agents.orchestrator import Orchestrator
from core.agents.registry import AgentRegistry
from core.agents.response import AgentResponse
from core.agents.router import RouteResult, RouterAgent
from core.agents.service import DataTalkAgentService
from core.agents.sql_generation import SQLGenerationAgent
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.conversation.context_manager import ConversationContextManager
from core.metadata.service import MetadataService
from core.workflow.service import LangGraphAgentService
from tests.e1.test_e1_2 import FakeNeo4jClient, StaticRouter

ROOT = Path(__file__).resolve().parents[2]
DYNAMIC_DIAGNOSTIC_KEYS = {
    "agent_latency_ms", "orchestrator_latency_ms", "workflow_engine", "thread_id", "run_id",
    "route", "agent_calls",
}
# Legacy 现有 all_artifacts 与 Artifact.data 存在循环别名；顶层 Artifacts 仍完整比较。
CYCLIC_AGGREGATE_KEYS = {"all_artifacts"}


def strip_cyclic_aggregates(value):
    if isinstance(value, dict):
        return {
            key: strip_cyclic_aggregates(item) for key, item in value.items()
            if key not in CYCLIC_AGGREGATE_KEYS
        }
    if isinstance(value, list):
        return [strip_cyclic_aggregates(item) for item in value]
    return value


def build_components(engine: str, *, directory: Path, saver, route: RouteResult | None):
    manager = ConversationContextManager(str(directory / f"{engine}.db"))
    generator = Mock()
    generator.generate_sql.return_value = {
        "sql": "SELECT COUNT(*) FROM orders", "status": "success",
        "validation": {"valid": True}, "allowed_tables": ["orders"], "history_id": 1,
    }
    generator.sql_chain.dialect = "mysql"
    neo4j = FakeNeo4jClient()
    context = AgentContext(
        llm=None, neo4j_client=neo4j, metadata_service=MetadataService(neo4j_client=neo4j),
        sql_generator=generator, context_manager=manager,
    )
    registry = AgentRegistry()
    for agent in (
        MetadataQAAgent(context), SQLGenerationAgent(context), SQLOptimizationAgent(context),
        DialectConversionAgent(context), FallbackAgent(context),
    ):
        registry.register(agent)
    router = StaticRouter(deepcopy(route)) if route is not None else RouterAgent(llm=None)
    if engine == "legacy":
        service = DataTalkAgentService(
            router=router, orchestrator=Orchestrator(registry=registry, context=context),
            context_manager=manager,
        )
    else:
        service = LangGraphAgentService(
            router=router, registry=registry, checkpointer=saver, context_manager=manager,
        )
    return service, manager, generator


def remove_dynamic_diagnostics(value):
    if isinstance(value, dict):
        return {
            key: remove_dynamic_diagnostics(item) for key, item in value.items()
            if key not in DYNAMIC_DIAGNOSTIC_KEYS
        }
    if isinstance(value, list):
        return [remove_dynamic_diagnostics(item) for item in value]
    return value


def normalize_source_observation_time(value):
    if isinstance(value, dict):
        is_source_info = "source" in value and "is_complete" in value
        return {
            key: normalize_source_observation_time(item) for key, item in value.items()
            if not (is_source_info and key == "updated_at")
        }
    if isinstance(value, list):
        return [normalize_source_observation_time(item) for item in value]
    return value


def canonical_response(response: AgentResponse) -> dict:
    payload = normalize_source_observation_time(strip_cyclic_aggregates(response.to_dict()))
    payload.pop("conversation_id", None)  # 两个引擎使用隔离会话，其余字段必须一致。
    payload["diagnostics"] = remove_dynamic_diagnostics(payload.get("diagnostics") or {})
    return json.loads(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))


def canonical_context(manager, conversation_id: str) -> dict:
    payload = manager.get_context(conversation_id).to_dict()
    payload.pop("conversation_id", None)
    payload.pop("updated_at", None)
    return json.loads(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))


def sql_values(payload: dict) -> list[str]:
    values = []
    if payload.get("data", {}).get("sql"):
        values.append(payload["data"]["sql"])
    for artifact in payload.get("artifacts") or []:
        sql = (artifact.get("data") or {}).get("sql")
        if sql:
            values.append(sql)
    return values


@pytest.fixture(scope="module")
def comparison_saver():
    if not os.environ.get("E1_POSTGRESQL_DSN"):
        pytest.skip("需要真实 E1 PostgreSQL DSN")
    from langgraph.checkpoint.postgres import PostgresSaver

    dsn = os.environ["E1_POSTGRESQL_DSN"]
    schema = f"e1_compare_{uuid.uuid4().hex[:10]}"
    conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
        saver = PostgresSaver(conn)
        saver.setup()
        yield saver
    finally:
        if not conn.closed:
            conn.close()
        cleanup = psycopg.connect(dsn, autocommit=True)
        try:
            cleanup.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        finally:
            cleanup.close()


def test_legacy_langgraph_business_comparison(comparison_saver, tmp_path):
    scenarios = [
        {"name": "metadata_qa", "query": "当前数据库有多少张表？"},
        {"name": "sql_generation", "query": "查询最近 7 天订单数量"},
        {"name": "sql_optimization", "query": "帮我优化这段 SQL：SELECT * FROM users"},
        {"name": "dialect_conversion", "query": "把这段 Hive SQL 转换成 MySQL：SELECT id FROM users"},
        {"name": "fallback", "query": "你好", "route": RouteResult(intent="general_chat", confidence=0.95, agent="fallback_agent")},
        {"name": "clarification", "query": "帮我查一下", "route": RouteResult.clarify("请明确要查询的表和字段。")},
        {"name": "missing_agent_error", "query": "触发错误", "route": RouteResult(intent="unknown_intent", confidence=0.95, agent="missing_agent")},
        {"name": "sequential_subtasks", "query": "生成并转换", "route": RouteResult(
            intent="sql_generate", confidence=0.98, agent="sql_generation_agent",
            sub_tasks=[
                {"intent": "sql_generate", "agent": "sql_generation_agent", "parameters": {"query_requirement": "查询订单数量"}},
                {"intent": "sql_convert", "agent": "dialect_conversion_agent", "parameters": {"source_dialect": "mysql", "target_dialect": "postgresql"}},
            ],
        )},
    ]
    results = []
    for index, scenario in enumerate(scenarios):
        case_dir = tmp_path / f"{index}-{scenario['name']}"
        case_dir.mkdir()
        legacy, legacy_manager, legacy_generator = build_components(
            "legacy", directory=case_dir, saver=comparison_saver, route=scenario.get("route")
        )
        langgraph, langgraph_manager, langgraph_generator = build_components(
            "langgraph", directory=case_dir, saver=comparison_saver, route=scenario.get("route")
        )
        message_id = f"message-{scenario['name']}"
        legacy_conversation = f"legacy-{scenario['name']}-{uuid.uuid4().hex}"
        langgraph_conversation = f"langgraph-{scenario['name']}-{uuid.uuid4().hex}"
        legacy_response = legacy.handle_message(
            user_query=scenario["query"], conversation_id=legacy_conversation, message_id=message_id,
            session_id="comparison-session", conversation_context="隔离对照上下文",
        )
        langgraph_response = langgraph.handle_message(
            user_query=scenario["query"], conversation_id=langgraph_conversation, message_id=message_id,
            session_id="comparison-session", conversation_context="隔离对照上下文", tenant_id="tenant-comparison",
        )
        legacy_payload = canonical_response(legacy_response)
        langgraph_payload = canonical_response(langgraph_response)
        legacy_context = canonical_context(legacy_manager, legacy_conversation)
        langgraph_context = canonical_context(langgraph_manager, langgraph_conversation)
        result = {
            "scenario": scenario["name"], "response_equal": legacy_payload == langgraph_payload,
            "intent_equal": legacy_response.intent == langgraph_response.intent,
            "sql_equal": sql_values(legacy_payload) == sql_values(langgraph_payload),
            "artifacts_equal": legacy_payload["artifacts"] == langgraph_payload["artifacts"],
            "error_equal": legacy_payload["error"] == langgraph_payload["error"],
            "context_equal": legacy_context == langgraph_context,
            "legacy_response": legacy_payload, "langgraph_response": langgraph_payload,
            "legacy_context": legacy_context, "langgraph_context": langgraph_context,
        }
        result["passed"] = all(result[key] for key in (
            "response_equal", "intent_equal", "sql_equal", "artifacts_equal", "error_equal", "context_equal",
        ))
        results.append(result)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "isolation": "每个引擎使用独立会话 ID、SQLite ContextManager 和 Agent 实例；未执行生产双写",
        "comparison_projection": "排除 Legacy 循环别名 all_artifacts、独立执行的 source_info.updated_at 及列出的编排诊断；顶层 Artifacts、SQL、completed_tasks、错误与上下文仍逐项比较",
        "ignored_diagnostics": sorted(DYNAMIC_DIAGNOSTIC_KEYS),
        "scenario_count": len(results), "passed": all(item["passed"] for item in results),
        "results": results,
    }
    output = ROOT / "docs/e1/legacy-langgraph-comparison.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    mismatches = [item["scenario"] for item in results if not item["passed"]]
    assert not mismatches, f"Legacy／LangGraph 对照不一致：{mismatches}；详见 {output}"
