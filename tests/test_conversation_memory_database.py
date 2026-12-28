"""SQLite 内存模式的会话、任务上下文和应用生命周期。"""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from core.app_context import ApplicationContext
from core.conversation.context_manager import ContextConflictError, ConversationContextManager
from core.conversation.store import ConversationStore


def test_standalone_memory_databases_survive_transactions_and_rollback():
    with closing(ConversationStore(":memory:")) as store:
        cid = store.create_conversation(database_id=0)
        with pytest.raises(sqlite3.IntegrityError):
            store.add_message("missing", "user", content="无效会话")
        store.add_message(cid, "user", content="问题")
        assert store.get_messages(cid)[0]["content"] == "问题"
    with pytest.raises(sqlite3.ProgrammingError):
        store.list_conversations()

    with closing(ConversationContextManager(":memory:")) as manager:
        manager.update_task(cid, sql="SELECT 1")
        with pytest.raises(ContextConflictError):
            manager.update_task(cid, expected_version=0, sql="SELECT 2")
        assert manager.restore_task(cid).sql == "SELECT 1"
    with pytest.raises(sqlite3.ProgrammingError):
        manager.get_context(cid)


def test_memory_database_is_shared_only_within_one_application():
    first, other = (ApplicationContext({"sqlite_path": ":memory:"}) for _ in range(2))
    try:
        first._init_db()
        other._init_db()
        store, manager = first.conversation_store, first.context_manager
        cid = store.create_conversation(database_id=0)
        manager.update_task(cid, database_connection_id=0, sql="SELECT 1")
        assert manager.restore_task(cid).sql == "SELECT 1"
        assert not other.conversation_store.get_conversation(cid)
        with pytest.raises(ContextConflictError):
            other.context_manager.update_task(cid, sql="SELECT 2")
        with store.generation(cid) as tail, other.conversation_store.generation(cid) as independent:
            assert tail == independent == 0
        store.delete_conversation(cid)
        assert manager.restore_task(cid) is None
        with pytest.raises(ContextConflictError):
            manager.update_task(cid, sql="SELECT 3")
    finally:
        first.shutdown()
        other.shutdown()
    with pytest.raises(sqlite3.ProgrammingError):
        manager.get_context(cid)
    with pytest.raises(sqlite3.ProgrammingError):
        store.list_conversations()


def test_memory_connection_serializes_window_transactions():
    app = ApplicationContext({"sqlite_path": ":memory:"})
    try:
        app._init_db()
        store, manager = app.conversation_store, app.context_manager

        def save_turn(i):
            cid = store.create_conversation(database_id=i)
            mid = store.add_message(cid, "assistant", sql=f"SELECT {i}", status="success",
                                    meta={"database_connection_id": i})
            context = manager.get_context(cid)
            context.task.sql = f"SELECT {i}"
            manager.save_context(context, expected_reply_id=mid)
            _, messages, _ = store.memory_snapshot(cid, limit=1)
            assert messages[0]["sql"] == manager.restore_task(cid).sql == f"SELECT {i}"

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(save_turn, range(16)))
        assert len(store.list_conversations()) == 16
    finally:
        app.shutdown()
