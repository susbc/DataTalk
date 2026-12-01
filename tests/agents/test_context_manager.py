"""ConversationContextManager 测试。"""
import tempfile
import threading
import time
from pathlib import Path

import pytest

from core.conversation.context_manager import (
    ContextConflictError,
    ConversationContext,
    ConversationContextManager,
    TaskState,
)


@pytest.fixture
def manager():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "test_context.db")
        yield ConversationContextManager(db_path)


def test_get_empty_context(manager):
    context = manager.get_context("conv-1")
    assert context.conversation_id == "conv-1"
    assert context.version == 0  # 未持久化时版本为 0
    assert context.task.intent is None


def test_save_and_load_context(manager):
    context = ConversationContext(conversation_id="conv-1")
    context.task.intent = "metadata_qa"
    context.task.tables = ["users"]
    context.recent_tables = ["users"]

    saved = manager.save_context(context)
    assert saved.version == 1  # 首次保存后版本为 1

    # 再次保存，版本递增
    saved2 = manager.save_context(saved)
    assert saved2.version == 2

    loaded = manager.get_context("conv-1")
    assert loaded.version == 2
    assert loaded.task.intent == "metadata_qa"
    assert loaded.task.tables == ["users"]
    assert loaded.recent_tables == ["users"]


def test_version_conflict_detection(manager):
    context = ConversationContext(conversation_id="conv-1")
    context.task.intent = "sql_generate"
    manager.save_context(context)  # 数据库版本变为 1

    # 模拟另一个会话持有者使用旧版本（version=0）保存
    stale = ConversationContext(conversation_id="conv-1", version=0)
    stale.task.intent = "sql_optimize"
    with pytest.raises(ContextConflictError):
        manager.save_context(stale, expected_version=0)


def test_update_task_and_restore(manager):
    manager.update_task(
        "conv-1",
        intent="sql_generate",
        sql="SELECT 1",
        database_connection_id="db-1",
        dialect="mysql",
    )
    task = manager.restore_task("conv-1")
    assert task is not None
    assert task.intent == "sql_generate"
    assert task.sql == "SELECT 1"
    assert task.database_connection_id == "db-1"


def test_resolve_reference(manager):
    context = ConversationContext(conversation_id="conv-1")
    context.recent_tables = ["orders", "users"]
    context.recent_sqls = ["SELECT * FROM users"]
    context.task.database_connection_id = "db-1"
    manager.save_context(context)

    assert manager.resolve_reference("conv-1", "table") == "users"
    assert manager.resolve_reference("conv-1", "tables") == ["orders", "users"]
    assert manager.resolve_reference("conv-1", "sql") == "SELECT * FROM users"
    assert manager.resolve_reference("conv-1", "database") == "db-1"


def test_concurrent_updates_same_conversation(manager):
    """同一会话并发原子更新应串行化，不出现版本冲突。"""
    errors = []

    def worker(i):
        try:
            def updater(context):
                context.task.requirement = f"query-{i}"

            manager.update_context_atomically("conv-1", updater)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    final = manager.get_context("conv-1")
    assert final.version == 5  # 5 次原子更新，版本从 0 递增到 5


def test_concurrent_read_modify_write_detects_conflict(manager):
    """非原子方式的并发「读取-修改-写入」应被乐观锁正确检测。"""
    manager.update_task("conv-1", intent="sql_generate")

    context_a = manager.get_context("conv-1")
    context_b = manager.get_context("conv-1")

    context_a.task.requirement = "A"
    manager.save_context(context_a)

    # context_b 基于旧版本，保存时应抛出冲突
    context_b.task.requirement = "B"
    with pytest.raises(ContextConflictError):
        manager.save_context(context_b)


def test_clear_task_preserves_recent_entities(manager):
    context = ConversationContext(conversation_id="conv-1")
    context.task.intent = "metadata_qa"
    context.task.sql = "SELECT 1"
    context.recent_tables = ["users"]
    manager.save_context(context)

    cleared = manager.clear_task("conv-1")
    assert cleared.task.intent is None
    assert cleared.task.sql is None
    assert cleared.recent_tables == ["users"]
