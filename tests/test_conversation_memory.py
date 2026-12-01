"""对话工作台：会话存储、长短期记忆、提示词上下文注入的单元测试。"""
import json
import time
from types import SimpleNamespace

import pytest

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


def test_delete_conversation_cascades_messages(store):
    cid = store.create_conversation()
    store.add_message(cid, "user", content="q")
    store.delete_conversation(cid)
    assert store.get_messages(cid) == []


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
