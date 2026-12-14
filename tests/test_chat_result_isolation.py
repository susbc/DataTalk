"""切库、跨窗口变更和重复执行时，表格与 CSV 必须来自同一条有效回复。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from core.conversation.store import ConversationStore


@pytest.fixture
def result_page(tmp_path):
    def launch(*, legacy=False, truncated=False, live=False):
        store = ConversationStore(str(tmp_path / "chat.db"))
        target = "live:mysql" if live else "orders"
        cid = store.create_conversation(database_id=target)
        meta = {"database_connection_id": target}
        if live:
            meta.update(db_target=target, execution_allowed=True)
        mid = store.add_message(
            cid, "assistant", sql="SELECT 1", status="success",
            meta={} if legacy else meta,
        )
        generator = Mock()
        generator.execute_sql.return_value = {
            "status": "success", "data": [{"value": "orders-only"}], "row_count": 1,
            "truncated": truncated,
        }
        download = Mock()
        app = AppTest.from_string("""
import streamlit as st
from unittest.mock import patch
from app.pages.chat import show_chat
from app.state import init_session_state
init_session_state()
with (
    patch("app.pages.chat._db_choices", return_value=st.session_state.graphs),
    patch("app.pages.chat.st.download_button", st.session_state.download),
    patch("app.pages.chat.st.rerun"),
):
    show_chat()
""")
        app.session_state["initialized"] = True
        app.session_state["current_conversation_id"] = cid
        targets = [{"id": "live:mysql", "name": "MySQL", "dialect": "mysql", "can_execute": True}]
        app.session_state["app_context"] = SimpleNamespace(
            conversation_store=store, sql_generator=generator,
            live_manager=SimpleNamespace(list_legacy_targets=lambda: targets),
        )
        app.session_state["graphs"] = [
            {"id": key, "name": key, "label": key, "dialect": "sqlite"}
            for key in ("orders", "products")
        ]
        app.session_state["download"] = download
        app.run()
        app.button(key=f"exec_{mid}").click().run()
        app.run()
        assert not app.exception and len(app.dataframe) == 1
        assert "orders-only" in download.call_args.kwargs["data"]
        download.reset_mock()
        return SimpleNamespace(
            app=app, cid=cid, mid=mid, store=store, generator=generator, download=download, targets=targets,
        )
    return launch


def _assert_result_discarded(page):
    assert not page.app.exception
    assert not page.app.dataframe
    page.download.assert_not_called()
    assert page.mid not in page.app.session_state["chat_exec_results"]


@pytest.mark.parametrize("legacy", [False, True])
def test_switching_knowledge_base_clears_result_and_download(result_page, legacy):
    page = result_page(legacy=legacy)
    page.app.selectbox(key=f"db_sel_{page.cid}").select("products").run()
    assert page.store.get_conversation(page.cid)["database_id"] == "products"
    _assert_result_discarded(page)


def test_unavailable_target_cannot_show_previous_rows(result_page):
    page = result_page()
    page.app.session_state["graphs"] = []
    page.app.run()
    assert page.app.button(key=f"exec_{page.mid}").disabled
    _assert_result_discarded(page)


@pytest.mark.parametrize("change", ["graph", "unavailable", "disabled"])
def test_live_result_is_withdrawn_after_switch_or_loss_of_access(result_page, change):
    page = result_page(live=True)
    if change == "graph":
        page.app.selectbox(key=f"live_db_sel_{page.cid}").select("不直连（使用知识库）")
    elif change == "unavailable":
        page.targets.clear()
    else:
        page.targets[0]["can_execute"] = False
    page.app.run()
    assert page.app.button(key=f"exec_{page.mid}").disabled
    _assert_result_discarded(page)


@pytest.mark.parametrize("change", ["replace", "delete", "failure", "new_result"])
def test_other_window_invalidates_cached_result(result_page, change):
    page = result_page()
    other = ConversationStore(page.store._path)
    if change == "delete":
        other.delete_conversation(page.cid)
    elif change == "replace":
        other.replace_last_assistant(page.cid, page.mid, content="", sql="SELECT 2")
    elif change == "new_result":
        other.update_message_result(page.mid, "executed", row_count=42)
    else:
        other.update_message_result(page.mid, "execute_failed", error="failed")
    page.app.run()
    _assert_result_discarded(page)


def test_same_numeric_message_id_in_different_store_cannot_reuse_download(result_page, tmp_path):
    page = result_page()
    other = ConversationStore(str(tmp_path / "other.db"))
    cid = other.create_conversation(database_id="orders")
    assert other.add_message(cid, "assistant", sql="SELECT 1", status="executed") == page.mid
    page.app.session_state["current_conversation_id"] = cid
    page.app.session_state["app_context"].conversation_store = other
    page.app.run()
    _assert_result_discarded(page)


def test_truncated_export_makes_the_row_limit_visible(result_page):
    page = result_page(truncated=True)
    assert any("CSV" in warning.value and "1" in warning.value for warning in page.app.warning)


def test_reexecution_serializes_the_new_rows(result_page):
    page = result_page()
    page.generator.execute_sql.return_value["data"] = [{"value": "new-rows"}]
    page.app.button(key=f"exec_{page.mid}").click().run()
    page.app.run()
    assert not page.app.exception
    csv = page.download.call_args.kwargs["data"]
    assert "new-rows" in csv and "orders-only" not in csv
