"""执行前复核窗口和目标。超时后不接受迟到的查询结果。"""
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from core.chain.sql_chain import SQLGenerationChain
from core.conversation.store import ConversationStore
from core.history.sqlite_client import SQLiteClient
from core.live_db.manager import LiveDbError, LiveDbManager, _driver_timeout
from core.sql.generator import SQLGenerator


@pytest.fixture
def db(tmp_path):
    client = SQLiteClient(str(tmp_path / "history.db"))
    assert client.connect()
    try:
        yield client
    finally:
        client.close()


def _history(client, target):
    row = client.save_sql_history(
        "统计订单",
        "SELECT 1",
        session_id="window-A",
        target_database_id=target,
        validation_status="success",
        sql_dialect="sqlite",
    )
    assert row is not None
    return row


def _chat(store, cid, generator, ids, window="window-A"):
    app = AppTest.from_string("""
import streamlit as st
from unittest.mock import patch
from app.pages.chat import show_chat
from app.state import init_session_state
init_session_state()
with (
    patch("app.pages.chat._db_choices", return_value=st.session_state.choices),
    patch("app.pages.chat.st.download_button", st.session_state.download),
    patch("app.pages.chat.st.rerun"),
):
    show_chat()
""")
    app.session_state["initialized"] = True
    app.session_state["session_id"] = window
    app.session_state["current_conversation_id"] = cid
    app.session_state["app_context"] = SimpleNamespace(
        conversation_store=store,
        sql_generator=generator,
        live_manager=None,
    )
    app.session_state["choices"] = [
        {"id": key, "name": f"库{i}", "label": f"库{i}", "dialect": "sqlite"}
        for i, key in enumerate(ids)
    ]
    app.session_state["download"] = Mock()
    app.run()
    assert not app.exception
    return app


def test_rejected_window_preserves_success(tmp_path, db):
    store = ConversationStore(str(tmp_path / "chat.db"))
    cid = store.create_conversation(database_id="demo")
    row = _history(db, "demo")
    mid = store.add_message(
        cid,
        "assistant",
        sql="SELECT 1",
        status="success",
        meta={
            "database_connection_id": "demo",
            "history_id": row,
            "allowed_tables": [],
            "user_query": "统计订单",
        },
    )
    generator = SQLGenerator(None, None, SQLGenerationChain(None), db_client=db)
    a = _chat(store, cid, generator, ["demo"])
    a.button(key=f"exec_{mid}").click().run()
    a.run()
    assert not a.exception and len(a.dataframe) == 1
    before = store.get_message(mid)
    assert before["status"] == "executed"
    b = _chat(store, cid, generator, ["demo"], "window-B")
    button = b.button(key=f"exec_{mid}")
    assert button.disabled
    a.run()
    assert not a.exception and not b.exception
    assert db.get_history_detail(row)["execution_status"] == "success"
    after = store.get_message(mid)
    assert (after["status"], len(a.dataframe)) == ("executed", 1)
    assert after["meta"]["_execution_id"] == before["meta"]["_execution_id"]

    # 聊天与历史独立保留。历史被清理后，即使是原窗口也不能重放缺少来源的 SQL。
    assert db.delete_history(row, expected_sql="SELECT 1")
    a.run()
    assert not a.exception and a.button(key=f"exec_{mid}").disabled
    reserve = Mock(return_value=True)
    result = generator.execute_sql(
        "SELECT 1", session_id="window-A", history_id=row,
        expected_database_id="demo", before_execute=reserve,
    )
    assert result["status"] == "error"
    reserve.assert_not_called()
    assert store.get_message(mid) == after


def test_mysql_receives_query_timeout():
    live = Mock()
    live.execute.return_value = ([], False)
    generator = SQLGenerator(
        None,
        None,
        SQLGenerationChain(None),
        live_manager=live,
        config={"sql_query_timeout_ms": 2500},
    )
    result = generator.execute_sql(
        "SELECT COUNT(*) FROM orders",
        allowed_tables=["orders"],
        execution_target="live:mysql",
    )
    assert result["status"] == "success"
    args, kwargs = live.execute.call_args
    sql = args[1] if len(args) > 1 else kwargs["sql"]
    assert "MAX_EXECUTION_TIME(2500)" in sql.upper()
    assert kwargs["timeout_ms"] == 2500


@pytest.mark.parametrize(("window", "selected"), [("window-B", 0), (None, 0), ("window-A", "0")])
def test_changed_scope_is_rejected_before_reserving_execution(db, window, selected):
    row = _history(db, 0)
    generator = SQLGenerator(None, None, SQLGenerationChain(None), db_client=db)
    reserve = Mock(return_value=True)
    result = generator.execute_sql(
        "SELECT 1", history_id=row, session_id=window,
        expected_database_id=selected, before_execute=reserve,
    )
    assert result["status"] == "error"
    reserve.assert_not_called()
    assert db.get_history_detail(row)["execution_status"] == "pending"


@pytest.mark.parametrize("blocked", ["connect", "execute", "fetch"])
def test_live_timeout_disposes_late_connection_and_stops_remaining_work(blocked):
    live = LiveDbManager(environ={}, connection_store=Mock())
    live.is_configured = Mock(return_value=True)
    conn = Mock()
    cursor = conn.exec_driver_sql.return_value
    cursor.keys.return_value = ["value"]
    release, finished = Event(), Event()

    def pause(point):
        if blocked == point:
            assert release.wait(3)

    @contextmanager
    def connect(dialect):
        try:
            pause("connect")
            yield conn, None
        finally:
            finished.set()

    live._connection = connect
    conn.exec_driver_sql.side_effect = lambda *a, **kw: pause("execute") or cursor
    cursor.fetchmany.side_effect = lambda count: pause("fetch") or [(1,)]
    try:
        with pytest.raises(LiveDbError, match="查询超时"):
            live.execute("mysql", "SELECT 1", 5, timeout_ms=50)
        assert not finished.is_set()
    finally:
        release.set()
    assert finished.wait(2)
    conn.invalidate.assert_called_once()
    if blocked == "connect":
        conn.exec_driver_sql.assert_not_called()
    if blocked != "fetch":
        cursor.fetchmany.assert_not_called()


@pytest.mark.parametrize("previous", [0, 100, 2000])
def test_oracle_call_timeout_is_restored_on_error(previous):
    conn = Mock()
    driver = conn.connection.driver_connection
    driver.call_timeout = previous
    with pytest.raises(ValueError):
        with _driver_timeout(conn, "oracle", 500):
            assert driver.call_timeout == min(previous or 500, 500)
            raise ValueError
    assert driver.call_timeout == previous


@pytest.mark.parametrize("dialect", ["postgresql", "opengauss"])
def test_statement_timeout_is_transaction_local_and_never_raised(dialect):
    conn = Mock()
    with _driver_timeout(conn, dialect, 250):
        statement, params = conn.execute.call_args.args
        assert "set_config('statement_timeout'" in str(statement)
        assert "LEAST(NULLIF(" in str(statement)
        assert "true)" in str(statement)
        assert params == {"ms": 250}
