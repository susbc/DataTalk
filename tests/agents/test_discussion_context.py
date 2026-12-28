"""跨轮次调优、澄清和话题边界。"""
import json
from unittest.mock import Mock

import pytest

from core.agents.base import AgentContext
from core.agents.response import AgentStatus
from core.agents.service import build_default_agent_service
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.conversation.context_manager import ConversationContextManager

VERIFIED = "SELECT id FROM users"
DISCUSSION = "SELECT amount FROM orders"


@pytest.fixture
def service():
    context = ConversationContextManager(":memory:")
    generator = Mock()
    generator.generate_sql.return_value = {
        "sql": "SELECT id FROM customers", "status": "success", "validation": {"valid": True},
    }
    try:
        yield build_default_agent_service(AgentContext(context_manager=context, sql_generator=generator))
    finally:
        context.close()


def ask(service, text, db=0):
    return service.handle_message(
        user_query=text, conversation_id="c", target_database_id=db, target_dialect="sqlite",
    )


def test_report_only_optimization_does_not_overwrite_or_promote_sql(service):
    manager = service.context_manager
    manager.update_task("c", database_connection_id=0, sql=VERIFIED, tables=["users"])
    for query in (f"帮我调优 {DISCUSSION}", "再优化一下刚才这条 SQL"):
        answer = ask(service, query)
        assert answer.data["original_sql"] == DISCUSSION
        assert not answer.data["execution_candidate"]
        context = manager.get_context("c")
        assert context.task.sql == VERIFIED
        assert context.task.discussion_sql == DISCUSSION
        assert context.recent_sqls == [VERIFIED]
    ask(service, "查询客户编号")
    assert manager.restore_task("c").discussion_sql is None
    assert ask(service, "再调优一下").data["original_sql"] == "SELECT id FROM customers"


@pytest.mark.parametrize("query,db", [("换个问题，调优一下", 0), ("帮我优化一下", 1)])
def test_switch_asks_for_new_sql_and_consumes_only_the_next_sql(service, query, db):
    manager = service.context_manager
    manager.update_task("c", database_connection_id=0, sql=VERIFIED, tables=["users"])
    ask(service, f"调优 {DISCUSSION}")
    assert ask(service, query, db).status == AgentStatus.WAITING_FOR_INPUT
    context = manager.get_context("c")
    assert context.task.database_connection_id == db
    assert not context.task.sql and not context.task.discussion_sql
    assert not context.recent_tables and not context.recent_sqls
    assert context.task.pending_parameters == {"slot": "optimize_sql"}
    assert ask(service, "SELECT 7", db).data["original_sql"] == "SELECT 7"
    assert not manager.restore_task("c").pending_parameters


def test_table_name_reply_completes_schema_lookup_and_preserves_case(service):
    service.context_manager.update_task("c", database_connection_id=0, tables=["a", "b"])
    metadata = service.orchestrator.context.metadata_service = Mock()
    metadata.get_table_schema.return_value.data = None
    assert ask(service, "这个表有哪些字段").status == AgentStatus.WAITING_FOR_INPUT
    assert ask(service, "Users").intent == "metadata_qa"
    metadata.get_table_schema.assert_called_once_with(0, "Users")
    assert not service.context_manager.restore_task("c").pending_parameters


@pytest.mark.parametrize("answer,inherit", [("按支付时间", True), ("查询用户数", False)])
def test_time_reply_is_scoped_to_the_pending_question(service, answer, inherit):
    model = service.router.llm = Mock()
    model.invoke.return_value.content = json.dumps({
        "intent": "sql_generate", "agent": "sql_generation_agent", "confidence": 0.95,
        "action": "generate_sql", "parameters": {}, "need_clarification": True,
        "clarification_question": "请按创建时间还是支付时间统计？",
    })
    query = "统计上月的订单数"
    assert ask(service, query).status == AgentStatus.WAITING_FOR_INPUT
    service.router.llm = None
    assert ask(service, answer).status == AgentStatus.COMPLETED
    sent = service.orchestrator.context.sql_generator.generate_sql.call_args.kwargs["user_query"]
    assert (query in sent) is inherit
    assert answer in sent
    assert not service.context_manager.restore_task("c").pending_parameters


def test_retry_history_restores_report_but_stops_at_topic_boundary(service):
    store = service.conversation_store = Mock()
    old = {"id": 1, "role": "assistant", "sql": VERIFIED, "meta": {"db_target": 0}}
    report = {
        "id": 2, "role": "assistant", "content": "调优报告",
        "meta": {"intent": "sql_optimize", "db_target": 0, "artifacts": [
            {"type": "optimization_report", "data": {
                "original_sql": DISCUSSION, "optimized_sql": "SELECT 2",
            }},
        ]},
    }
    store.get_messages.return_value = [old, report]
    task = service._context_before("c", 3, 0)["current_task"]
    assert task["discussion_sql"] == DISCUSSION and task["sql"] == VERIFIED
    report["meta"]["diagnostics"] = {"reset_topic": True}
    task = service._context_before("c", 3, 0)["current_task"]
    assert task["discussion_sql"] == DISCUSSION and not task.get("sql")
    assert VERIFIED not in service._load_recent_messages("c", target_database_id=0)


def test_optimizer_checks_stars_and_sort_limits_in_their_own_query_block():
    agent = SQLOptimizationAgent(AgentContext())

    def issues(sql):
        return {issue.type for issue in agent._analyze_sql(sql, "sqlite")}

    assert not issues("SELECT 1")
    assert "select_star" not in issues("SELECT COUNT(*) FROM orders")
    assert "select_star" in issues("SELECT o.* FROM orders o WHERE o.id=3")
    sql = "WITH u AS (SELECT id FROM users WHERE id=1 LIMIT 1) SELECT u.id FROM u ORDER BY u.id"
    assert "order_by_without_limit" in issues(sql)
    assert "order_by_without_limit" not in issues(sql + " LIMIT 10")


def test_saved_turn_boundary_excludes_earlier_sql_and_summary_from_memory(service):
    from core.conversation.store import ConversationStore
    from core.memory.context import build_memory_context

    store = service.conversation_store = ConversationStore(":memory:")
    try:
        cid = store.create_conversation(database_id=0)
        store.update_memory(cid, "用户表记忆", ["旧偏好"])
        options = dict(title="测试", database_id=0, error=None, thinking=None, status="success")
        last = store.append_turn(cid, 0, question="查看用户", content="旧回答", sql=VERIFIED, meta={}, **options)
        store.append_turn(
            cid, last, question="换个问题，调优订单", content="新回答", sql=None,
            meta={"diagnostics": {"reset_topic": True}}, **options,
        )
        assert len(store.get_messages(cid)) == 4
        memory = build_memory_context(store, cid, database_id=0)
        assert "调优订单" in memory and "新回答" in memory
        assert all(t not in memory for t in [VERIFIED, "旧偏好", "查看用户", "用户表记忆"])
        assert not service._context_before(cid, last + 3, 0)["current_task"].get("sql")
    finally:
        store.close()
