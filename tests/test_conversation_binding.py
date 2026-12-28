"""工作台绑定的事务边界、旧库升级与迟到写入。"""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from core.conversation.context_manager import ContextConflictError, ConversationContextManager
from core.conversation.store import ConversationStore


LIVE = "live:mysql"


@pytest.fixture
def store(tmp_path):
    return ConversationStore(str(tmp_path / "chat.db"))


def _turn(store, cid, database_id, revision=None, **meta):
    return store.append_turn(
        cid, 0, question="订单金额", title="订单", database_id=database_id,
        target_revision=revision, content="订单总额", sql="SELECT 1", status="success",
        error=None, thinking=None, meta=meta,
    )


def test_first_selection_clears_unbound_memory_and_invalidates_stale_task(store):
    cid = store.create_conversation()
    manager = ConversationContextManager(store.database, require_conversation=True)
    previous = manager.update_task(cid, sql="SELECT old")
    store.update_memory(cid, "旧摘要", ["旧口径"])
    assert _turn(store, cid, 0) is None
    assert store.bind_or_create(cid, 0) == cid
    assert store.get_memory(cid) == {"summary": "", "facts": []}
    assert manager.restore_task(cid) is None
    with pytest.raises(ContextConflictError):
        manager.save_context(previous)
    bound = store.get_conversation(cid)
    assert store.bind_or_create(cid, 0) == cid
    store.set_database(cid, 0)
    assert bound == store.get_conversation(cid)


@pytest.mark.parametrize("has_messages", [False, True])
@pytest.mark.parametrize("old,rev,new,next_rev", [(0, None, "0", None), (LIVE, "v1", LIVE, "v2")])
def test_switch_opens_an_empty_chat_without_mutating_the_source(store, has_messages, old, rev, new, next_rev):
    cid = store.create_conversation("保留原会话", old, target_revision=rev)
    if has_messages:
        assert _turn(store, cid, old, rev)
    manager = ConversationContextManager(store.database, require_conversation=True)
    manager.update_task(cid, sql="SELECT 1", database_connection_id=old)
    store.update_memory(cid, "原摘要", ["原事实"])
    previous = store.get_conversation(cid)
    messages = store.get_messages(cid)

    with pytest.raises(ValueError):
        store.set_database(cid, new, target_revision=next_rev)
    assert len(store.list_conversations()) == 1
    other = store.bind_or_create(cid, new, target_revision=next_rev, expected_updated_at=previous["updated_at"])
    assert other and other != cid
    reopened = ConversationStore(store._path)
    assert reopened.get_conversation(cid) == previous
    assert reopened.get_messages(cid) == messages
    assert manager.restore_task(cid).sql == "SELECT 1"
    assert reopened.get_conversation(other)["database_id"] == new
    assert reopened.get_conversation(other)["target_revision"] == next_rev
    assert reopened.get_messages(other) == [] and manager.restore_task(other) is None
    assert reopened.get_memory(other) == {"summary": "", "facts": []}
    assert reopened.bind_or_create(other, new, target_revision=next_rev) == other
    assert _turn(reopened, other, old, rev) is None


def test_competing_windows_cannot_both_bind_the_same_draft(store):
    cid = store.create_conversation()
    seen = store.get_conversation(cid)["updated_at"]
    barrier = Barrier(2)

    def select(target):
        other = ConversationStore(store._path)
        barrier.wait(timeout=5)
        return other.bind_or_create(cid, target, expected_updated_at=seen)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(select, ["orders", "products"]))
    assert set(results) == {None, cid}
    assert store.get_conversation(cid)["database_id"] == ["orders", "products"][results.index(cid)]
    assert len(store.list_conversations()) == 1
    store.delete_conversation(cid)
    assert store.bind_or_create(cid, "products") is None
    assert not store.list_conversations()


def test_old_database_keeps_graph_history_but_does_not_guess_live_revision(tmp_path):
    path = str(tmp_path / "legacy.db")
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY, title TEXT DEFAULT '新会话', database_id TEXT, summary TEXT DEFAULT '',
                facts TEXT DEFAULT '[]', message_count INTEGER DEFAULT 0, created_at REAL, updated_at REAL
            );
            INSERT INTO conversations (id, database_id, created_at, updated_at) VALUES
                ('graph','orders',1,1), ('ambiguous','0',1,1), ('preview',NULL,1,1),
                ('old_live','live:mysql',1,1), ('empty_live','live:mysql',1,1);
        """)
    store = ConversationStore(path)
    store.add_message("graph", "user", "旧问题", meta={"database_connection_id": "orders"})
    assert store.bind_or_create("graph", "orders") == "graph"
    assert store.memory_snapshot("graph", limit=1)[1][0]["content"] == "旧问题"
    store.update_memory("empty_live", "历史摘要", ["原库口径"])
    original = store.get_conversation("empty_live")
    restored = store.bind_or_create("empty_live", LIVE, target_revision="v1")
    assert restored and restored != "empty_live"
    assert store.get_conversation("empty_live") == original
    assert store.get_memory(restored) == {"summary": "", "facts": []}
    assert store.get_conversation(restored)["target_revision"] == "v1"
    assert store.bind_or_create("old_live", LIVE) is None
    for cid, target, revision in (("ambiguous", 0, None), ("preview", "orders", None), ("old_live", LIVE, "v1")):
        mid = store.add_message(cid, "assistant", "旧记录", meta={"history_preview": True})
        new = store.bind_or_create(cid, target, target_revision=revision)
        assert new and new != cid and not store.get_messages(new)
        assert store.get_message(mid)["conversation_id"] == cid
        assert store.get_conversation(cid)["target_revision"] is None


def test_turns_retries_and_context_check_the_live_revision(store):
    cid = store.create_conversation(database_id=LIVE, target_revision="v1")
    assert _turn(store, cid, LIVE) is None
    assert _turn(store, cid, LIVE, "v2") is None
    assert _turn(store, cid, LIVE, "v1", db_target="live:oracle") is None
    assert _turn(store, cid, LIVE, "v1", target_revision="stale") is None
    reply = _turn(store, cid, LIVE, "v1", db_target=LIVE)
    assert store.get_message(reply)["conversation_target_revision"] == "v1"
    question, response = store.get_messages(cid)
    assert question["meta"]["target_revision"] == response["meta"]["target_revision"] == "v1"
    retry = dict(question_id=question["id"], content="新回答", sql="SELECT 2",
                 meta={"database_connection_id": LIVE, "db_target": LIVE})
    assert store.replace_last_assistant(cid, reply, target_revision="v2", **retry) is None
    latest = store.replace_last_assistant(cid, reply, target_revision="v1", **retry)
    assert latest and store.get_message(latest)["meta"]["target_revision"] == "v1"
    manager = ConversationContextManager(store.database, require_conversation=True)
    context = manager.get_context(cid)
    context.task.database_connection_id = "live:oracle"
    with pytest.raises(ContextConflictError):
        manager.save_context(context, expected_reply_id=latest)
    context.task.database_connection_id = LIVE
    manager.save_context(context, expected_reply_id=latest)
    execution = store.begin_message_execution(latest, "SELECT 2", expected_target=(cid, LIVE))
    assert execution
    # 模拟升级前的旧客户端写入不匹配的回复。
    with sqlite3.connect(store._path) as db:
        db.execute("UPDATE chat_messages SET meta = json_set(meta, '$.target_revision', 'v0') WHERE id = ?",
                   (latest,))
    assert store.memory_snapshot(cid, 2) is None
    assert store.begin_message_execution(latest, "SELECT 2", expected_target=(cid, LIVE)) is None
    assert not store.update_message_result(latest, "executed", execution_id=execution,
                                           expected_target=(cid, LIVE))
    with pytest.raises(ContextConflictError):
        manager.save_context(context, expected_reply_id=latest)


@pytest.mark.parametrize("meta", [
    {"database_connection_id": "orders"},
    {"database_connection_id": LIVE},
    {"database_connection_id": LIVE, "target_revision": "v0"},
    {"database_connection_id": LIVE, "target_revision": "v1", "db_target": "live:oracle"},
])
def test_import_rejects_a_conflicting_source_without_touching_the_conversation(store, meta):
    cid = store.create_conversation(database_id=LIVE, target_revision="v1")
    previous = store.get_conversation(cid)
    with pytest.raises(ValueError):
        store.add_message(cid, "assistant", meta=meta)
    assert store.get_conversation(cid) == previous
    assert store.get_messages(cid) == []


@pytest.mark.parametrize("source", [
    '{"database_connection_id":"0"}',
    '{"database_connection_id":false}',
    '{"database_connection_id":0,"db_target":"live:mysql"}',
    '{"database_connection_id":0,"history_preview":true}',
    '{"database_connection_id":0,"execution_allowed":false}',
    '{"database_connection_id":0,"database_connection_id":1}',
    'invalid-json',
])
def test_old_mixed_replies_cannot_start_or_finish_an_execution(store, source):
    cid = store.create_conversation(database_id=0)
    reply = _turn(store, cid, 0)
    target = (cid, 0)
    execution = store.begin_message_execution(reply, "SELECT 1", expected_target=target)
    assert execution
    store.set_feedback(reply, 1)
    assert store.message_result_scopes([reply])[reply][-1] == execution
    with store.database.connect() as db:
        # 旧客户端在保留执行 ID 的情况下改动回复来源。
        raw = source.replace("}", f',"_execution_id":"{execution}"}}')
        db.execute("UPDATE chat_messages SET meta = ? WHERE id = ?", (raw, reply))
    assert store.begin_message_execution(reply, "SELECT 1", expected_target=target) is None
    assert not store.update_message_result(reply, "executed", expected_target=target)
    assert not store.update_message_result(reply, "executed", execution_id=execution)
    assert store.message_result_scopes([reply])[reply][-1] is None
    assert store.get_message(reply)["feedback"] == 1
    assert store.get_message(reply)["status"] == "success"


def test_legacy_unmarked_graph_reply_remains_local_and_never_enters_memory(store):
    cid = store.create_conversation(database_id="orders")
    mid = store.add_message(cid, "assistant", sql="SELECT 1")
    assert store.begin_message_execution(mid, "SELECT 1", expected_target=(cid, "orders"))
    assert store.memory_snapshot(cid, limit=1) is None
    live = store.create_conversation(database_id=LIVE, target_revision="v1")
    reply = store.add_message(live, "assistant", sql="SELECT 1")
    assert store.begin_message_execution(reply, "SELECT 1", expected_target=(live, LIVE)) is None


@pytest.mark.parametrize("limit", [1, 2])
def test_switch_respects_limit_and_prefers_retaining_the_source(tmp_path, limit):
    store = ConversationStore(str(tmp_path / "limited.db"), max_conversations=limit)
    cid = store.create_conversation(database_id="orders")
    if limit > 1:
        store.create_conversation()
    new = store.bind_or_create(cid, "products")
    assert store.get_conversation(new)["database_id"] == "products"
    assert len(store.list_conversations()) == limit
    assert bool(store.get_conversation(cid)) == (limit > 1)
