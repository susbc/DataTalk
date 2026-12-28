"""每次执行的结果只能显示在原会话中，数值在展示和导出时都保持精确。"""
import csv
import io
from decimal import Decimal

import pytest

from core.conversation.store import ConversationStore
from core.history.sqlite_client import SQLiteClient
from tests import test_chat_result_isolation as chat_isolation

result_page = chat_isolation.result_page


@pytest.mark.parametrize("change", ["same_stats", "switch_back", "session", "unbound"])
def test_previous_execution_cannot_be_falsely_matched(result_page, change):
    page = result_page()
    other = ConversationStore(page.store._path)
    if change == "same_stats":
        old = other.get_message(page.mid)
        assert other.update_message_result(
            page.mid, "executed", row_count=old["row_count"], duration_ms=old["duration_ms"],
        )
    elif change == "switch_back":
        page.app.selectbox(key=f"db_sel_{page.cid}").select("products").run()
        assert page.app.session_state["current_conversation_id"] != page.cid
        page.app.session_state["current_conversation_id"] = page.cid
    elif change == "session":
        page.app.session_state["session_id"] = "another-session"
    elif change == "unbound":
        del page.app.session_state["chat_exec_results"][page.mid]["_scope"]
    page.app.run()
    chat_isolation._assert_result_discarded(page)


def test_slow_query_cannot_overwrite_a_later_execution(result_page):
    page = result_page()
    other = ConversationStore(page.store._path)

    def delayed(**kwargs):
        assert other.update_message_result(page.mid, "executed", row_count=78, duration_ms=11)
        return {"status": "success", "data": [{"value": "obsolete"}], "row_count": 1}

    page.generator.execute_sql.side_effect = delayed
    page.app.button(key=f"exec_{page.mid}").click().run()
    assert other.get_message(page.mid)["row_count"] == 78
    chat_isolation._assert_result_discarded(page)
    page.app.run()
    chat_isolation._assert_result_discarded(page)


def test_switching_chats_disposes_the_previous_rows_and_csv(result_page):
    page = result_page()
    page.app.session_state["current_conversation_id"] = page.store.create_conversation(database_id="orders")
    page.app.run()
    chat_isolation._assert_result_discarded(page)
    page.app.session_state["current_conversation_id"] = page.cid
    page.app.run()
    chat_isolation._assert_result_discarded(page)


def test_only_the_latest_execution_may_finish_and_feedback_does_not_invalidate_it(result_page):
    page = result_page()
    other = ConversationStore(page.store._path)
    target = (page.cid, "orders")
    first = page.store.begin_message_execution(page.mid, "SELECT 1", expected_target=target)
    second = other.begin_message_execution(page.mid, "SELECT 1", expected_target=target)
    assert first and second and first != second
    page.store.set_feedback(page.mid, 1)
    assert not page.store.update_message_result(page.mid, "execute_failed", execution_id=first)
    assert other.update_message_result(page.mid, "executed", row_count=12, execution_id=second)
    assert not page.store.update_message_result(page.mid, "executed", row_count=8, execution_id=first)
    msg = page.store.get_message(page.mid)
    assert msg["row_count"] == 12 and msg["feedback"] == 1
    assert msg["meta"]["database_connection_id"] == "orders"
    assert "orders-only" not in str(msg)


def test_failed_reexecution_retires_the_previous_download(result_page):
    page = result_page()
    page.generator.execute_sql.side_effect = RuntimeError("private driver message")
    page.app.button(key=f"exec_{page.mid}").click().run()
    assert not page.app.exception
    page.app.run()
    assert page.app.error and "private driver message" not in page.app.error[0].value
    assert not page.app.dataframe
    page.download.assert_not_called()
    msg = page.store.get_message(page.mid)
    assert msg["status"] == "execute_failed" and "private driver message" not in str(msg)


def test_values_keep_their_precision_in_display_and_csv(result_page):
    page = result_page()
    values = [
        {"id": 9007199254740993, "balance": Decimal("999999999999999.99000"), "price": 1.25, "count": 2},
        {"id": -9007199254740993, "balance": Decimal("5.00"), "price": 4.5, "count": 3},
        {"id": None, "balance": None, "price": None, "count": None},
    ]
    page.generator.execute_sql.return_value = {"status": "success", "data": values, "row_count": 3}
    page.app.button(key=f"exec_{page.mid}").click().run()
    page.app.run()
    assert not page.app.exception
    frame = page.app.dataframe[0].value
    assert frame["id"].tolist() == ["9007199254740993", "-9007199254740993", None]
    assert frame["balance"].tolist() == ["999999999999999.99000", "5.00", None]
    assert frame["price"][0] == 1.25 and frame["count"][1] == 3
    assert frame.iloc[2].isna().all()
    assert isinstance(values[0]["id"], int) and isinstance(values[0]["balance"], Decimal)
    rows = list(csv.reader(io.StringIO(page.download.call_args.kwargs["data"])))
    assert rows == [
        ["id", "balance", "price", "count"],
        ["9007199254740993", "999999999999999.99000", "1.25", "2"],
        ["-9007199254740993", "5.00", "4.5", "3"],
        ["", "", "", ""],
    ]


def test_query_and_limited_query_preserve_the_same_duplicate_columns(tmp_path):
    client = SQLiteClient(str(tmp_path / "query.db"))
    assert client.connect()
    try:
        sql = "SELECT 1 AS id, 2 AS id, 3 AS id_2"
        rows, _ = client.execute_query_limited(sql, max_rows=3)
        assert client.execute_query(sql) == rows == [{"id": 1, "id_3": 2, "id_2": 3}]
    finally:
        client.close()
