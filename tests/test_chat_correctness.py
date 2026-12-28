"""生成结果、历史开关与重新生成的离线回归。"""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import config
from app import sidebar, state
from app.pages import chat
from core.agents.base import AgentContext, AgentInput
from core.agents.response import AgentStatus
from core.agents.router import RouteResult, RouterAgent
from core.agents.service import build_default_agent_service
from core.agents.sql_generation import SQLGenerationAgent
from core.app_context import create_app_context_from_env
from core.chain.sql_chain import SQLGenerationChain
from core.conversation.context_manager import ConversationContextManager
from core.conversation.store import ConversationStore
from core.history.sqlite_client import SQLiteClient
from core.sql.generator import SQLGenerator


class Session(dict):
    __getattr__ = dict.__getitem__
    __setattr__ = dict.__setitem__


@pytest.fixture
def ui(monkeypatch):
    ui = Mock()
    ui.session_state = Session(session_id="test", chat_exec_results={})
    ui.spinner.side_effect = lambda *_: nullcontext()
    for module in (chat, state, sidebar):
        monkeypatch.setattr(module, "st", ui)
    return ui


@pytest.fixture
def conversation(tmp_path):
    path = str(tmp_path / "conversation.db")
    store = ConversationStore(path, max_conversations=2)
    manager = ConversationContextManager(path, require_conversation=True)
    target = {"id": "orders", "dialect": "sqlite", "name": "订单"}
    cid = store.create_conversation(database_id=target["id"])
    generator = Mock()
    generator.generate_sql.return_value = {
        "sql": "SELECT 2", "status": "success", "validation": {"valid": True},
    }
    service = build_default_agent_service(AgentContext(
        context_manager=manager, conversation_store=store, sql_generator=generator,
    ))
    service.router.route = Mock(return_value=RouteResult(
        intent="sql_generate", confidence=1, agent="sql_generation_agent",
    ))
    ctx = SimpleNamespace(agent_service=service, sql_generator=generator, llm=Mock())
    return ctx, store, cid, target


@pytest.mark.parametrize("outcome", ["valid", "invalid", "timeout", "changed", "other_db"])
def test_regeneration_only_replaces_current_answer_on_success(ui, conversation, outcome):
    ctx, store, cid, target = conversation
    service = ctx.agent_service
    manager = service.context_manager
    manager.update_task(cid, database_connection_id=target["id"], sql="SELECT 1")
    qid = store.add_message(cid, "user", content="查订单", meta={"database_connection_id": "orders"})
    aid = store.add_message(cid, "assistant", sql="SELECT 1", status="executed")
    ui.session_state.chat_exec_results[aid] = {"data": [{"result": 1}]}
    if outcome == "timeout":
        service.handle_message = Mock(side_effect=TimeoutError())
    elif outcome == "invalid":
        ctx.sql_generator.generate_sql.return_value["validation"] = {"valid": False}
    elif outcome == "changed":
        def concurrent_message(**kwargs):
            store.add_message(cid, "user", content="新的问题")
            return ctx.sql_generator.generate_sql.return_value
        ctx.sql_generator.generate_sql.side_effect = concurrent_message
    elif outcome == "other_db":
        target["id"] = "unrelated"

    ok = chat._regenerate(ctx, store, cid, target)
    rows = store.get_messages(cid)
    assert rows[0]["id"] == qid
    assert len(rows) == (3 if outcome == "changed" else 2)
    assert ok is (outcome == "valid")
    assert manager.restore_task(cid).sql == ("SELECT 2" if ok else "SELECT 1")
    if ok:
        assert rows[1]["sql"] == "SELECT 2" and rows[1]["id"] != aid
        assert aid not in ui.session_state.chat_exec_results
        assert service.router.route.call_args.kwargs["recent_messages"] == ""
        assert ctx.sql_generator.generate_sql.call_args.kwargs["conversation_context"] == ""
    else:
        assert rows[1]["id"] == aid and rows[1]["status"] == "executed"
        assert aid in ui.session_state.chat_exec_results
    if outcome == "other_db":
        ctx.sql_generator.generate_sql.assert_not_called()


def test_incremental_regeneration_uses_the_turn_before_the_question(ui, conversation, monkeypatch):
    ctx, store, cid, target = conversation
    ctx.agent_service.router = RouterAgent()
    monkeypatch.setattr(chat, "MEMORY_LONGTERM_INTERVAL", 2)
    ctx.llm.invoke.return_value.content = '{"summary":"旧答案摘要", "facts":[]}'
    generate = ctx.sql_generator.generate_sql
    generate.side_effect = [
        {"sql": f"SELECT amount * {factor} FROM orders", "status": "success",
         "validation": {"valid": True}} for factor in (1, 2, 2, 2, 3)
    ]
    assert chat._run_generation(ctx, store, cid, "查询订单金额", target)
    assert chat._run_generation(ctx, store, cid, "再把金额翻倍", target)
    for _ in range(2):
        assert chat._regenerate(ctx, store, cid, target)
    inputs = [call.kwargs["user_query"] for call in generate.call_args_list]
    assert "* 1 FROM orders" in inputs[1] and inputs[1] == inputs[2] == inputs[3]
    assert len({c.kwargs["conversation_context"] for c in generate.call_args_list[1:]}) == 1
    ctx.llm.invoke.assert_not_called()
    assert store.count_messages(cid) == 4
    assert chat._run_generation(ctx, store, cid, "查询其他订单", target)
    ctx.llm.invoke.assert_called_once()


def test_interleaved_windows_do_not_mix_questions_and_replies(ui, conversation):
    ctx, store, cid, target = conversation
    other_store = ConversationStore(store._path)
    other = SimpleNamespace(agent_service=Mock())
    def ask_from_second_window(**kwargs):
        assert not chat._run_generation(other, other_store, cid, "查询商品", target)
        # 其他会话仍然可写，且模型期间没有半条问答落库。
        assert store.count_messages(cid) == 0
        other_store.create_conversation()
        return {"sql": "SELECT * FROM orders", "status": "success", "validation": {"valid": True}}

    ctx.sql_generator.generate_sql.side_effect = ask_from_second_window
    assert chat._run_generation(ctx, store, cid, "查询订单", target)
    other.agent_service.handle_message.assert_not_called()
    assert "请稍后再试" in ui.warning.call_args.args[0]
    question, reply = store.get_messages(cid)
    assert reply["meta"]["question_id"] == question["id"]
    assert ctx.agent_service.context_manager.restore_task(cid).sql == "SELECT * FROM orders"
    ctx.sql_generator.generate_sql.side_effect = None
    assert chat._run_generation(ctx, other_store, cid, "查询商品", target)
    assert [m["role"] for m in store.get_messages(cid)] == ["user", "assistant"] * 2
    assert not chat._regenerate(ctx, store, cid, target, expected_id=reply["id"])


@pytest.mark.parametrize("change", ["delete", "switch", "append"])
def test_late_answer_cannot_overwrite_newer_conversation_state(ui, conversation, change):
    ctx, store, cid, target = conversation
    other_store = ConversationStore(store._path)
    cm = ctx.agent_service.context_manager
    cm.update_task(cid, sql="SELECT 1", database_connection_id=target["id"])

    def concurrent_change(**kwargs):
        if change == "delete":
            other_store.delete_conversation(cid)
        elif change == "switch":
            ui.session_state.current_conversation_id = other_store.bind_or_create(cid, "products")
        else:
            other_store.add_message(cid, "user", content="别的问题")
        return {"sql": "SELECT 2", "status": "success", "validation": {"valid": True}}

    ctx.sql_generator.generate_sql.side_effect = concurrent_change
    assert not chat._run_generation(ctx, store, cid, "查订单", target)
    assert [m["content"] for m in store.get_messages(cid)] == (["别的问题"] if change == "append" else [])
    assert cm.get_context(cid).task.sql == (None if change == "delete" else "SELECT 1")


@pytest.mark.parametrize("payload", [
    {"status": "success", "validation": {"valid": False, "errors": ["字段无效"]}},
    {"status": "error", "executable": False, "error": "字段无效"},
    {"status": "success", "executable": False, "validation": {"issues": [{"message": "字段无效"}]}},
])
def test_failed_candidate_does_not_replace_task_or_allow_execution(ui, conversation, payload):
    ctx, store, cid, target = conversation
    manager = ctx.agent_service.context_manager
    manager.update_task(cid, sql="SELECT 1", database_connection_id=target["id"])
    ctx.sql_generator.generate_sql.return_value = {"sql": "SELECT x FROM orders", **payload}
    chat._run_generation(ctx, store, cid, "查订单", target)
    msg = store.get_messages(cid)[-1]
    assert msg["sql"] and msg["meta"]["agent_status"] == "failed"
    assert msg["status"] == "error" and chat._execution_block_reason(msg) == "字段无效"
    assert manager.restore_task(cid).sql == "SELECT 1"
    chat._execute_message(ctx, store, msg)
    ctx.sql_generator.execute_sql.assert_not_called()


def test_old_unvalidated_message_cannot_be_executed(ui):
    msg = {"sql": "SELECT 1", "status": "success", "meta": {
        "diagnostics": {"validation_valid": False},
    }}
    ctx = Mock()
    chat._execute_message(ctx, Mock(), msg)
    ctx.sql_generator.execute_sql.assert_not_called()


@pytest.mark.parametrize("change", ["switch", "delete"])
def test_stale_conversation_does_not_start_a_generation(ui, conversation, change):
    ctx, store, cid, target = conversation
    if change == "switch":
        cid = store.bind_or_create(cid, "products")
    else:
        store.delete_conversation(cid)
    assert not chat._run_generation(ctx, store, cid, "查订单", target)
    ctx.agent_service.router.route.assert_not_called()


@pytest.mark.parametrize("db_target", [None, "live:oracle", "live:missing", "live:mysql"])
def test_only_matching_live_execution_target_can_run(ui, conversation, db_target):
    ctx, store, cid, _ = conversation
    target = {"id": "live:mysql", "dialect": "mysql", "can_execute": True, "target_revision": "v1"}
    ctx.live_manager = SimpleNamespace(target_revision=lambda _: "v1")
    cid = store.bind_or_create(cid, target["id"], target_revision="v1")
    mid = store.add_message(cid, "assistant", sql="SELECT 1", status="success", meta={
        "database_connection_id": target["id"], "db_target": target["id"], "execution_allowed": True,
        "target_revision": "v1",
    })
    with store.database.connect() as db:
        db.execute("UPDATE chat_messages SET meta = json_set(meta, '$.db_target', ?) WHERE id = ?", (db_target, mid))
    msg = store.get_message(mid)
    ctx.sql_generator.execute_sql.return_value = {"status": "success"}
    assert not chat._execute_message(ctx, store, msg, {**target, "can_execute": False})
    assert not chat._execute_message(ctx, store, msg, None)
    ctx.sql_generator.execute_sql.assert_not_called()
    if db_target == target["id"]:
        assert chat._execute_message(ctx, store, msg, target)
        assert ctx.sql_generator.execute_sql.call_args.kwargs["execution_target"] == target["id"]
        assert ctx.sql_generator.execute_sql.call_args.kwargs["expected_target_revision"] == "v1"
        assert store.get_message(mid)["status"] == "executed"
    else:
        assert not chat._execute_message(ctx, store, msg, target)
        ctx.sql_generator.execute_sql.assert_not_called()


@pytest.mark.parametrize("change", ["switch", "replace", "delete"])
@pytest.mark.parametrize("during", [False, True])
def test_execution_rechecks_message_and_target_before_and_after_query(ui, conversation, change, during):
    ctx, store, cid, target = conversation
    other = ConversationStore(store._path)
    mid = store.add_message(cid, "assistant", sql="SELECT 1", status="success", meta={
        "database_connection_id": target["id"],
    })
    msg = store.get_message(mid)

    def change_in_other_window(**kwargs):
        if change == "switch":
            ui.session_state.current_conversation_id = other.bind_or_create(cid, "products")
        elif change == "replace":
            other.replace_last_assistant(cid, mid, content="", sql="SELECT 2")
        else:
            other.delete_conversation(cid)
        return {"status": "success", "data": [{"value": 1}]}

    if during:
        ctx.sql_generator.execute_sql.side_effect = change_in_other_window
    else:
        change_in_other_window()
        ctx.sql_generator.execute_sql.return_value = {"status": "success"}
    chat._execute_message(ctx, store, msg, target)
    assert ctx.sql_generator.execute_sql.call_count == int(during)
    assert not ui.session_state.chat_exec_results
    if change == "switch":
        assert store.get_message(mid)["status"] == "success"


def test_skipped_validation_leaves_previous_task_unchanged(ui, conversation):
    ctx, store, cid, target = conversation
    manager = ctx.agent_service.context_manager
    manager.update_task(cid, database_connection_id=target["id"], sql="SELECT 1")
    del ctx.sql_generator.generate_sql.return_value["validation"]
    assert chat._run_generation(ctx, store, cid, "查订单", target)
    msg = store.get_messages(cid)[-1]
    assert msg["sql"] == "SELECT 2" and chat._execution_block_reason(msg)
    assert manager.restore_task(cid).sql == "SELECT 1"


@pytest.mark.parametrize("enabled", [True, False])
def test_auto_save_option_controls_ordinary_sql_history(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(config, "HISTORY_AUTO_SAVE", enabled)
    monkeypatch.setattr(config, "SQLITE_PATH", str(tmp_path / "app.db"))
    ctx = create_app_context_from_env()
    client = SQLiteClient(ctx.config["sqlite_path"])
    assert client.connect()
    model = Mock()
    model.invoke.return_value.content = "<sql>SELECT 1 AS flag</sql>"
    retriever = Mock(history_index=None)
    retriever.retrieve_all.return_value = []
    generator = SQLGenerator(
        model, retriever, SQLGenerationChain(model), db_client=client,
        config=ctx._generator_config(ctx.config),
    )
    try:
        agent = SQLGenerationAgent(AgentContext(sql_generator=generator, config=ctx.config))
        request = AgentInput(
            "检查开关", "c", "m", "sql_generate", {"dialect": "sqlite"}, {"session_id": "review"}
        )
        assert agent.execute(request).status == AgentStatus.COMPLETED
        rows = client.execute_query(
            "SELECT id FROM sql_generation_history WHERE session_id = :sid", {"sid": "review"}
        )
        assert len(rows) == int(enabled)
    finally:
        client.close()


def test_results_bounded_and_removed_on_delete_and_prune(ui, conversation, monkeypatch):
    ctx, store, cid, target = conversation
    monkeypatch.setattr(chat, "_MAX_CACHED_RESULTS", 2)
    ctx.sql_generator.execute_sql.side_effect = lambda **_: {"status": "success", "data": []}
    cache = ui.session_state.chat_exec_results
    for i in range(3):
        mid = store.add_message(cid, "assistant", sql=f"SELECT {i}", status="success")
        chat._execute_message(ctx, store, store.get_message(mid), target)
    assert list(cache) == [mid - 1, mid]
    other = chat._create_conversation(store, target["id"])
    key = store.add_message(other, "assistant", sql="SELECT 4")
    assert chat._execute_message(ctx, store, store.get_message(key), target)
    chat._create_conversation(store)
    assert list(cache) == [key]
    sidebar._delete_conversation(store, other, "confirm_del")
    assert cache == {}


@pytest.mark.parametrize("meta", [
    {"diagnostics": {"validation_valid": False}},
    {"artifacts": [{"type": "sql", "data": {"validation": {"valid": False}}}]},
    {"artifacts": [{"type": "sql", "data": {"validation": {}}}]},
])
def test_old_failed_candidates_stay_out_of_all_memory_paths(conversation, meta):
    from core.memory import LongTermMemory, build_memory_context

    ctx, store, cid, target = conversation
    store.add_message(cid, "user", content="查询订单", meta={"database_connection_id": target["id"]})
    store.add_message(
        cid, "assistant", content="错误回复", sql="SELECT invalid_candidate", status="success",
        meta={"database_connection_id": target["id"], **meta},
    )
    for memory in (
        build_memory_context(store, cid),
        LongTermMemory._recent_assistant_turns(store.get_messages(cid), 1),
        ctx.agent_service._load_recent_messages(cid, target_database_id=target["id"]),
    ):
        assert "查询订单" in memory
        assert "invalid_candidate" not in memory and "错误回复" not in memory


@pytest.mark.parametrize("validation,live,session,executable", [
    ("success", 0, "test", True),
    ("fail", 0, "test", False),
    ("pending", 0, "test", False),
    ("success", 1, "test", False),
    ("success", None, "test", False),
    ("success", 0, "other", False),
])
def test_reopening_history_preserves_validation_and_target(ui, conversation, monkeypatch,
                                                          validation, live, session, executable):
    from app.pages import history

    monkeypatch.setattr(history, "st", ui)
    _, store, _, _ = conversation
    history._open_in_chat(store, {
        "id": 3, "generated_sql": "SELECT 1", "user_query": "测试",
        "sql_dialect": "sqlite", "is_live_target": live, "session_id": session,
        "validation_status": validation, "validation_error": "字段无效" if validation == "fail" else None,
    })
    msg = store.get_messages(ui.session_state.current_conversation_id)[-1]
    assert msg["sql"] == "SELECT 1"
    assert bool(chat._execution_block_reason(msg)) is not executable
    if validation == "fail":
        assert msg["status"] == "error" and msg["error"] == "字段无效"
