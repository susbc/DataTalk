"""删除、换库和异步摘要期间，旧消息不能重新进入模型或覆盖新状态。"""
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.pages import chat, history
from core.conversation.context_manager import ContextConflictError, ConversationContextManager
from core.conversation.store import ConversationStore
from core.memory import LongTermMemory, build_memory_context
from tests import test_chat_correctness as chat_helpers
from tests import test_chat_live_targets as chat_apps

conversation = chat_helpers.conversation
ui = chat_helpers.ui


def _turn(store, cid):
    return store.append_turn(
        cid, 0, question="查询总额", title="订单", database_id="orders",
        content="旧答复", sql="SELECT old_value FROM orders", status="success",
        error=None, thinking=None, meta={"database_connection_id": "orders"},
    )


def _legacy_target_change(store, cid, target):
    """模拟尚未升级的进程在共享文件中原地改库，验证写回时仍有保护。"""
    with sqlite3.connect(store._path) as db:
        db.execute("UPDATE conversations SET database_id = ?, updated_at = updated_at + 1 WHERE id = ?",
                   (target, cid))


def test_deleting_message_invalidates_derived_memory_and_stale_context(conversation):
    ctx, store, cid, _ = conversation
    reply = _turn(store, cid)
    store.update_memory(cid, "旧摘要", ["旧口径"])
    manager = ctx.agent_service.context_manager
    stale = manager.update_task(cid, sql="SELECT old_value FROM orders", database_connection_id="orders")
    other = ConversationStore(store._path)
    other.delete_message(reply)
    assert store.get_memory(cid) == {"summary": "", "facts": []}
    assert store.get_conversation(cid)["message_count"] == 1
    assert manager.restore_task(cid) is None
    with pytest.raises(ContextConflictError):
        manager.save_context(stale)


def test_delete_rolls_back_if_context_cannot_be_invalidated(conversation):
    ctx, store, cid, _ = conversation
    reply = _turn(store, cid)
    store.update_memory(cid, "旧摘要", ["旧口径"])
    ctx.agent_service.context_manager.update_task(cid, sql="SELECT 1")
    with sqlite3.connect(store._path) as conn:
        conn.execute("""CREATE TRIGGER fail_update BEFORE UPDATE ON conversation_contexts
                        BEGIN SELECT RAISE(ABORT, 'blocked'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        store.delete_message(reply)
    assert store.get_message(reply) and store.get_conversation(cid)["message_count"] == 2
    assert store.get_memory(cid) == {"summary": "旧摘要", "facts": ["旧口径"]}


def test_delete_before_first_task_save_invalidates_empty_version(conversation):
    ctx, store, cid, _ = conversation
    manager = ctx.agent_service.context_manager
    version = manager.get_context(cid).version
    reply = _turn(store, cid)
    other = ConversationStore(store._path)
    other.delete_message(store.get_messages(cid)[0]["id"])
    response = SimpleNamespace(context_update={"task": {"requirement": "已删除问题", "sql": "SELECT 1"}})
    with pytest.raises(ContextConflictError):
        manager.apply_response(cid, response, expected_reply_id=reply, expected_version=version)
    assert manager.restore_task(cid) is None


@pytest.mark.parametrize("change", ["delete_message", "delete_chat", "new_memory", "target", "reply"])
def test_late_summary_never_overwrites_a_changed_conversation(conversation, change):
    _, store, cid, _ = conversation
    mid = _turn(store, cid)
    other = ConversationStore(store._path)
    model = Mock()

    def change_while_summarizing(_):
        if change == "delete_message":
            other.delete_message(mid)
        elif change == "delete_chat":
            other.delete_conversation(cid)
        elif change == "new_memory":
            other.update_memory(cid, "新摘要", ["新事实"])
        elif change == "target":
            _legacy_target_change(other, cid, "products")
        else:
            other.replace_last_assistant(cid, mid, content="new")
        return SimpleNamespace(content='{"summary":"过期", "facts":["过期"]}')

    model.invoke.side_effect = change_while_summarizing
    assert not LongTermMemory(model, interval=1).maybe_consolidate(store, cid, 1)
    model.invoke.assert_called_once()
    if change == "new_memory":
        assert store.get_memory(cid) == {"summary": "新摘要", "facts": ["新事实"]}
    else:
        assert store.get_memory(cid) == {"summary": "", "facts": []}


@pytest.mark.parametrize("payload", [
    '{"summary":"覆盖", "facts":"拆成单字"}', '{"summary":{}, "facts":[]}',
    '{"facts":[]}', '{"summary":"", "facts":[]}', '{"summary":"摘要","facts":[{"a":1}]}',
])
def test_malformed_summary_preserves_previous_memory(conversation, payload):
    _, store, cid, _ = conversation
    _turn(store, cid)
    store.update_memory(cid, "原摘要", ["原事实"])
    model = Mock()
    model.invoke.return_value.content = payload
    assert not LongTermMemory(model, interval=1).maybe_consolidate(store, cid, 1)
    assert store.get_memory(cid) == {"summary": "原摘要", "facts": ["原事实"]}


def test_changed_target_during_summary_stops_next_model_call(ui, conversation, monkeypatch):
    ctx, store, cid, target = conversation
    ctx.llm = Mock()
    monkeypatch.setattr(chat, "MEMORY_LONGTERM_INTERVAL", 1)
    assert chat._run_generation(ctx, store, cid, "订单金额", target)
    other = ConversationStore(store._path)

    def switch_context(_):
        _legacy_target_change(other, cid, "other")
        return SimpleNamespace(content='{"summary":"不再适用", "facts":[]}')

    ctx.llm.invoke.side_effect = switch_context
    assert not chat._run_generation(ctx, store, cid, "继续", target)
    ctx.llm.invoke.assert_called_once()
    ctx.sql_generator.generate_sql.assert_called_once()
    assert store.get_memory(cid)["summary"] == ""


@pytest.mark.parametrize("change", ["switch_back", "remove_older"])
@pytest.mark.parametrize("regenerate", [False, True])
def test_tail_alone_does_not_identify_the_original_conversation(ui, conversation, change, regenerate):
    ctx, store, cid, target = conversation
    assert chat._run_generation(ctx, store, cid, "订单金额", target)
    first = store.get_messages(cid)[0]["id"]
    assert chat._run_generation(ctx, store, cid, "再查询一次", target)
    previous = store.get_messages(cid)[-1]["id"]
    other = ConversationStore(store._path)

    def change_during_generation(**kwargs):
        if change == "switch_back":
            _legacy_target_change(other, cid, "products")
            _legacy_target_change(other, cid, "orders")
        else:
            other.delete_message(first)
        return {"status": "success", "validation": {"valid": True}, "sql": "SELECT 999"}

    ctx.sql_generator.generate_sql.side_effect = change_during_generation
    if regenerate:
        assert not chat._regenerate(ctx, store, cid, target)
    else:
        assert not chat._run_generation(ctx, store, cid, "继续", target)
    assert store.get_messages(cid)[-1]["id"] == previous


def test_context_commit_rechecks_current_target(conversation):
    ctx, store, cid, _ = conversation
    reply = _turn(store, cid)
    _legacy_target_change(store, cid, "another")
    manager = ctx.agent_service.context_manager
    with pytest.raises(ContextConflictError):
        manager.apply_response(cid, SimpleNamespace(context_update={"task": {
            "database_connection_id": "orders", "sql": "SELECT old_value FROM orders",
        }}), expected_reply_id=reply)


def test_model_answer_does_not_overwrite_another_windows_task(ui, conversation):
    ctx, store, cid, target = conversation
    other = ConversationContextManager(store._path, require_conversation=True)

    def update_context(**kwargs):
        other.update_task(cid, sql="SELECT 99", database_connection_id=target["id"])
        return {"status": "success", "validation": {"valid": True}, "sql": "SELECT 2"}

    ctx.sql_generator.generate_sql.side_effect = update_context
    chat._run_generation(ctx, store, cid, "订单金额", target)
    assert other.restore_task(cid).sql == "SELECT 99"


def test_history_preview_is_not_a_prompt_example(ui, conversation, monkeypatch):
    ctx, store, _, _ = conversation
    monkeypatch.setattr(history, "st", ui)
    history._open_in_chat(store, {
        "id": 3, "generated_sql": "SELECT previous_private", "user_query": "私人问题",
        "sql_dialect": "sqlite", "is_live_target": 0, "session_id": "another",
        "validation_status": "success", "target_database_id": "orders",
    })
    cid = ui.session_state.current_conversation_id
    assert store.get_messages(cid)[1]["sql"] == "SELECT previous_private"
    for text in (
        build_memory_context(store, cid),
        LongTermMemory._recent_assistant_turns(store.get_messages(cid), 1),
        ctx.agent_service._load_recent_messages(cid, target_database_id="orders"),
    ):
        assert "previous_private" not in text and "私人问题" not in text


def test_legacy_history_preview_excludes_its_unmarked_question(conversation):
    ctx, store, cid, _ = conversation
    store.add_message(cid, "user", content="私人问题", meta={"database_connection_id": "orders"})
    store.add_message(cid, "assistant", sql="SELECT private", meta={
        "database_connection_id": "orders", "history_preview": True,
    })
    assert ctx.agent_service._load_recent_messages(cid, target_database_id="orders") == ""


def test_memory_uses_bound_database_even_when_no_override_is_passed(conversation):
    _, store, cid, _ = conversation
    _turn(store, cid)
    _legacy_target_change(store, cid, "products")
    assert build_memory_context(store, cid) == ""
    model = Mock()
    assert not LongTermMemory(model, interval=1).maybe_consolidate(store, cid, 1)
    model.invoke.assert_not_called()


@pytest.mark.parametrize("change", ["remove_older", "switch_back"])
def test_old_page_does_not_submit_after_a_change_that_keeps_the_tail(tmp_path, change):
    store = ConversationStore(str(tmp_path / "chat.db"))
    cid = store.create_conversation(database_id=chat_apps.GRAPH["id"])
    first = store.add_message(cid, "user", content="订单统计")
    store.add_message(cid, "assistant", sql="SELECT 1")
    agent = chat_apps.RecordingAgent()
    app = chat_apps._launch_chat(store, None, agent, conversation_id=cid, graph_choices=[chat_apps.GRAPH])
    if change == "remove_older":
        store.delete_message(first)
    else:
        _legacy_target_change(store, cid, "products")
        _legacy_target_change(store, cid, chat_apps.GRAPH["id"])
    app.chat_input[0].set_value("继续").run()
    assert not app.exception and not agent.requests
    assert any("重新提问" in warning.value for warning in app.warning)


def test_conversation_limit_keeps_new_conversation_on_clock_rollback(tmp_path, monkeypatch):
    store = ConversationStore(str(tmp_path / "clock.db"), max_conversations=1)
    clock = Mock()
    monkeypatch.setattr("core.conversation.store.time", clock)
    clock.time.return_value = 1000
    old = store.create_conversation()
    clock.time.return_value = 900
    new = store.create_conversation()
    assert store.get_conversation(new) and store.get_conversation(old) is None
    assert store.add_message(new, "user", "hello")


@pytest.mark.parametrize("change", ["rename_back", "delete"])
def test_repeated_clock_value_cannot_restore_a_stale_turn(tmp_path, monkeypatch, change):
    clock = Mock()
    monkeypatch.setattr("core.conversation.store.time", clock)
    clock.time.return_value = 1700000000.0
    store = ConversationStore(str(tmp_path / "clock.db"))
    cid = store.create_conversation(database_id="orders")
    tail = _turn(store, cid)
    revision = store.get_conversation(cid)["updated_at"]
    if change == "rename_back":
        store.rename_conversation(cid, "临时名称")
        store.rename_conversation(cid, "订单")
    else:
        store.delete_message(store.get_messages(cid)[0]["id"])
    assert store.replace_last_assistant(cid, tail, content="stale", expected_updated_at=revision) is None
    assert store.get_message(tail)["content"] == "旧答复"


def test_explicit_regeneration_of_preview_uses_question_but_not_previous_sql(ui, conversation):
    ctx, store, cid, target = conversation
    store.add_message(cid, "user", content="查询订单", meta={"history_preview": True})
    store.add_message(cid, "assistant", sql="SELECT private_old", meta={"history_preview": True})
    assert chat._regenerate(ctx, store, cid, target)
    args = ctx.sql_generator.generate_sql.call_args.kwargs
    assert args["user_query"] == "查询订单"
    assert "private_old" not in str(args)
