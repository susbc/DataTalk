"""跨轮输入、调用预算和多任务中断的离线回归。"""
import json
from unittest.mock import Mock

import pytest

from core.agents.base import AgentContext, AgentInput
from core.agents.dialect_converter import DialectConversionAgent
from core.agents.response import AgentResponse, AgentStatus
from core.agents.router import RouteResult, RouterAgent, RouterConfig
from core.agents.service import build_default_agent_service
from core.agents.sql_generation import SQLGenerationAgent
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.utils import deadline


OLD = "SELECT 1 AS old_col"
NEW = "SELECT 'AbC' AS new_col"


@pytest.mark.parametrize("use_model", [False, True])
@pytest.mark.parametrize(
    "src,dst,normalized",
    [
        ("MySQL", "Hive", ("mysql", "hive")),
        ("Hive", "MySQL", ("hive", "mysql")),
        ("Postgres", "Spark SQL", ("postgresql", "sparksql")),
    ],
)
def test_conversion_uses_direction_and_exact_inline_sql(src, dst, normalized, use_model):
    llm = Mock() if use_model else None
    if llm:
        llm.invoke.return_value.content = json.dumps({
            "intent": "sql_convert", "agent": "dialect_conversion_agent",
            "action": "convert_dialect", "confidence": 0.96, "parameters": {},
        })
    statement = "SELECT 'SQLite' AS dbName FROM Oracle"
    route = RouterAgent(llm).route(
        f"把 {statement} 从 {src} 转换为 {dst}",
        context_snapshot={"current_task": {"sql": OLD, "dialect": "sqlite"}},
    )
    assert route.intent == "sql_convert"
    assert route.diagnostics["route_source"] == ("llm" if use_model else "rule_fallback")
    assert (route.parameters["source_dialect"], route.parameters["target_dialect"]) == normalized
    assert route.parameters["sql"] == statement
    assert route.context_reference["inherited_sql"] is False


@pytest.mark.parametrize(
    "agent_cls,request_text,field",
    [
        (DialectConversionAgent, "把 MySQL SQL 转为 PostgreSQL", "source_sql"),
        (SQLOptimizationAgent, "优化下面的 SQL", "original_sql"),
    ],
)
def test_agent_uses_pasted_sql_over_stale_parameters_and_history(agent_cls, request_text, field):
    request = AgentInput(
        user_query=f"{request_text}：```sql\n{NEW}\n```",
        intent=agent_cls.supported_intents[0], conversation_id="c", message_id="m",
        parameters={"sql": OLD, "source_dialect": "mysql", "target_dialect": "postgresql"},
        context={"target_database_id": "demo", "current_task": {"sql": OLD}},
    )
    agent = agent_cls(AgentContext())
    result = agent.execute(request)
    assert result.status == AgentStatus.COMPLETED
    assert result.data[field] == NEW

    request.user_query += f"\n```sql\n{OLD}\n```"
    assert agent.execute(request).status == AgentStatus.WAITING_FOR_INPUT


@pytest.mark.parametrize("database_id,upstream_sql", [
    ("0", NEW), (False, NEW), (0, OLD),
])
def test_optimizer_does_not_reuse_unrelated_authorization(database_id, upstream_sql):
    model = Mock()
    model.invoke.return_value.content = json.dumps({"optimized_sql": NEW.replace(" AS ", "\nAS ")})
    request = AgentInput(
        user_query=f"优化 {NEW}", intent="sql_optimize", conversation_id="c", message_id="m",
        context={"target_database_id": 0},
        upstream_artifacts=[{"type": "sql", "data": {
            "sql": upstream_sql, "database_id": database_id, "history_id": 7,
            "allowed_tables": ["private"], "allowed_schemas": ["other"],
        }}],
    )
    response = SQLOptimizationAgent(AgentContext(llm=model)).execute(request)
    result = next(a.data for a in response.artifacts if a.type == "sql")
    assert result["database_id"] == 0
    assert {"history_id", "allowed_tables", "allowed_schemas"}.isdisjoint(result)


@pytest.mark.parametrize("explicit", [False, True])
def test_incremental_request_keeps_the_right_sql_when_model_omits_context(explicit):
    model = Mock()
    model.invoke.return_value.content = json.dumps({
        "intent": "sql_generate", "agent": "sql_generation_agent",
        "action": "generate_sql", "confidence": 0.95,
        "parameters": {"sql": OLD} if explicit else {},
    })
    query = "再增加一个过滤条件，只看已完成的订单"
    if explicit:
        query += f"\n```sql\n{NEW}\n```"
    task = {"sql": OLD, "intent": "sql_generate"}
    route = RouterAgent(model).route(query, context_snapshot={"current_task": task})
    assert route.intent == "sql_generate"
    assert route.context_reference["inherited_sql"] is not explicit
    request = AgentInput(
        user_query=query, intent=route.intent, conversation_id="c", message_id="m",
        parameters={**route.parameters, "action": route.action},
        context_reference=route.context_reference,
    )
    prompt = SQLGenerationAgent._build_generation_query(request, task)
    assert "只看已完成的订单" in prompt
    assert prompt.count(NEW if explicit else OLD) == 1
    assert (OLD if explicit else NEW) not in prompt


def test_numeric_zero_database_wins_over_route_and_history():
    generator = Mock()
    generator.generate_sql.return_value = {
        "sql": NEW, "status": "success", "validation": {"valid": True},
    }
    result = SQLGenerationAgent(AgentContext(sql_generator=generator)).execute(AgentInput(
        user_query="查询订单", intent="sql_generate", conversation_id="c", message_id="m",
        parameters={"database_connection": "other", "source_dialect": "sqlite"},
        context={"target_database_id": 0, "current_task": {"database_connection_id": "previous"}},
    ))
    assert generator.generate_sql.call_args.kwargs["target_database_id"] == 0
    assert result.context_update["task"]["database_connection_id"] == 0
    for query in ("再按城市分组", "查询订单", "users 表的结构", "转换成 Hive"):
        route = RouterAgent().route(query, context_snapshot={"current_task": result.context_update["task"]})
        assert route.context_reference["inherited_database"] is True


@pytest.mark.parametrize("first_task,calls", [
    ({"intent": "metadata_qa", "action": "table_schema"}, 1),
    ({"intent": "clarify", "clarification_question": "请提供表名"}, 0),
    ({"intent": "metadata_qa", "need_clarification": True}, 0),
])
def test_clarification_stops_before_dependent_generation(first_task, calls):
    generator = Mock()
    service = build_default_agent_service(AgentContext(metadata_service=Mock(), sql_generator=generator))
    route = RouteResult(
        intent="sql_generate", confidence=0.9, agent="sql_generation_agent",
        sub_tasks=[first_task, {"intent": "sql_generate"}],
    )
    response = service.orchestrator.execute(
        route, user_query="先确认表结构，再用这张表生成 SQL", conversation_id="c",
        context_snapshot={"target_database_id": "demo", "target_dialect": "sqlite"},
    )
    assert response.status == AgentStatus.WAITING_FOR_INPUT
    assert response.diagnostics["agent_calls"] == calls
    assert not response.diagnostics.get("completed_tasks")
    assert "已按顺序完成" not in response.content
    generator.generate_sql.assert_not_called()


@pytest.mark.parametrize("outer,request_limit,agent_limit", [(2, 9, 9), (9, 2, 9), (9, 9, 2)])
def test_late_last_result_discarded_at_earliest_deadline(monkeypatch, outer, request_limit, agent_limit):
    clock = Mock(return_value=10.0)
    monkeypatch.setattr(deadline, "monotonic", clock)
    service = build_default_agent_service(AgentContext())
    scheduler = service.orchestrator
    scheduler.config.request_timeout_seconds = request_limit
    scheduler.config.agent_timeout_seconds = agent_limit
    agent = scheduler.registry.get("sql_generation_agent")

    def late_result(request):
        assert deadline.current_deadline() == 12.0
        clock.return_value = 12.0
        return AgentResponse(
            conversation_id="c", message_id="m", intent=request.intent, agent=agent.name,
            status=AgentStatus.COMPLETED, data={"sql": NEW},
        )

    monkeypatch.setattr(agent, "execute", late_result)
    with deadline.deadline_after(outer):
        response = scheduler.execute(
            RouteResult("sql_generate", 1, agent.name), user_query="统计", conversation_id="c"
        )
        assert deadline.current_deadline() == 10.0 + outer
    assert deadline.current_deadline() is None
    assert response.status == AgentStatus.FAILED
    assert response.diagnostics["timeout"]
    assert "sql" not in response.data


def test_router_timeout_does_not_retry_model():
    model = Mock()
    model.invoke.side_effect = TimeoutError()
    route = RouterAgent(model, RouterConfig(max_retries=3)).route("把 MySQL SQL 转为 Hive")
    assert route.diagnostics["llm_error"] == "TimeoutError"
    assert route.parameters["target_dialect"] == "hive"
    model.invoke.assert_called_once()
