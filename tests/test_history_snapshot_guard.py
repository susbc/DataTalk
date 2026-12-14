"""用独立 SQLite 连接模拟读取历史后、实际使用前的并发变更。"""

import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from core.history.sqlite_client import SQLiteClient


@pytest.fixture
def pair(tmp_path):
    path = str(tmp_path / "history.db")
    a, b = SQLiteClient(path), SQLiteClient(path)
    assert a.connect() and b.connect()
    try:
        a.execute_update("DELETE FROM sql_generation_history", raise_on_error=True)
        yield a, b
    finally:
        a.close()
        b.close()


def test_sqlite_path_with_question_mark_does_not_initialize_other_file(tmp_path):
    prefix = tmp_path / "existing"
    with sqlite3.connect(prefix) as conn:
        conn.execute("CREATE TABLE important (id INTEGER PRIMARY KEY)")
    before = prefix.read_bytes()
    requested = tmp_path / "existing?archive.db"
    db = SQLiteClient(str(requested))
    try:
        assert db.connect()
        assert db.save_sql_history("测试", "SELECT 1")
        assert prefix.read_bytes() == before
        assert requested.is_file()
    finally:
        db.close()


def test_empty_session_cannot_read_other_sessions(pair):
    a, _ = pair
    a.save_sql_history("旧问题", "SELECT 1", session_id="other")
    assert a.get_history_list(session_id="") == []


def test_newly_saved_history_survives_clock_rollback(pair):
    a, b = pair
    a.history_max_records = 1
    b.save_sql_history("旧问题", "SELECT 1")
    b.execute_update(
        "UPDATE sql_generation_history SET created_at='2999-12-31 00:00:00'", raise_on_error=True
    )
    saved = a.save_sql_history("新问题", "SELECT 2")
    assert saved is not None
    assert [r["id"] for r in b.get_history_list()] == [saved]
    assert b.update_sql_execution(saved, "success")


@pytest.mark.parametrize("change", ["delete", "failed", "prune", "rewrite", "retarget"])
def test_revocation_during_embedding_cannot_reuse_old_sql(pair, change):
    pytest.importorskip("faiss")
    from core.embedding_factory import EmbeddingFactory
    from core.retrieval.bm25_tfidf import KnowledgeRetriever

    a, b = pair
    key = a.save_sql_history("历史示例", "SELECT 1", validation_status="success", target_database_id=0)
    assert a.update_sql_execution(key, "success")
    factory = EmbeddingFactory(provider="offline", dimensions=4)

    def embed(text):
        if text == "下一条":
            if change == "delete":
                assert b.delete_history(key, expected_sql="SELECT 1")
            elif change == "failed":
                assert b.update_sql_execution(key, "fail")
            elif change == "prune":
                b.history_max_records = 1
                assert b.save_sql_history("替代内容", "SELECT 2")
            elif change == "rewrite":
                assert b.execute_update("UPDATE sql_generation_history SET generated_sql='SELECT 2'") == 1
            else:
                assert b.execute_update("UPDATE sql_generation_history SET target_database_id='other'") == 1
        return np.ones(4, dtype=np.float32)

    factory.get_embedding = embed
    retriever = KnowledgeRetriever(embedding_factory=factory)
    retriever.bind_few_shot_history(
        a.get_successful_history_for_few_shot, capacity=100, dialect="sqlite", governed=False
    )
    assert retriever.retrieve_few_shot_examples("预热", target_database_id=0)[0]["id"] == key
    assert retriever.retrieve_few_shot_examples("下一条", target_database_id=0) == []
    assert retriever.history_records == []
    assert retriever.history_index is None


def _app(db):
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_string("""
import streamlit as st
from unittest.mock import patch
from app.pages.history import show_history
with patch.object(st, 'rerun'):
    show_history()
""")
    app.session_state["app_context"] = SimpleNamespace(
        db_client=db, conversation_store=Mock(), neo4j_client=None
    )
    app.session_state["session_id"] = "one"
    app.run()
    assert not app.exception
    return app


@pytest.mark.parametrize("action", ["删除", "在对话中打开"])
def test_history_action_checks_current_row_even_when_sql_matches(pair, monkeypatch, action):
    a, b = pair
    key = a.save_sql_history("旧问题", "SELECT 1", session_id="one", validation_status="success")
    app = _app(a)
    original = a.get_history_list

    def stale_list(*args, **kwargs):
        snapshot = original(*args, **kwargs)
        if action == "删除":
            assert b.execute_update("UPDATE sql_generation_history SET session_id='other'") == 1
        else:
            assert b.delete_history(key, expected_sql="SELECT 1")
        return snapshot

    monkeypatch.setattr(a, "get_history_list", stale_list)
    next(button for button in app.button if button.label == action).click().run()
    assert not app.exception
    if action == "删除":
        assert b.get_history_detail(key) is not None
    app.session_state["app_context"].conversation_store.create_conversation.assert_not_called()
    assert app.warning


def test_history_total_is_not_first_page_size(pair):
    a, _ = pair
    assert a.execute_update("""
        WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x < 101)
        INSERT INTO sql_generation_history
            (session_id, user_query, generated_sql, validation_status, execution_status)
        SELECT 's', '查询' || x, 'SELECT 1', 'success', CASE WHEN x=1 THEN 'success' ELSE 'pending' END
        FROM n
    """, raise_on_error=True) is not None
    app = _app(a)
    assert [metric.value for metric in app.metric] == ["101", "1", "100"]
    assert sum(button.label == "删除" for button in app.button) == 100
    app.number_input[0].set_value(2).run()
    assert not app.exception
    assert sum(button.label == "删除" for button in app.button) == 1
    assert any("`查询1`" in item.value for item in app.markdown)


def test_seed_respects_limit_without_pruning_existing_history_on_open(tmp_path):
    path = str(tmp_path / "small.db")
    first = SQLiteClient(path, history_max_records=3)
    second = SQLiteClient(path, history_max_records=1)
    try:
        assert first.connect()
        assert len(first.get_history_list()) == 3
        saved = first.save_sql_history("保留", "SELECT 1")
        assert second.connect()
        assert len(second.get_history_list()) == 3
        assert second.get_history_detail(saved)
    finally:
        first.close()
        second.close()


def test_clearing_demo_content_keeps_history_empty_after_reopen(pair):
    from core.history.sqlite_client import _BUSINESS_TABLES

    a, b = pair
    # 用户删除全部演示数据但保留应用表，重启不能重放示例。
    with sqlite3.connect(a.path) as conn:
        for name in _BUSINESS_TABLES:
            conn.execute(f'DROP TABLE "{name}"')
    assert b.connect()
    assert b.get_history_list() == []
    assert b.get_table_schema() == []
