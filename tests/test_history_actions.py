"""执行历史在 Streamlit 重跑和并发更改中的操作目标。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from core.history.sqlite_client import SQLiteClient


@pytest.fixture
def db(tmp_path):
    client = SQLiteClient(str(tmp_path / "review2.db"))
    assert client.connect()
    try:
        yield client
    finally:
        client.close()


def history_app(db):
    app = AppTest.from_string("""
import streamlit as st
from unittest.mock import patch
from app.pages.history import show_history
with patch.object(st, 'rerun'):
    show_history()
""")
    app.session_state["app_context"] = SimpleNamespace(
        db_client=db, conversation_store=None, neo4j_client=None
    )
    app.run()
    assert not app.exception
    return app


@pytest.mark.parametrize("concurrent", [False, True])
def test_history_delete_stays_on_the_selected_record(db, concurrent):
    db.execute_update("DELETE FROM sql_generation_history", raise_on_error=True)
    a = db.save_sql_history("旧问题", "SELECT 1", session_id="A")
    app = history_app(db)
    delete = next(b for b in app.button if b.label == "删除")
    if concurrent:
        b = db.save_sql_history("新问题", "SELECT 2", session_id="B")
        db.execute_update(
            "UPDATE sql_generation_history SET created_at = '2000-01-01' WHERE id=:id",
            {"id": a},
            raise_on_error=True,
        )
        assert db.get_history_list()[0]["id"] == b
    delete.click().run()
    assert not app.exception
    remaining = [r["id"] for r in db.get_history_list()]
    assert remaining == ([b] if concurrent else [])


def test_history_join_does_not_follow_list_position(db):
    db.execute_update("DELETE FROM sql_generation_history", raise_on_error=True)
    db.save_sql_history("查询图书", "SELECT * FROM books")
    db.execute_update(
        "UPDATE sql_generation_history SET created_at='2000-01-01'", raise_on_error=True
    )
    db.save_sql_history("查询订单", "SELECT * FROM orders o JOIN clients c ON o.client_id=c.id")
    app = history_app(db)
    next(b for b in app.button if b.label == "提取&增强").click().run()
    assert any("orders" in m.value for m in app.markdown)
    next(b for b in app.button if b.label == "删除").click().run()
    app.run()
    assert not app.exception
    assert [r["user_query"] for r in db.get_history_list()] == ["查询图书"]
    assert not any("orders" in m.value for m in app.markdown)


def test_null_sql_must_still_match_before_deletion(db):
    record_id = db.save_sql_history("已补全", "SELECT 1")
    assert not db.delete_history(record_id, expected_sql=None)
    db.execute_update(
        "UPDATE sql_generation_history SET generated_sql=NULL WHERE id=:id",
        {"id": record_id},
        raise_on_error=True,
    )
    assert db.delete_history(record_id, expected_sql=None)


def test_confirm_join_revalidates_original_sql(db, monkeypatch):
    record_id = db.save_sql_history(
        "订单", "SELECT * FROM orders o JOIN clients c ON o.client_id=c.id"
    )
    app = history_app(db)
    graph = Mock()
    app.session_state["app_context"].neo4j_client = graph
    next(b for b in app.button if b.label == "提取&增强").click().run()
    # 页面已展开预览。在用户确认时，数据库中对应 ID 的 SQL 已变更。
    monkeypatch.setattr(
        db, "get_history_detail", Mock(return_value={"id": record_id, "generated_sql": "SELECT 1"})
    )
    next(b for b in app.button if b.label == "确认增强到知识图谱").click().run()
    assert not app.exception and app.warning
    assert not app.session_state["_history_join_previews"]
    assert not graph.mock_calls
