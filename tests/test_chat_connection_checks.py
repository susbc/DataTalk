"""打开会话时只检测当前绑定，普通 Streamlit 交互不触发网络请求。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest
from streamlit.testing.v1 import AppTest

from core.conversation.store import ConversationStore
from core.live_db import DatabaseConfigStore, LiveDbError, LiveDbManager
from core.live_db.manager import LiveDbProbeBusy, LiveDbProbeTimeout
from core.live_db.probe_worker import run_driver
from core.utils.deadline import DeadlineRunner

ORDERS = "live:mysql"
SALES = "live:oracle"


def _launch(ctx, cid=None):
    app = AppTest.from_string("""
import streamlit as st
from app.pages.chat import show_chat
from app.sidebar import _render_conversation_list
from app.state import prepare_database_catalog

catalog = prepare_database_catalog(st.session_state.app_context)
with st.sidebar:
    _render_conversation_list(st.text_input('搜索会话', key='conv_search'), catalog)
if st.session_state.get("active_nav", "SQL 对话") == "SQL 对话":
    show_chat(catalog)
""", default_timeout=15)
    app.session_state["app_context"] = ctx
    app.session_state["current_conversation_id"] = cid
    app.session_state["initialized"] = True
    app.session_state["chat_exec_results"] = {}
    return app.run()


def _labels(app):
    assert not app.exception
    return [m.value for m in app.sidebar.markdown if 'class="dt-conv-target ' in m.value]


@pytest.fixture
def chats(tmp_path, monkeypatch):
    store = ConversationStore(str(tmp_path / "chats.db"))
    env = {"LIVE_DB_MYSQL_URL": "mysql+pymysql://reader:private-one@db.test/orders",
           "LIVE_DB_ORACLE_URL": "oracle+oracledb://reader:private-two@db.test/sales"}
    manager = LiveDbManager(environ=env, connection_store=DatabaseConfigStore(tmp_path / "config.json"))
    probe = Mock(return_value=None)
    monkeypatch.setattr(manager, "check_target_connection", probe)
    ctx = SimpleNamespace(conversation_store=store, live_manager=manager)
    orders, sales = manager.target_revision(ORDERS), manager.target_revision(SALES)
    first = store.create_conversation("库存明细", ORDERS, target_revision=orders)
    second = store.create_conversation("月度统计", ORDERS, target_revision=orders)
    other = store.create_conversation("销售明细", SALES, target_revision=sales)
    old = store.create_conversation("改指前", ORDERS, target_revision="previous", database_name="原库")
    graph = store.create_conversation("知识图谱", "livedb:orders:snapshot", database_name="图谱库")
    draft = store.create_conversation()
    return SimpleNamespace(ctx=ctx, store=store, env=env, manager=manager, probe=probe, orders=orders, sales=sales,
                           first=first, second=second, other=other, old=old, graph=graph, draft=draft)


def test_only_opening_an_eligible_chat_probes_its_connection(chats):
    c = chats
    app = _launch(c.ctx)
    assert sum("未检测" in label for label in _labels(app)) == 3
    for cid in [c.graph, c.old, c.draft]:
        app.button(key=f"conv_{cid}").click().run()
    c.probe.assert_not_called()

    app.button(key=f"conv_{c.first}").click().run()
    labels = _labels(app)
    assert sum("连接正常" in label for label in labels) == 2
    assert any("Oracle" in label and "未检测" in label for label in labels)
    assert any("原库" in label and "已失效" in label for label in labels)
    assert "上次检测" in app.button(key=f"conv_{c.first}").help
    assert "private-" not in str(labels)
    app.run()
    app.button(key=f"menu_{c.first}").click().run()
    app.text_input(key="conv_search").set_value("销售").run()
    assert len(_labels(app)) == 1 and "未检测" in _labels(app)[0]
    app.text_input(key="conv_search").set_value("").run()
    c.probe.assert_called_once_with(ORDERS, expected_revision=c.orders)

    # 重新点击当前会话、打开同库另一会话和不同连接的会话各检测一次。
    for cid in [c.first, c.second, c.other]:
        app.button(key=f"conv_{cid}").click().run()
    assert c.probe.call_args_list == [call(ORDERS, expected_revision=c.orders)] * 3 + [
        call(SALES, expected_revision=c.sales)
    ]
    assert sum("连接正常" in label for label in _labels(app)) == 3
    assert sum("未检测" in label for label in _labels(_launch(c.ctx))) == 3
    assert c.probe.call_count == 4


def test_failure_is_read_only_and_retry_updates_same_binding_in_place(chats):
    c = chats
    mid = c.store.add_message(c.first, "assistant", sql="SELECT 1", status="success", meta={
        "database_connection_id": ORDERS, "db_target": ORDERS, "target_revision": c.orders,
        "execution_allowed": True,
    })
    before = c.store.get_conversation(c.first)
    c.probe.side_effect = [LiveDbError("private-one@db.test"), None, TimeoutError("private-two")]
    app = _launch(c.ctx, c.first)
    assert sum("连接失败" in label for label in _labels(app)) == 2
    assert app.chat_input[0].disabled and app.button(key=f"exec_{mid}").disabled
    assert app.button(key=f"regen_{mid}").disabled and app.code[0].value == "SELECT 1"
    assert not any("private-" in item.value for item in [*app.warning, *app.caption, *app.markdown])
    app.run()
    assert c.probe.call_count == 1
    app.button(key="chat_check_connection").click().run()
    assert sum("连接正常" in label for label in _labels(app)) == 2
    assert not app.chat_input[0].disabled and not app.button(key=f"exec_{mid}").disabled
    assert c.probe.call_count == 2 and not app.warning
    app.button(key="chat_check_connection").click().run()
    assert app.chat_input[0].disabled and c.probe.call_count == 3
    assert sum("检测超时" in label for label in _labels(app)) == 2
    assert c.store.get_conversation(c.first) == before
    assert app.session_state["current_conversation_id"] == c.first


@pytest.fixture
def blocked(chats):
    """只挂起第一次检测。即使页面错误地等待了检测，也会在有限时间内退出。"""
    release = Event()

    def slow(*args, **kwargs):
        if chats.probe.call_count == 1:
            release.wait(4)
            raise LiveDbProbeTimeout("private-one")

    chats.probe.side_effect = slow
    try:
        yield release
    finally:
        release.set()


def test_history_renders_before_probe_finishes_and_reruns_do_not_restart_it(chats, blocked, monkeypatch):
    c = chats
    graphs = Mock(return_value=[])
    monkeypatch.setattr("app.database_catalog.load_graph_choices", graphs)
    mid = c.store.add_message(c.first, "assistant", sql="SELECT 1", status="success", meta={
        "database_connection_id": ORDERS, "db_target": ORDERS, "target_revision": c.orders,
        "execution_allowed": True,
    })
    app = _launch(c.ctx, c.first)
    assert sum("检测中" in label for label in _labels(app)) == 2
    assert app.chat_input[0].disabled and app.button(key=f"exec_{mid}").disabled
    assert app.button(key=f"regen_{mid}").disabled and app.code[0].value == "SELECT 1"
    pending = app.session_state["_pending_live_check"]
    assert not pending.future.done()
    app.button(key=f"conv_{c.first}").click().run()
    app.button(key=f"menu_{c.first}").click().run()
    app.run()
    assert len(app.get("component_instance")) == 1
    assert app.session_state["_pending_live_check"] is pending and not pending.future.done()
    graphs.assert_called_once()
    c.probe.assert_called_once_with(ORDERS, expected_revision=c.orders)

    blocked.set()
    pending.future.result(timeout=2)
    app.run()
    assert not app.get("component_instance") and "_pending_live_check" not in app.session_state
    graphs.assert_called_once()
    assert sum("检测超时" in label for label in _labels(app)) == 2
    assert app.chat_input[0].disabled and app.button(key=f"exec_{mid}").disabled
    assert c.probe.call_count == 1
    c.probe.side_effect = [LiveDbProbeBusy("private-one"), None]
    app.button(key="chat_check_connection").click().run()
    assert sum("检测繁忙" in label for label in _labels(app)) == 2
    assert app.chat_input[0].disabled and not any("private-" in item.value for item in app.warning)
    app.button(key="chat_check_connection").click().run()
    assert sum("连接正常" in label for label in _labels(app)) == 2
    assert not app.chat_input[0].disabled and not app.button(key=f"exec_{mid}").disabled


def test_out_of_order_result_cannot_replace_a_fresh_check_after_switching_back(chats, blocked):
    c = chats
    app = _launch(c.ctx, c.first)
    pending = app.session_state["_pending_live_check"]
    app.button(key=f"conv_{c.other}").click().run()
    assert pending.request.cancelled.is_set()
    app.session_state["_pending_live_check"].future.result(timeout=2)
    app.run()
    assert sum("连接正常" in label for label in _labels(app)) == 1
    assert app.chat_input[0].key == f"chat_prompt_{c.other}"
    app.button(key=f"conv_{c.first}").click().run()
    assert app.chat_input[0].key == f"chat_prompt_{c.first}"
    assert not pending.future.done()
    blocked.set()
    pending.future.result(timeout=2)
    app.run()
    assert sum("连接正常" in label for label in _labels(app)) == 3
    assert not app.chat_input[0].disabled and c.probe.call_count == 3


def test_switch_to_same_target_shares_only_the_inflight_check(chats, blocked):
    c = chats
    c.store.add_message(c.first, "user", content="第一段历史")
    c.store.add_message(c.second, "user", content="第二段历史")
    app = _launch(c.ctx, c.first)
    pending = app.session_state["_pending_live_check"]
    app.button(key=f"conv_{c.second}").click().run()
    assert app.session_state["_pending_live_check"] is pending
    assert pending.cid == c.second and not pending.request.cancelled.is_set()
    assert any("第二段历史" in m.value for m in app.markdown)
    assert not any("第一段历史" in m.value for m in app.markdown)
    blocked.set()
    pending.future.result(timeout=2)
    app.run()
    assert sum("检测超时" in label for label in _labels(app)) == 2
    assert app.chat_input[0].disabled and c.probe.call_count == 1


def test_rapid_switches_cancel_intermediate_checks_before_connecting(chats, blocked, monkeypatch):
    c = chats
    app = _launch(c.ctx, c.first)
    first = app.session_state["_pending_live_check"]
    # 拉长中间几次的延迟，不依赖测试机的页面渲染速度。
    monkeypatch.setattr("app.connection_check._SWITCH_DELAY", 3)
    skipped = []
    for cid in [c.other, c.second, c.other, c.first]:
        app.button(key=f"conv_{cid}").click().run()
        skipped.append(app.session_state["_pending_live_check"])
    monkeypatch.setattr("app.connection_check._SWITCH_DELAY", 0.02)
    app.button(key=f"conv_{c.other}").click().run()
    app.session_state["_pending_live_check"].future.result(timeout=2)
    app.run()
    assert all(p.future.result(timeout=1) is None for p in skipped)
    assert first.request.cancelled.is_set() and not first.future.done()
    assert not app.chat_input[0].disabled and not app.get("component_instance")
    assert c.probe.call_args_list == [call(ORDERS, expected_revision=c.orders), call(SALES, expected_revision=c.sales)]


@pytest.mark.parametrize("leave", ["graph", "page", "delete", "reset"])
def test_leaving_live_chat_cancels_its_check(chats, blocked, leave):
    c = chats
    app = _launch(c.ctx, c.first)
    pending = app.session_state["_pending_live_check"]
    if leave == "graph":
        app.session_state["current_conversation_id"] = c.graph
    elif leave == "page":
        app.session_state["active_nav"] = "数据库配置管理"
    elif leave == "delete":
        c.store.delete_conversation(c.first)
    else:
        app.session_state["initialized"] = False
    app.run()
    assert pending.request.cancelled.is_set()
    assert "_pending_live_check" not in app.session_state
    assert not app.exception and not app.get("component_instance")
    blocked.set()
    assert pending.future.result(timeout=2) is None


@pytest.fixture
def occupied(chats, monkeypatch):
    """实际调度器只有一个名额，先让另一个请求占用。"""
    runner = DeadlineRunner("test-live-check", 1)
    monkeypatch.setattr("core.live_db.manager._probe_calls", runner)
    chats.probe.side_effect = LiveDbManager.check_target_connection.__get__(chats.manager)
    monkeypatch.setattr(chats.manager, "_check_driver", lambda *_: None)
    monkeypatch.setattr("core.live_db.probe.run_isolated_probe", run_driver)
    create = MagicMock()
    monkeypatch.setattr("sqlalchemy.create_engine", create)
    entered, release = Event(), Event()

    def occupy(_):
        entered.set()
        release.wait(4)

    with ThreadPoolExecutor(max_workers=1) as pool:
        holding = pool.submit(runner.run, occupy, 5)
        try:
            assert entered.wait(2)
            yield release, create
        finally:
            release.set()
            holding.result(timeout=2)


def test_current_chat_automatically_uses_freed_slot_but_old_waiter_does_not(chats, occupied):
    c = chats
    release, create = occupied
    app = _launch(c.ctx, c.first)
    old = app.session_state["_pending_live_check"]
    assert old.request.waiting.wait(1)
    app.button(key=f"conv_{c.other}").click().run()
    assert old.future.result(timeout=1) is None
    current = app.session_state["_pending_live_check"]
    assert current.request.waiting.wait(1)
    app.run()
    assert app.chat_input[0].disabled and any("自动检测" in item.value for item in app.caption)
    create.assert_not_called()
    release.set()
    current.future.result(timeout=2)
    app.run()
    create.assert_called_once()
    assert create.call_args.args[0].database == "sales"
    assert "连接正常" in app.button(key=f"conv_{c.other}").help
    assert not app.chat_input[0].disabled and not app.get("component_instance")
    assert c.probe.call_count == 2


def test_waiting_check_does_not_sign_in_with_rotated_credentials(chats, occupied):
    c = chats
    release, create = occupied
    app = _launch(c.ctx, c.first)
    pending = app.session_state["_pending_live_check"]
    assert pending.request.waiting.wait(1)
    c.env["LIVE_DB_MYSQL_URL"] = c.env["LIVE_DB_MYSQL_URL"].replace("private-one", "rotated")
    assert c.manager.target_revision(ORDERS) == c.orders
    release.set()
    pending.future.result(timeout=2)
    create.assert_not_called()
    app.run()
    assert "连接正常" in app.button(key=f"conv_{c.first}").help
    create.assert_called_once()


def test_capacity_exhaustion_stops_waiting_at_the_original_deadline(chats, occupied, monkeypatch):
    _, create = occupied
    monkeypatch.setattr("app.connection_check.PROBE_TIMEOUT_SECONDS", 0.2)
    app = _launch(chats.ctx, chats.first)
    pending = app.session_state["_pending_live_check"]
    assert pending.future.result(timeout=1).status == "检测繁忙"
    app.run()
    assert sum("检测繁忙" in label for label in _labels(app)) == 2
    assert app.chat_input[0].disabled and not app.get("component_instance")
    create.assert_not_called()
    assert chats.probe.call_count == 1


def test_pending_result_is_discarded_when_the_connection_id_is_reused(chats, blocked):
    c = chats
    app = _launch(c.ctx, c.first)
    pending = app.session_state["_pending_live_check"]
    c.env["LIVE_DB_MYSQL_URL"] = "mysql+pymysql://reader@db.test/other"
    blocked.set()
    pending.future.result(timeout=2)
    app.run()
    assert sum("已失效" in label for label in _labels(app)) == 3
    assert app.chat_input[0].disabled and not app.session_state["_live_checks"]
    assert not app.get("component_instance") and "_pending_live_check" not in app.session_state
    c.probe.assert_called_once_with(ORDERS, expected_revision=c.orders)


def test_retarget_during_probe_does_not_mark_another_database_offline(chats):
    c = chats

    def redirect(*args, **kwargs):
        c.env["LIVE_DB_MYSQL_URL"] = "mysql+pymysql://reader@db.test/other"
        raise LiveDbError("changed")

    c.probe.side_effect = redirect
    app = _launch(c.ctx, c.first)
    assert sum("已失效" in label for label in _labels(app)) == 3
    assert not any("连接失败" in label for label in _labels(app))
    assert app.chat_input[0].disabled and not app.session_state["_live_checks"]
    app.run()
    app.button(key=f"conv_{c.second}").click().run()
    c.probe.assert_called_once_with(ORDERS, expected_revision=c.orders)


def test_late_success_after_password_rotation_or_deletion_is_discarded(chats):
    c = chats

    def rotate(*args, **kwargs):
        c.env["LIVE_DB_MYSQL_URL"] = c.env["LIVE_DB_MYSQL_URL"].replace("private-one", "changed")

    c.probe.side_effect = rotate
    app = _launch(c.ctx, c.first)
    assert not app.session_state["_live_checks"]
    assert sum("未检测" in label for label in _labels(app)) == 3
    assert app.chat_input[0].disabled
    c.probe.side_effect = lambda *args, **kwargs: c.store.delete_conversation(c.first)
    app.button(key=f"conv_{c.first}").click().run()
    assert not app.session_state["_live_checks"] and not app.session_state["current_conversation_id"]
    assert not any("连接正常" in label for label in _labels(app))


def test_other_pages_and_password_changes_do_not_reuse_a_stale_result(chats):
    c = chats
    app = _launch(c.ctx, c.first)
    app.session_state["active_nav"] = "数据库配置管理"
    app.run()
    c.env["LIVE_DB_MYSQL_URL"] = c.env["LIVE_DB_MYSQL_URL"].replace("private-one", "rotated")
    assert c.manager.target_revision(ORDERS) == c.orders
    app.run()
    assert sum("未检测" in label for label in _labels(app)) == 3
    assert c.probe.call_count == 1
    app.session_state["active_nav"] = "SQL 对话"
    app.run()
    assert sum("连接正常" in label for label in _labels(app)) == 2
    assert c.probe.call_count == 2
    app.session_state["initialized"] = False
    app.run()
    assert "_live_checks" not in app.session_state
