"""对话工作台：会话存储、长短期记忆、提示词上下文注入的单元测试。"""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from core.conversation.context_manager import (
    ContextConflictError, ConversationContextManager, generate_context_id,
)
from core.conversation.store import ConversationStore
from core.memory import LongTermMemory, ShortTermMemory, build_memory_context


@pytest.fixture()
def store(tmp_path):
    s = ConversationStore(str(tmp_path / "test.db"), max_conversations=10)
    yield s
    s.close()


# ==================== 会话存储 ====================

def test_conversation_crud(store):
    cid = store.create_conversation()
    conv = store.get_conversation(cid)
    assert conv is not None and conv["title"] == "新会话"

    store.rename_conversation(cid, "用户消费分析")
    assert store.get_conversation(cid)["title"] == "用户消费分析"

    results = store.list_conversations(search="消费")
    assert len(results) == 1 and results[0]["id"] == cid
    assert store.list_conversations(search="不存在") == []

    store.rename_conversation(cid, "   ")
    assert store.get_conversation(cid)["title"] == "新会话"

    store.delete_conversation(cid)
    assert store.get_conversation(cid) is None


def test_conversation_prune(store):
    ids = [store.create_conversation(f"会话{i}") for i in range(12)]
    remaining = {c["id"] for c in store.list_conversations(limit=50)}
    # 上限 10：最旧的 2 个被清理
    assert len(remaining) == 10
    assert set(ids[2:]) == remaining


def test_messages_flow(store):
    cid = store.create_conversation()
    m1 = store.add_message(cid, "user", content="查询所有用户")
    m2 = store.add_message(
        cid, "assistant", content="已生成 SQL", sql="SELECT * FROM users",
        status="success", meta={"dialect": "sqlite"},
    )
    msgs = store.get_messages(cid)
    assert [m["id"] for m in msgs] == [m1, m2]
    assert msgs[1]["meta"]["dialect"] == "sqlite"
    assert store.get_conversation(cid)["message_count"] == 2

    store.update_message_result(m2, "executed", row_count=5, duration_ms=120)
    msg = store.get_message(m2)
    assert msg["status"] == "executed" and msg["row_count"] == 5

    store.set_feedback(m2, 1)
    assert store.get_message(m2)["feedback"] == 1
    store.set_feedback(m2, 0)
    assert store.get_message(m2)["feedback"] == 0

    store.delete_message(m2)
    assert len(store.get_messages(cid)) == 1
    assert store.get_conversation(cid)["message_count"] == 1


def test_memory_roundtrip(store):
    cid = store.create_conversation()
    store.update_memory(cid, "分析用户消费", ["按月份拆分", "金额单位为元"])
    memory = store.get_memory(cid)
    assert memory["summary"] == "分析用户消费"
    assert memory["facts"] == ["按月份拆分", "金额单位为元"]


def test_unknown_database_disables_unscoped_memory(store):
    cid = store.create_conversation(database_id="orders")
    store.add_message(cid, "user", content="统计", meta={"database_connection_id": "orders"})
    assert not store.has_other_database_messages(cid, "orders")
    store.add_message(cid, "assistant", sql="SELECT 1")
    assert store.has_other_database_messages(cid, "orders")


def test_delete_conversation_cascades_messages(store):
    cid = store.create_conversation()
    store.add_message(cid, "user", content="q")
    store.delete_conversation(cid)
    assert store.get_messages(cid) == []


@pytest.mark.parametrize("prune", [False, True])
def test_delete_cleans_messages_and_context_and_rejects_late_reply(tmp_path, prune):
    path = str(tmp_path / "chat.db")
    store = ConversationStore(path, max_conversations=1)
    manager = ConversationContextManager(path, require_conversation=True)
    cid = store.create_conversation()
    mid = store.add_message(cid, "assistant", sql="SELECT 1")
    manager.update_task(cid, sql="SELECT 1")
    if prune:
        store.create_conversation()
    else:
        store.delete_conversation(cid)
    assert store.get_conversation(cid) is None
    assert not store.existing_message_ids([mid])
    assert manager.get_context(cid).version == 0
    assert ConversationContextManager(path).get_context(cid).version == 0
    with pytest.raises(ContextConflictError):
        manager.update_task(cid, sql="SELECT 2")


def test_application_ignores_unowned_contexts_without_purging_standalone_ids(tmp_path):
    path = str(tmp_path / "chat.db")
    store = ConversationStore(path)
    standalone = ConversationContextManager(path)
    stale = store.create_conversation()
    active = store.create_conversation()
    tool_id = generate_context_id()
    for cid in (stale, active, tool_id):
        standalone.update_task(cid, sql="SELECT 1")
    # 模拟旧版只删除会话的存量数据库。
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM conversations WHERE id = ?", (stale,))
    assert ConversationContextManager(path).get_context(stale).version == 1
    app = ConversationContextManager(path, require_conversation=True)
    assert app.get_context(stale).version == 0
    assert app.get_context(active).version == 1
    assert app.get_context(tool_id).version == 0
    assert standalone.get_context(tool_id).version == 1


def test_failed_context_cleanup_rolls_back_whole_deletion(tmp_path):
    path = str(tmp_path / "chat.db")
    store = ConversationStore(path)
    manager = ConversationContextManager(path)
    cid = store.create_conversation()
    mid = store.add_message(cid, "assistant", content="answer")
    manager.update_task(cid, sql="SELECT 1")
    with sqlite3.connect(path) as conn:
        conn.execute("""
            CREATE TRIGGER fail_delete BEFORE DELETE ON conversation_contexts
            BEGIN SELECT RAISE(ABORT, 'rollback'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="rollback"):
        store.delete_conversation(cid)
    assert store.get_conversation(cid)["message_count"] == 1
    assert store.get_message(mid)["content"] == "answer"
    assert manager.get_context(cid).version == 1


def test_legacy_chat_tables_without_foreign_key_or_context_index(tmp_path):
    path = str(tmp_path / "legacy.db")
    store = ConversationStore(path)
    manager = ConversationContextManager(path)
    cid = store.create_conversation()
    store.add_message(cid, "assistant", content="old answer")
    manager.update_task(cid, sql="SELECT 1")
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE old_messages AS SELECT * FROM chat_messages;
            DROP TABLE chat_messages;
            ALTER TABLE old_messages RENAME TO chat_messages;
            DROP INDEX conversation_contexts_idx_updated;
        """)
        assert not conn.execute("PRAGMA foreign_key_list(chat_messages)").fetchall()
    store.delete_conversation(cid)
    assert store.count_messages(cid) == 0
    assert manager.get_context(cid).version == 0


def test_unrelated_context_table_is_untouched(tmp_path):
    path = str(tmp_path / "external.db")
    store = ConversationStore(path)
    cid = store.create_conversation()
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE conversation_contexts (conversation_id TEXT, payload TEXT)")
        conn.execute("INSERT INTO conversation_contexts VALUES (?, 'keep')", (cid,))
    store.delete_conversation(cid)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT payload FROM conversation_contexts").fetchall() == [("keep",)]


def test_replace_last_assistant_requires_current_reply_and_resets_results(store):
    cid = store.create_conversation()
    first = store.add_message(cid, "user", content="first")
    old = store.add_message(cid, "assistant", content="answer", sql="SELECT 1")
    user = store.add_message(cid, "user", content="second")
    assert not store.replace_last_assistant(cid, old, content="stale")
    assert not store.replace_last_assistant(cid, user, content="wrong role")
    tail = store.add_message(cid, "assistant", content="second answer", sql="SELECT 2")
    store.update_message_result(tail, "executed", row_count=1, duration_ms=12)
    store.set_feedback(tail, 1)
    assert [m["id"] for m in store.get_messages(cid, limit=1, before_id=user)] == [old]
    assert store.replace_last_assistant(cid, tail, content="new", sql="SELECT 3", status="success")
    assert not store.replace_last_assistant(cid, tail, content="stale")
    assert store.count_assistant_messages(cid) == 2
    assert store.get_conversation(cid)["message_count"] == store.count_messages(cid) == 4
    assert store.existing_message_ids([first, old, user, tail]) == {first, old, user}
    reply = store.get_messages(cid, limit=1)[0]
    assert reply["content"] == "new" and reply["status"] == "success"
    assert all(reply[key] is None for key in ("row_count", "duration_ms", "error", "feedback"))


def test_replace_failure_preserves_previous_assistant(store):
    cid = store.create_conversation()
    tail = store.add_message(cid, "assistant", content="preserve me")
    with pytest.raises(TypeError):
        store.replace_last_assistant(cid, tail, content="new", meta={"bad": object()})
    assert store.get_message(tail)["content"] == "preserve me"
    assert store.count_messages(cid) == 1


def test_failed_turn_rolls_back_question_and_releases_generation_guard(store):
    cid = store.create_conversation(database_id="db")
    with pytest.raises(TypeError):
        with store.generation(cid) as tail:
            store.append_turn(
                cid, tail, question="原问题", title="新标题", database_id="db", content="回答",
                sql=None, status="success", error=None, thinking=None, meta={"bad": object()},
            )
    with store.generation(cid) as tail:
        assert tail == 0 and store.get_messages(cid) == []
        assert store.get_conversation(cid)["title"] == "新会话"
        assert store.get_conversation(cid)["message_count"] == 0


def test_late_context_save_rechecks_tail_inside_transaction(tmp_path):
    path = str(tmp_path / "chat.db")
    store = ConversationStore(path)
    manager = ConversationContextManager(path, require_conversation=True)
    cid = store.create_conversation()
    old = store.add_message(cid, "assistant", sql="SELECT 1")
    latest = store.replace_last_assistant(cid, old, content="新回复", sql="SELECT 2")
    response = SimpleNamespace(context_update={"task": {"sql": "SELECT 2"}})
    manager.apply_response(cid, response, expected_reply_id=latest)
    stale = SimpleNamespace(context_update={"task": {"sql": "SELECT 1"}})
    with pytest.raises(ContextConflictError):
        manager.apply_response(cid, stale, expected_reply_id=old)
    assert manager.restore_task(cid).sql == "SELECT 2"


# ==================== 短期记忆 ====================

def _msg(role, content, **kw):
    base = {"role": role, "content": content}
    base.update(kw)
    return base


def test_short_term_window_by_turns():
    mem = ShortTermMemory(window_turns=2)
    messages = []
    for i in range(5):
        messages.append(_msg("user", f"问题{i}"))
        messages.append(_msg("assistant", "", sql=f"SELECT {i}"))
    ctx = mem.build_context(messages)
    assert "问题3" in ctx and "问题4" in ctx
    assert "问题2" not in ctx


def test_short_term_summarizes_sql():
    mem = ShortTermMemory(window_turns=5)
    messages = [
        _msg("user", "查询消费最高的用户"),
        _msg("assistant", "", sql="SELECT * FROM t ORDER BY amt DESC"),
    ]
    ctx = mem.build_context(messages)
    assert "用户：查询消费最高的用户" in ctx
    assert "SELECT * FROM t" in ctx


def test_short_term_char_budget():
    mem = ShortTermMemory(window_turns=10, max_chars=300)
    messages = [_msg("user", "长" * 500)]
    ctx = mem.build_context(messages)
    assert len(ctx) <= 300
    assert "已省略" in ctx


# ==================== 长期记忆 ====================

class _FakeLLM:
    def __init__(self, content):
        self._content = content
        self.calls = 0

    def invoke(self, messages):
        self.calls += 1
        return SimpleNamespace(content=self._content)


def test_long_term_consolidation(store):
    cid = store.create_conversation()
    for i in range(4):
        store.add_message(cid, "user", content=f"问题{i}")
        store.add_message(cid, "assistant", content="ok", sql="SELECT 1")
    llm = _FakeLLM(json.dumps(
        {"summary": "会话摘要X", "facts": ["按月份拆分"]}, ensure_ascii=False
    ))
    mem = LongTermMemory(llm, interval=2)
    assert mem.maybe_consolidate(store, cid, assistant_message_count=3) is False
    assert llm.calls == 0  # 未到间隔
    assert mem.maybe_consolidate(store, cid, assistant_message_count=4) is True
    memory = store.get_memory(cid)
    assert memory["summary"] == "会话摘要X"
    assert "按月份拆分" in memory["facts"]


def test_long_term_bad_json_silent(store):
    cid = store.create_conversation()
    store.add_message(cid, "user", content="q")
    store.add_message(cid, "assistant", content="ok", sql="SELECT 1")
    llm = _FakeLLM("不是 JSON")
    mem = LongTermMemory(llm, interval=1)
    assert mem.maybe_consolidate(store, cid, assistant_message_count=1) is False
    assert store.get_memory(cid)["summary"] == ""


def test_long_term_merge_facts_dedup(store):
    cid = store.create_conversation()
    store.update_memory(cid, "旧摘要", ["按月份拆分"])
    for _ in range(2):
        store.add_message(cid, "user", content="q")
        store.add_message(cid, "assistant", content="ok", sql="SELECT 1")
    llm = _FakeLLM(json.dumps(
        {"summary": "新摘要", "facts": ["按月份拆分", "只看最近30天"]},
        ensure_ascii=False,
    ))
    mem = LongTermMemory(llm, interval=1)
    mem.maybe_consolidate(store, cid, assistant_message_count=1)
    facts = store.get_memory(cid)["facts"]
    assert facts.count("按月份拆分") == 1
    assert "只看最近30天" in facts


# ==================== 记忆上下文组装 ====================

def test_build_memory_context(store):
    cid = store.create_conversation()
    store.update_memory(cid, "消费分析", ["按月份拆分"])
    store.add_message(cid, "user", content="查询消费总额")
    store.add_message(cid, "assistant", content="ok", sql="SELECT SUM(amt) FROM orders")
    ctx = build_memory_context(store, cid, short_term_turns=5)
    assert "【长期记忆】" in ctx
    assert "按月份拆分" in ctx
    assert "【近期对话】" in ctx
    assert "查询消费总额" in ctx


def test_build_memory_context_empty(store):
    cid = store.create_conversation()
    assert build_memory_context(store, cid) == ""


# ==================== 提示词上下文注入 ====================

def test_prompt_messages_include_conversation_context():
    from core.chain.prompts import get_prompt_templates

    templates = get_prompt_templates("sqlite", max_length=4000)
    messages = templates.create_sql_generation_messages(
        user_query="按月份拆分开销",
        schema_info="表 orders",
        knowledge_info="无",
        conversation_context="【长期记忆】用户偏好按月份拆分",
    )
    human = messages[1].content
    assert "<conversation_context>" in human
    assert "用户偏好按月份拆分" in human
    assert "用户查询：按月份拆分开销" in human
    system = messages[0].content
    assert "conversation_context" in system


def test_prompt_messages_without_context_unchanged():
    from core.chain.prompts import get_prompt_templates

    templates = get_prompt_templates("sqlite", max_length=4000)
    messages = templates.create_sql_generation_messages(
        user_query="查询所有用户",
        schema_info="表 users",
        knowledge_info="无",
    )
    assert "<conversation_context>" not in messages[1].content


def test_latest_correction_survives_all_memory_budgets(store):
    from core.chain.prompts import get_prompt_templates

    cid = store.create_conversation()
    store.update_memory(cid, "old summary" * 100, [])
    store.add_message(cid, "user", content="旧口径" * 600)
    store.add_message(cid, "assistant", content="好的")
    latest = "最终口径改成按季度统计"
    store.add_message(cid, "user", content=latest)
    store.add_message(cid, "assistant", content="已更新")
    history = store.get_messages(cid)
    assert latest in ShortTermMemory(max_chars=200).build_context(history)
    memory = build_memory_context(store, cid, max_chars=250)
    assert latest in memory and len(memory) <= 250
    messages = get_prompt_templates("sqlite", max_length=1800).create_sql_generation_messages(
        user_query="再按地区拆分", schema_info="表 orders" * 1000, knowledge_info="无",
        conversation_context=memory,
    )
    assert latest in messages[-1].content
    assert sum(len(message.content) for message in messages) <= 1800
