"""The chat database selection is authoritative on the Legacy Agent path."""
from __future__ import annotations

import sqlite3
from unittest.mock import Mock

import pytest

from core.agents.base import AgentContext, AgentInput
from core.agents.response import AgentStatus
from core.agents.router import RouteResult
from core.agents.service import build_default_agent_service
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.conversation.context_manager import ConversationContextManager
from core.live_db import DatabaseConfigStore, LiveDbManager
from core.metadata.service import MetadataService


@pytest.fixture
def live_selection(tmp_path):
    path = tmp_path / "fixture.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE Orders (id INTEGER PRIMARY KEY, gross_total DECIMAL NOT NULL)")
        conn.execute("CREATE TABLE Shipment (tracking_code TEXT)")
    connections = DatabaseConfigStore(tmp_path / "connections.json")
    saved = connections.save({"name": "测试订单库", "dialect": "sqlite", "database": str(path)}, tested=True)
    manager = LiveDbManager(environ={}, connection_store=connections)
    neo4j = Mock()
    metadata = MetadataService(neo4j_client=neo4j, live_manager=manager)
    generator = Mock()
    generator.generate_sql.return_value = {"status": "success", "sql": "SELECT id FROM Orders"}
    context = AgentContext(
        context_manager=ConversationContextManager(str(tmp_path / "agent.db")),
        metadata_service=metadata, sql_generator=generator, live_manager=manager,
        conversation_store=Mock(),
    )
    context.conversation_store.get_messages.return_value = []
    try:
        yield f"live:sqlite:{saved['id']}", path, context, neo4j
    finally:
        manager.dispose()


def test_metadata_questions_read_exact_named_connection(live_selection):
    database_id, _, context, neo4j = live_selection
    service = build_default_agent_service(context)

    def ask(query):
        return service.handle_message(user_query=query, conversation_id="one", target_database_id=database_id)

    count = ask("当前数据库有多少张表？")
    assert count.data["count"] == 2
    assert count.diagnostics["source_info"]["source"] == "live_db"

    orders = ask("Orders 表有哪些字段？")
    assert [c["name"] for c in orders.data["columns"]] == ["id", "gross_total"]
    shipment = ask("Shipment 表有哪些字段？")
    assert [c["name"] for c in shipment.data["columns"]] == ["tracking_code"]
    found = ask("哪些表包含 gross_total 字段？")
    assert [(c["table_name"], c["name"]) for c in found.data["columns"]] == [("Orders", "gross_total")]

    graph = ask("Orders 表的血缘关系是什么？")
    assert graph.status == AgentStatus.WAITING_FOR_INPUT
    assert "请切换" in graph.content
    neo4j.execute_query.assert_not_called()


def test_live_binding_overrides_route_and_drops_other_database_context(live_selection):
    database_id, _, context, _ = live_selection
    context.context_manager.update_task("two", sql="SELECT secret FROM foreign_table",
                                        dialect="mysql", database_connection_id="old-db", tables=["foreign_table"])
    context.conversation_store.get_messages.return_value = [
        {"role": "assistant", "sql": "SELECT old_table", "meta": {"database_connection_id": "old-db"}},
        {"role": "user", "content": "查 Orders", "meta": {"database_connection_id": database_id}},
    ]
    service = build_default_agent_service(context)
    service.router.route = Mock(return_value=RouteResult(
        intent="sql_generate", confidence=1, agent="sql_generation_agent",
        parameters={"database_connection": "invented-db", "source_dialect": "oracle"},
    ))
    response = service.handle_message(
        user_query="查询订单", conversation_id="two", conversation_context="旧数据库的事实",
        target_database_id=database_id, target_dialect="hive",
    )
    assert response.status == AgentStatus.COMPLETED
    route_args = service.router.route.call_args.kwargs
    assert route_args["context_snapshot"]["current_task"]["sql"] is None
    assert route_args["context_snapshot"]["recent_tables"] == []
    assert route_args["recent_messages"] == "用户：查 Orders"
    generator_args = context.sql_generator.generate_sql.call_args.kwargs
    assert generator_args["target_database_id"] == database_id
    assert generator_args["target_dialect"] == "sqlite"
    assert generator_args["conversation_context"] == "用户：查 Orders"


def test_unchanged_graph_target_retains_conversation_memory(live_selection):
    _, _, context, _ = live_selection
    context.context_manager.update_task("graph", database_connection_id="graph-db")
    service = build_default_agent_service(context)
    service.router.route = Mock(return_value=RouteResult(
        intent="sql_generate", confidence=1, agent="sql_generation_agent",
    ))
    response = service.handle_message(
        user_query="查询订单", conversation_id="graph", conversation_context="图谱库已确认的统计口径",
        target_database_id="graph-db", target_dialect="mysql",
    )
    assert response.status == AgentStatus.COMPLETED
    assert context.sql_generator.generate_sql.call_args.kwargs["conversation_context"] == "图谱库已确认的统计口径"


def test_optimizer_uses_live_schema_without_graph_even_for_a_cte(live_selection):
    database_id, _, context, neo4j = live_selection
    optimizer = SQLOptimizationAgent(context)
    sql = "WITH visible AS (SELECT gross_total FROM main.Orders) SELECT gross_total FROM visible"
    optimizer._llm_optimize = Mock(return_value={"optimized_sql": sql})
    response = optimizer.execute(AgentInput(
        user_query="优化 SQL", conversation_id="three", message_id="1", intent="sql_optimize",
        parameters={"database_connection": database_id, "source_dialect": "sqlite", "sql": sql},
    ))
    assert response.status == AgentStatus.COMPLETED
    schema = optimizer._llm_optimize.call_args.kwargs["schema_info"]
    assert "表 main.Orders" in schema
    assert "gross_total: DECIMAL" in schema
    assert "PRIMARY KEY" in schema
    assert "表 visible" not in schema
    neo4j.execute_query.assert_not_called()

    rejected = optimizer.execute(AgentInput(
        user_query="优化 SQL", conversation_id="three", message_id="2", intent="sql_optimize",
        parameters={"database_connection": database_id, "source_dialect": "sqlite",
                    "sql": "SELECT gross_total FROM other.Orders"},
    ))
    assert rejected.status == AgentStatus.FAILED
    optimizer._llm_optimize.assert_called_once()


def test_unavailable_named_target_does_not_return_graph_tables(live_selection):
    database_id, path, context, neo4j = live_selection
    path.unlink()
    response = build_default_agent_service(context).handle_message(
        user_query="当前数据库有多少张表？", conversation_id="four", target_database_id=database_id,
    )
    assert response.status == AgentStatus.FAILED
    assert "不可用" in response.error
    assert not context.live_manager.is_legacy_target_configured(database_id)
    neo4j.execute_query.assert_not_called()
