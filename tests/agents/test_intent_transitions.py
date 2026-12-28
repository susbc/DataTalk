"""只用固定路由输出，检查当前输入、任务状态和生成提示之间的一致性。"""
import json
from unittest.mock import Mock

import pytest

from core.agents.base import AgentContext
from core.agents.router import RouterAgent
from core.agents.service import build_default_agent_service


PREVIOUS = "SELECT SUM(amount) FROM orders WHERE status = 'paid'"
CANDIDATE = "SELECT total FROM order_summary"
HISTORY = f"用户：统计已支付订单\n助手：SQL: {PREVIOUS}"


def snapshot():
    return {
        "target_database_id": 0,
        "target_dialect": "sqlite",
        "current_task": {
            "intent": "sql_generate", "sql": PREVIOUS, "discussion_sql": CANDIDATE,
            "database_connection_id": 0, "dialect": "sqlite", "tables": ["orders"],
        },
        "recent_tables": ["old_table", "orders"],
    }


def model_for_generation(**reference):
    model = Mock()
    model.invoke.return_value.content = json.dumps({
        "intent": "sql_generate", "agent": "sql_generation_agent", "confidence": 0.95,
        "action": "generate_sql", "parameters": {}, "context_reference": reference,
    })
    return model


def generate(question, model=None):
    generator = Mock()
    generator.generate_sql.return_value = {
        "sql": "SELECT 1", "status": "success", "validation": {"valid": True},
    }
    manager = Mock()
    manager.get_prompt_context.return_value = snapshot()
    service = build_default_agent_service(AgentContext(
        llm=model, context_manager=manager, sql_generator=generator,
    ))
    result = service.handle_message(
        conversation_id="chat", user_query=question, target_database_id=0,
        target_dialect="sqlite", conversation_context=HISTORY,
    )
    assert result.status.value == "completed"
    generator.generate_sql.assert_called_once()
    return generator.generate_sql.call_args.kwargs


@pytest.mark.parametrize("question", [
    "换个问题，统计用户数，按城市分组",
    "新需求，查询库存最低的前10条",
    "按城市分组统计新增用户数",
    "找出未删除的客户，按姓名排序，只看前 10 条",
    "按地区列出订单量最大的三个城市，再按地区排序",
    "生成 SQL，列出完成的交易，按账户分组",
])
def test_complete_request_drops_old_sql_but_keeps_database(question):
    args = generate(question)
    assert args["user_query"] == question
    assert args["conversation_context"] == ""
    assert args["target_database_id"] == 0
    assert args["target_dialect"] == "sqlite"


@pytest.mark.parametrize("question,new_topic,fresh", [
    ("换个问题，生成 SQL 统计用户数", True, True),
    ("新需求，统计用户数", True, True),
    ("换个问题，调优一下", True, False),
    ("统计用户数，按城市分组", False, True),
    ("再按城市分组", False, False),
    ("Users 有哪些字段", False, False),
])
def test_diagnostics_distinguish_explicit_switch_and_independent_generation(question, new_topic, fresh):
    result = RouterAgent().route(question, snapshot())
    assert result.diagnostics["new_topic"] is new_topic
    assert result.diagnostics["fresh_query"] is fresh


@pytest.mark.parametrize("question", ["换个话题，统计各城市用户数", "统计客户数，按城市分组"])
def test_new_question_is_isolated_even_when_model_returns_stale_sql(question):
    model = model_for_generation(use_history=True, inherited_sql=True)
    payload = json.loads(model.invoke.return_value.content)
    payload.update(action="incremental_modify_sql", parameters={
        "query_requirement": "只看已支付的订单", "sql": PREVIOUS,
    })
    model.invoke.return_value.content = json.dumps(payload)
    state = snapshot()
    route = RouterAgent(model).route(question, state, HISTORY)
    prompt = model.invoke.call_args.args[0][1].content
    assert PREVIOUS not in prompt and CANDIDATE not in prompt and "old_table" not in prompt
    assert state == snapshot()
    assert route.action == "generate_sql"
    assert "sql" not in route.parameters and route.parameters["query_requirement"] == question
    assert route.context_reference["use_history"] is False
    assert route.context_reference["inherited_sql"] is False
    assert generate(question, model)["conversation_context"] == ""


@pytest.mark.parametrize("reference", [{"inherited_sql": False}, {"use_history": False}])
def test_explicit_model_rejection_does_not_get_filled_in_by_rule(reference):
    args = generate("按城市分组", model_for_generation(**reference))
    assert args["user_query"] == "按城市分组"
    assert args["conversation_context"] == ""


@pytest.mark.parametrize("question", [
    "再按城市分组", "只看已完成的订单", "请按金额降序", "去掉时间过滤条件",
    "把上面的查询改为按地区汇总", "再增加一个过滤条件，只看金额最大的前10条",
])
def test_edits_still_use_validated_sql_when_model_omits_history(question):
    args = generate(question, model_for_generation())
    assert PREVIOUS in args["user_query"] and question in args["user_query"]
    assert CANDIDATE not in args["user_query"]


def test_reference_to_table_is_not_a_request_to_modify_sql():
    args = generate("查询这个表有多少条记录")
    assert args["user_query"] == "查询这个表有多少条记录"
    assert args["conversation_context"] == HISTORY


def test_model_only_edit_cannot_promote_a_discussion_candidate_to_a_generation_source():
    model = model_for_generation(use_history=True, inherited_sql=True)
    payload = json.loads(model.invoke.return_value.content)
    payload.update(action="incremental_modify_sql", parameters={"sql": CANDIDATE})
    model.invoke.return_value.content = json.dumps(payload)
    state = snapshot()
    route = RouterAgent(model).route("那上个月呢？", state)
    assert route.parameters["sql"] == PREVIOUS
    state["current_task"]["sql"] = None
    route = RouterAgent(model).route("那上个月呢？", state)
    assert route.need_clarification


@pytest.mark.parametrize("question,table", [
    ("Users 有哪些字段？", "Users"),
    ("查看Users表结构", "Users"),
    ("查看 Users 的字段列表", "Users"),
    ("查看 foo.Bar 表结构", "foo.Bar"),
    ("Users 表的 `id` 是什么类型？", "Users"),
    ("这个表有哪些字段？", "orders"),
])
def test_explicit_table_wins_over_history_and_keeps_case(question, table):
    route = RouterAgent().route(question, snapshot())
    assert route.intent == "metadata_qa"
    assert route.parameters["table_names"] == [table]


@pytest.mark.parametrize("question", [
    "这个表有哪些字段", "它有多少个字段", "Users 和 Roles 有哪些字段", "查询这张表的记录数",
])
def test_multiple_schema_candidates_need_clarification(question):
    state = snapshot()
    state["current_task"]["tables"] = ["orders", "customers"]
    result = RouterAgent().route(question, state)
    assert result.need_clarification
    assert "表名" in result.clarification_question


@pytest.mark.parametrize("question", [
    "生成 SQL，把订单金额转换为美元，按月汇总",
    "生成 SQL 查询转账记录（MySQL）",
    "按月汇总金额，转为美元，生成 MySQL SQL",
    "统计广告点击转换率",
    "统计加载最慢的前 10 个页面",
    "统计近一月接口性能指标",
    "查询慢请求的数量",
    "查询调优任务的完成率",
])
def test_business_metrics_are_not_sql_tools(question):
    for model in (None, model_for_generation()):
        route = RouterAgent(model).route(question, snapshot())
        assert route.intent == "sql_generate"
        assert route.action == "generate_sql"
        assert not route.context_reference["use_history"]


@pytest.mark.parametrize("question", ["调优一下", "请优化上面的 SQL", "分析这条查询的执行计划", "查询太慢了"])
def test_optimizer_prefers_active_discussion_and_falls_back_to_validated_sql(question):
    state = snapshot()
    model = Mock()
    model.invoke.return_value.content = json.dumps({
        "intent": "sql_optimize", "agent": "sql_optimization_agent", "confidence": 0.95,
        "action": "optimize_sql", "parameters": {"sql": PREVIOUS},
    })
    for sql in (CANDIDATE, None):
        state["current_task"]["discussion_sql"] = sql
        route = RouterAgent(model).route(question, state)
        assert route.intent == "sql_optimize"
        assert route.parameters["sql"] == (sql or PREVIOUS)


def test_switching_topic_requires_new_optimizer_input_even_if_model_supplies_old_sql():
    model = Mock()
    model.invoke.return_value.content = json.dumps({
        "intent": "sql_optimize", "agent": "sql_optimization_agent", "confidence": 0.95,
        "action": "optimize_sql", "parameters": {"sql": PREVIOUS},
    })
    route = RouterAgent(model).route("换个话题，帮我调优一下", snapshot())
    assert route.need_clarification and "SQL" in route.clarification_question


def test_sql_literal_is_not_an_optimization_goal_and_new_sql_wins():
    query = "再按地区分组 ```sql\nSELECT region, '运行慢' FROM sales\n```"
    result = RouterAgent().route(query, snapshot())
    assert result.action == "incremental_modify_sql"
    assert result.parameters["sql"] == "SELECT region, '运行慢' FROM sales"
    assert result.context_reference["inherited_sql"] is False

    result = RouterAgent().route("调优 SELECT 42", snapshot())
    assert result.action == "optimize_sql"
    assert result.parameters["sql"] == "SELECT 42"


def test_conversion_with_explicit_dialect_still_uses_verified_sql():
    result = RouterAgent().route("转成 PostgreSQL", snapshot())
    assert result.action == "convert_dialect"
    assert result.parameters["target_dialect"] == "postgresql"
    assert result.parameters["sql"] == PREVIOUS


@pytest.mark.parametrize("question,intent", [
    ("您好！", "general_chat"),
    ("什么是数据库执行计划？", "general_chat"),
    ("介绍一下什么是 SQL 方言", "general_chat"),
    ("帮我查询一下", "clarify"),
    ("帮我把 SQL 转换一下", "clarify"),
    ("你好，统计每个用户的消费额", "sql_generate"),
])
def test_standalone_chat_and_incomplete_instructions(question, intent):
    assert RouterAgent().route(question, snapshot()).intent == intent
