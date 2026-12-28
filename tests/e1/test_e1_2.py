"""E1.2 现有领域 Agent 原样接入 LangGraph 的真实 Checkpoint 测试。"""
from __future__ import annotations

import os
import uuid
from unittest.mock import Mock

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from core.agents.base import AgentContext
from core.agents.dialect_converter import DialectConversionAgent
from core.agents.fallback import FallbackAgent
from core.agents.metadata_qa import MetadataQAAgent
from core.agents.orchestrator import OrchestratorConfig
from core.agents.registry import AgentRegistry
from core.agents.response import AgentStatus
from core.agents.router import RouteResult, RouterAgent
from core.agents.sql_generation import SQLGenerationAgent
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.conversation.context_manager import ConversationContextManager
from core.metadata.service import MetadataService
from core.workflow.graph import DataTalkWorkflowRunner, build_initial_state
from core.workflow.service import LangGraphAgentService


class FakeNeo4jClient:
    def __init__(self):
        self.driver = object()

    def execute_query(self, query, parameters=None, **kwargs):
        if "count(DISTINCT d)" in query:
            return [{"databases": 1, "tables": 3, "columns": 20, "relationships": 2}]
        if "MATCH (d:Database)" in query:
            return [{"id": "db-1", "database_id": "db-1", "name": "测试库", "db_type": "mysql"}]
        if "HAS_TABLE" in query or "CONTAINS" in query:
            return [{"id": "table:db.users", "name": "users", "comment": "用户表"}]
        if "MATCH (t:Table {name:" in query:
            return [{"id": "table:db.users", "name": "users", "comment": "用户表"}]
        if "MATCH (t:Table {id:" in query:
            return [
                {"id": "col-1", "name": "id", "data_type": "bigint", "is_primary_key": True},
                {"id": "col-2", "name": "name", "data_type": "varchar", "is_primary_key": False},
            ]
        return []


class StaticRouter:
    def __init__(self, route):
        self.route_result = route

    def route(self, user_query, context_snapshot=None, recent_messages=""):
        return self.route_result


@pytest.fixture(scope="module")
def postgres_saver():
    if not os.environ.get("E1_POSTGRESQL_DSN"):
        pytest.skip("需要真实 E1 PostgreSQL DSN")
    from langgraph.checkpoint.postgres import PostgresSaver

    dsn = os.environ["E1_POSTGRESQL_DSN"]
    schema = f"e1_agents_{uuid.uuid4().hex[:12]}"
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


@pytest.fixture
def agent_components(tmp_path):
    context_manager = ConversationContextManager(str(tmp_path / "context.db"))
    neo4j_client = FakeNeo4jClient()
    sql_generator = Mock()
    sql_generator.generate_sql.return_value = {
        "sql": "SELECT COUNT(*) FROM orders",
        "status": "success",
        "validation": {"valid": True},
        "allowed_tables": ["orders"],
        "history_id": 1,
    }
    sql_generator.sql_chain.dialect = "mysql"
    context = AgentContext(
        llm=None,
        neo4j_client=neo4j_client,
        metadata_service=MetadataService(neo4j_client=neo4j_client),
        sql_generator=sql_generator,
        context_manager=context_manager,
    )
    registry = AgentRegistry()
    instances = [
        MetadataQAAgent(context), SQLGenerationAgent(context), SQLOptimizationAgent(context),
        DialectConversionAgent(context), FallbackAgent(context),
    ]
    for instance in instances:
        registry.register(instance)
    return registry, context_manager, sql_generator, instances


def make_service(registry, context_manager, saver, router=None):
    return LangGraphAgentService(
        router=router or RouterAgent(llm=None),
        registry=registry,
        checkpointer=saver,
        context_manager=context_manager,
    )


def handle(service, query, conversation):
    return service.handle_message(
        user_query=query, conversation_id=conversation, tenant_id="tenant-e1-2"
    )


def test_existing_metadata_agent_and_real_checkpoint(agent_components, postgres_saver):
    registry, manager, _, instances = agent_components
    response = handle(make_service(registry, manager, postgres_saver), "当前数据库有多少张表？", "meta")
    assert response.status.value == "completed"
    assert response.agent == "metadata_qa_agent"
    assert response.diagnostics["source_info"]["source"] == "neo4j"
    assert isinstance(instances[0], MetadataQAAgent)


def test_existing_sql_generator_agent(agent_components, postgres_saver):
    registry, manager, generator, instances = agent_components
    response = handle(make_service(registry, manager, postgres_saver), "查询最近 7 天订单数量", "sql")
    assert response.agent == "sql_generation_agent"
    assert response.artifacts[0].data["sql"] == "SELECT COUNT(*) FROM orders"
    generator.generate_sql.assert_called_once()
    assert isinstance(instances[1], SQLGenerationAgent)


def test_existing_optimization_and_conversion_agents(agent_components, postgres_saver):
    registry, manager, _, instances = agent_components
    service = make_service(registry, manager, postgres_saver)
    optimized = handle(service, "帮我优化这段 SQL：SELECT * FROM users", "opt")
    converted = handle(service, "把这段 Hive SQL 转换成 MySQL：SELECT id FROM users", "convert")
    assert optimized.agent == "sql_optimization_agent"
    assert optimized.artifacts[0].type == "optimization_report"
    assert converted.agent == "dialect_conversion_agent"
    assert converted.data["target_dialect"] == "mysql"
    assert isinstance(instances[2], SQLOptimizationAgent)
    assert isinstance(instances[3], DialectConversionAgent)


def test_existing_fallback_agent(agent_components, postgres_saver):
    registry, manager, _, instances = agent_components
    route = RouteResult(intent="general_chat", confidence=0.95, agent="fallback_agent")
    service = make_service(registry, manager, postgres_saver, StaticRouter(route))
    response = handle(service, "你好", "fallback")
    assert response.status.value == "completed"
    assert response.agent == "fallback_agent"
    assert isinstance(instances[4], FallbackAgent)


def test_multiturn_context_and_stale_response_reset(agent_components, postgres_saver):
    registry, manager, _, _ = agent_components
    service = make_service(registry, manager, postgres_saver)
    first = handle(service, "users 表的结构是什么？", "multi-turn")
    second = handle(service, "它有多少个字段？", "multi-turn")
    assert first.agent == "metadata_qa_agent"
    assert second.agent == "metadata_qa_agent"
    assert second.message_id != first.message_id
    assert second.diagnostics["run_id"] != first.diagnostics["run_id"]
    assert "users" in manager.get_context("multi-turn").recent_tables


def test_sequential_subtasks_pass_artifacts_without_legacy_orchestrator(agent_components, postgres_saver):
    registry, manager, generator, _ = agent_components
    route = RouteResult(
        intent="sql_generate", confidence=0.98, agent="sql_generation_agent",
        sub_tasks=[
            {"intent": "sql_generate", "agent": "sql_generation_agent", "parameters": {"query_requirement": "查询订单数量"}},
            {"intent": "sql_convert", "agent": "dialect_conversion_agent", "parameters": {"source_dialect": "mysql", "target_dialect": "postgresql"}},
        ],
    )
    service = make_service(registry, manager, postgres_saver, StaticRouter(route))
    response = handle(service, "生成并转换", "subtasks")
    assert response.status.value == "completed"
    assert response.diagnostics["agent_calls"] == 2
    assert len(response.data["completed_tasks"]) == 2
    assert response.data["target_dialect"] == "postgresql"
    generator.generate_sql.assert_called_once()


@pytest.mark.parametrize("request_limit,expected_status,calls", [
    (30, AgentStatus.WAITING_FOR_INPUT, 1),
    (0, AgentStatus.FAILED, 0),
])
def test_graph_stops_on_clarification_or_timeout(agent_components, request_limit, expected_status, calls):
    registry, _, generator, _ = agent_components
    route = RouteResult(
        intent="sql_generate", confidence=0.98, agent="sql_generation_agent",
        sub_tasks=[
            {"intent": "metadata_qa", "action": "table_schema"},
            {"intent": "sql_generate"},
        ],
    )
    runner = DataTalkWorkflowRunner(
        router=StaticRouter(route), registry=registry, checkpointer=None,
        limits=OrchestratorConfig(request_timeout_seconds=request_limit),
    )
    response = runner.invoke(build_initial_state(
        user_query="先确认表结构，再生成 SQL", conversation_id="c", tenant_id="t", thread_id="th",
    ))
    assert response.status == expected_status
    assert response.diagnostics["agent_calls"] == calls
    assert "已按顺序完成" not in response.content
    generator.generate_sql.assert_not_called()


def test_missing_verified_tenant_fails_closed(agent_components, postgres_saver):
    registry, manager, _, _ = agent_components
    service = make_service(registry, manager, postgres_saver)
    with pytest.raises(ValueError, match="tenant_id"):
        service.handle_message(user_query="有多少张表", conversation_id="no-tenant")
