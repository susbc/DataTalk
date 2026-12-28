"""同形整数和文本知识库 ID 经 SQLite 持久化、切换和旧库升级后仍须隔离。"""
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.pages import chat, history
from core.conversation.context_manager import ContextConflictError
from core.conversation.store import ConversationStore
from core.history.sqlite_client import SQLiteClient, delete_history_snapshot
from core.memory import build_memory_context
from tests import test_chat_correctness as chat_helpers

conversation = chat_helpers.conversation
ui = chat_helpers.ui


def test_graph_choices_keep_zero_and_exclude_reserved_live_targets(monkeypatch):
    monkeypatch.setattr(chat, "NEO4J_ENABLED", True)
    monkeypatch.setattr("core.lineage.list_knowledge_bases", lambda client: [
        {"id": key, "name": key} for key in (False, 0, "0", 1.0, "live:sqlite:orders", " ")
    ])
    ctx = SimpleNamespace(neo4j_client=SimpleNamespace(driver=True))
    choices = chat._choices_by_label(chat._db_choices(ctx))
    assert [item["id"] for item in choices.values()] == [0, "0"]
    assert type(next(iter(choices.values()))["id"]) is int


def test_duplicate_display_names_cannot_hide_a_target():
    choices = chat._choices_by_label([
        {"label": "同名", "id": value} for value in [0, "0", "'0'"]
    ] + [{"label": "同名 [0]", "id": "another"}])
    assert [row["id"] for row in choices.values()] == [0, "0", "'0'", "another"]


@pytest.mark.parametrize("original,other", [(0, "0"), ("0", 0), (42, "42"), (-1, "-1")])
def test_memory_and_pending_writes_are_scoped_to_typed_id(conversation, original, other):
    ctx, store, cid, _ = conversation
    service = ctx.agent_service
    manager = service.context_manager
    cid = store.bind_or_create(cid, original)
    meta = {"database_connection_id": original}
    turn = dict(question="原问题", title="订单", content="原回答", sql="SELECT 1",
                status="success", error=None, thinking=None, meta=meta)
    assert store.append_turn(cid, 0, database_id=other, **turn) is None
    mid = store.append_turn(cid, 0, database_id=original, **turn)
    assert mid and store.update_memory(cid, "原库摘要", ["原口径"])
    manager.update_task(cid, database_connection_id=original)
    assert manager.restore_task(cid).database_connection_id == original

    reopened = ConversationStore(store._path)
    assert reopened.get_message(mid)["conversation_database_id"] == original
    assert reopened.message_result_scopes([mid])[mid][1] == original
    assert "原库摘要" in build_memory_context(reopened, cid, database_id=original)
    assert not build_memory_context(reopened, cid, database_id=other)
    assert "原问题" in service._load_recent_messages(cid, target_database_id=original)
    assert not service._load_recent_messages(cid, target_database_id=other)
    assert service._context_before(cid, mid + 1, original)["current_task"]["sql"] == "SELECT 1"
    assert not service._context_before(cid, mid + 1, other)
    assert not reopened.begin_message_execution(mid, "SELECT 1", expected_target=(cid, other))
    execution = reopened.begin_message_execution(mid, "SELECT 1", expected_target=(cid, original))
    assert execution

    reopened.set_database(cid, original)
    assert "原库摘要" in build_memory_context(reopened, cid)
    manager.update_task(cid, sql="SELECT 1")
    with pytest.raises(ValueError):
        reopened.set_database(cid, other)
    new_cid = reopened.bind_or_create(cid, other)
    assert new_cid != cid and not build_memory_context(store, new_cid)
    assert "原库摘要" in build_memory_context(store, cid)
    assert manager.restore_task(cid).sql == "SELECT 1"
    service.handle_message(
        user_query="继续", conversation_id=new_cid, target_database_id=other, defer_context_update=True,
    )
    snapshot = service.router.route.call_args.kwargs["context_snapshot"]
    assert snapshot["current_task"]["database_connection_id"] == other
    assert not snapshot["current_task"]["sql"] and not snapshot["has_recent_sql"]
    assert not store.update_message_result(mid, "executed", expected_target=(new_cid, other))
    with pytest.raises(ContextConflictError):
        manager.apply_response(new_cid, SimpleNamespace(context_update={"task": meta}), expected_reply_id=mid)
    assert reopened.bind_or_create(new_cid, original) not in (cid, new_cid, None)
    assert store.update_message_result(
        mid, "executed", expected_target=(cid, original), execution_id=execution,
    )


def test_old_text_columns_preserve_unambiguous_ids_and_require_reselection(tmp_path, ui, monkeypatch):
    path = tmp_path / "upgrade.db"
    seed = Path(__file__).resolve().parents[1] / "data" / "seed_history.sql"
    with sqlite3.connect(path) as db:
        db.executescript(seed.read_text(encoding="utf-8"))
        db.executescript("""
            ALTER TABLE sql_generation_history ADD COLUMN is_live_target INTEGER;
            ALTER TABLE sql_generation_history ADD COLUMN target_database_id TEXT;
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY, title TEXT DEFAULT '新会话', database_id TEXT, summary TEXT DEFAULT '',
                facts TEXT DEFAULT '[]', message_count INTEGER DEFAULT 0, created_at REAL, updated_at REAL
            );
        """)
        for key in ("0", "-1", "001", "orders"):
            db.execute("""INSERT INTO conversations (id, database_id, summary, created_at, updated_at)
                          VALUES (?, ?, '原摘要', 1, 1)""", (key, key))
            db.execute("""INSERT INTO sql_generation_history
                          (session_id, user_query, generated_sql, sql_dialect, is_live_target,
                           target_database_id, validation_status, execution_status)
                          VALUES ('test', '原问题', 'SELECT 1', 'sqlite', 0, ?, 'success', 'success')""", (key,))

    store = ConversationStore(str(path))
    client = SQLiteClient(str(path))
    assert client.connect()
    try:
        monkeypatch.setattr(history, "st", ui)
        records = {r["target_database_id"]: r for r in client.get_history_list(session_id="test")}
        for key in ("orders", "001"):
            assert store.get_conversation(key)["database_id"] == key
            assert "原摘要" in build_memory_context(store, key)
            rows = client.get_successful_history_for_few_shot(target_database_id=key)
            assert [r["id"] for r in rows] == [records[key]["id"]]
        for key in ("0", "-1"):
            record = records[key]
            assert record["target_database_id_ambiguous"]
            assert store.get_conversation(key)["database_id_ambiguous"]
            assert not build_memory_context(store, key)
            for target in (key, int(key)):
                assert not client.get_successful_history_for_few_shot(target_database_id=target)
            history._open_in_chat(store, client.get_history_detail(record["id"]))
            preview = ui.session_state.current_conversation_id
            assert store.get_conversation(preview)["database_id"] is None
            assert store.get_messages(preview)[-1]["meta"]["history_preview"]
            assert delete_history_snapshot(client, record)
            with pytest.raises(ValueError):
                store.set_database(key, int(key))
            selected = store.bind_or_create(key, int(key))
            assert selected and selected != key
            assert ConversationStore(str(path)).get_conversation(selected)["database_id"] == int(key)
            assert store.get_conversation(key)["database_id_ambiguous"]
            assert store.get_memory(key)["summary"] == "原摘要"
            assert not build_memory_context(store, key) and not build_memory_context(store, selected)
    finally:
        client.close()


def test_history_snapshot_rejects_id_type_change(tmp_path):
    client = SQLiteClient(str(tmp_path / "history.db"))
    assert client.connect()
    try:
        hid = client.save_sql_history("查询", "SELECT 1", session_id="test", target_database_id=0)
        record = client.get_history_detail(hid)
        assert record["target_database_id"] == 0
        assert not delete_history_snapshot(client, dict(record, target_database_id="0"))
        assert delete_history_snapshot(client, record)
    finally:
        client.close()
