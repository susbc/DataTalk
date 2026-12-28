"""侧栏按固定数据库绑定展示名称，目录失败和目标失效必须分开处理。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from app.database_catalog import ConversationTarget, DatabaseCatalog
from core.conversation.store import ConversationStore
from core.live_db import DatabaseConfigStore, LiveDbManager
from core.live_db.manager import LegacyTargetCatalog


def _launch(ctx, current):
    app = AppTest.from_string("""
import streamlit as st
from app.pages.chat import show_chat
from app.sidebar import _render_conversation_list
from app.state import prepare_database_catalog

catalog = prepare_database_catalog(st.session_state.app_context)
with st.sidebar:
    _render_conversation_list('', catalog)
show_chat(catalog)
""", default_timeout=20)
    app.session_state["app_context"] = ctx
    app.session_state["current_conversation_id"] = current
    app.session_state["initialized"] = True
    app.session_state["chat_exec_results"] = {}
    return app.run()


def _captions(app):
    assert not app.exception
    return [m.value for m in app.sidebar.markdown if 'class="dt-conv-target ' in m.value]


def _finish_check(app):
    # AppTest 不运行浏览器计时器。SQLite 在慢速文件系统上也可能异步完成。
    if "_pending_live_check" in app.session_state:
        app.session_state["_pending_live_check"].future.result(timeout=3)
        app.run()


def test_sidebar_and_picker_share_one_catalog_per_render(tmp_path, monkeypatch):
    store = ConversationStore(str(tmp_path / "chat.db"))
    store.create_conversation("草稿")
    store.create_conversation("旧知识库", database_id="deleted", database_name="旧库")
    store.create_conversation("从活体构建", database_id="livedb:prod:digest")
    store.create_conversation("文本", database_id="0")
    current = store.create_conversation("数字", database_id=0, database_name="改名前")
    load = Mock(return_value=[
        {"id": 0, "name": "数字库"},
        {"id": "0", "name": "文本库"},
        {"id": "livedb:prod:digest", "name": '<img src=x> & "商品"'},
    ])
    monkeypatch.setattr("app.database_catalog.NEO4J_ENABLED", True)
    monkeypatch.setattr("core.lineage.list_knowledge_bases", load)
    manager = Mock()
    manager.legacy_target_catalog.return_value = LegacyTargetCatalog()
    ctx = SimpleNamespace(conversation_store=store, live_manager=manager,
                          neo4j_client=SimpleNamespace(driver=True))
    app = _launch(ctx, current)
    number, text, built, gone, draft = _captions(app)
    assert '知识库' in number and "数字库" in number and "改名前" not in number
    assert "文本库" in text and "数字库" not in text
    assert "知识库" in built and "&lt;img src=x&gt; &amp;" in built
    assert all(k not in built for k in ("<img", "digest", "活体数据库"))
    assert "旧库" in gone and "已失效" in gone
    assert "未绑定数据库" in draft and "已失效" not in draft
    assert app.selectbox(key=f"db_sel_{current}").value == "数字库 (hive)"
    load.assert_called_once_with(ctx.neo4j_client)
    manager.legacy_target_catalog.assert_called_once_with()
    manager.list_legacy_targets.assert_not_called()

    load.side_effect = RuntimeError("私有错误")
    app.run()
    number = _captions(app)[0]
    assert "改名前" in number and "待核验" in number
    assert "已失效" not in number and "私有错误" not in number
    assert load.call_count == 2
    assert app.chat_input[0].disabled
    assert not any(button.key == "chat_empty_go_kg" for button in app.button)
    load.side_effect = None
    app.button(key="chat_recheck_target").click().run()
    assert "数字库" in _captions(app)[0] and "待核验" not in _captions(app)[0]
    assert not app.chat_input[0].disabled and load.call_count == 3
    assert app.session_state["current_conversation_id"] == current
    assert store.get_conversation(current)["database_name"] == "改名前"


def test_renamed_then_retargeted_named_connection_in_sidebar(tmp_path, monkeypatch):
    store = ConversationStore(str(tmp_path / "chat.db"))
    configs = DatabaseConfigStore(tmp_path / "connections.json")
    manager = LiveDbManager(environ={}, connection_store=configs)
    first = tmp_path / "one.db"
    second = tmp_path / "two.db"
    first.touch()
    second.touch()
    config = dict(id="abc", dialect="sqlite", name="库存库", database=str(first))
    record = configs.save(config, tested=True)
    target = "live:sqlite:abc"
    revision = manager.target_revision(target)
    store.create_conversation("升级前", database_id=target, database_name="历史库")
    current = store.create_conversation("原对话", database_id=target, target_revision=revision, database_name="库存库")
    read = Mock(wraps=manager.legacy_target_catalog)
    monkeypatch.setattr(manager, "legacy_target_catalog", read)
    ctx = SimpleNamespace(conversation_store=store, live_manager=manager)
    app = _launch(ctx, current)
    _finish_check(app)
    valid, legacy = _captions(app)
    assert read.call_count == 2  # 连接检测前后均复核本地配置
    read.reset_mock()
    app.run()
    read.assert_called_once_with()  # 普通刷新仍只有一次本地读取
    assert "活体数据库" in valid and "库存库" in valid and "连接正常" in valid
    assert "历史库" in legacy and "已失效" in legacy
    assert not app.chat_input[0].disabled

    assert configs.invalidate_test(record)
    app.run()
    assert "已失效" in _captions(app)[0] and app.chat_input[0].disabled
    configs.save({**config, "name": "库存新名称"}, tested=True)
    app.run()
    _finish_check(app)
    valid = _captions(app)[0]
    assert "库存新名称" in valid and "已失效" not in valid and not app.chat_input[0].disabled
    configs.save({**config, "database": str(second), "name": "销售库"}, tested=True)
    app.run()
    invalid = _captions(app)[0]
    assert "库存库" in invalid and "已失效" in invalid and "销售库" not in invalid
    assert str(first) not in invalid and target not in invalid and revision not in invalid
    assert app.chat_input[0].disabled
    app.selectbox(key=f"live_db_sel_{current}").select("销售库 · SQLite").run()
    _finish_check(app)
    new, old, legacy = _captions(app)
    assert "销售库" in new and "已失效" not in new and old == invalid
    assert app.session_state["current_conversation_id"] != current
    assert not app.chat_input[0].disabled

    configs.path.unlink()
    app.session_state["ui_lang"] = "en"
    app.run()
    deleted = _captions(app)[0]
    assert "Live Database" in deleted and "销售库" in deleted and "Invalid" in deleted


@pytest.mark.parametrize("welcome", [False, True])
def test_connection_changed_between_render_and_selection(tmp_path, monkeypatch, welcome):
    store = ConversationStore(str(tmp_path / "chat.db"))
    draft = None if welcome else store.create_conversation()
    env = {"LIVE_DB_MYSQL_URL": "mysql+pymysql://localhost/first"}
    manager = LiveDbManager(environ=env, connection_store=DatabaseConfigStore(tmp_path / "db.json"))
    probe = Mock(return_value=None)
    monkeypatch.setattr(manager, "check_target_connection", probe)
    app = _launch(SimpleNamespace(conversation_store=store, live_manager=manager), draft)
    selector = app.selectbox(key=f"live_db_sel_{draft}")
    env["LIVE_DB_MYSQL_URL"] = "mysql+pymysql://localhost/second"
    selector.select(selector.options[1]).run()
    assert not app.exception and app.warning
    probe.assert_not_called()
    assert app.chat_input[0].disabled
    assert app.session_state["current_conversation_id"] == draft
    if welcome:
        assert not store.list_conversations()
    else:
        assert "未绑定数据库" in _captions(app)[0]
        assert store.get_conversation(draft)["database_id"] is None

    selector = app.selectbox(key=f"live_db_sel_{draft}")
    selector.select(selector.options[1]).run()
    assert not app.exception and not app.warning
    assert len(store.list_conversations()) == 1
    bound = store.get_conversation(app.session_state["current_conversation_id"])
    assert bound["database_id"] == "live:mysql" and bound["database_name"] == "MySQL"
    assert bound["target_revision"] == manager.target_revision("live:mysql")
    probe.assert_called_once_with("live:mysql", expected_revision=bound["target_revision"])
    assert "MySQL" in _captions(app)[0]


@pytest.mark.parametrize("replacement", [None, "1"])
def test_stale_graph_selection_does_not_create_a_chat(tmp_path, monkeypatch, replacement):
    store = ConversationStore(str(tmp_path / "chat.db"))
    original = store.create_conversation("原对话", database_id=0)
    ctx = SimpleNamespace(conversation_store=store, neo4j_client=SimpleNamespace(driver=True))
    load = Mock(return_value=[{"id": 0, "name": "原库"}, {"id": 1, "name": "待选库"}])
    monkeypatch.setattr("app.database_catalog.NEO4J_ENABLED", True)
    monkeypatch.setattr("core.lineage.list_knowledge_bases", load)
    app = _launch(ctx, original)
    load.return_value = load.return_value[:1]
    if replacement is not None:
        # 保留相同显示名，数字 ID 已被替换为同形字符串。
        load.return_value.append({"id": replacement, "name": "待选库"})
    app.selectbox(key=f"db_sel_{original}").select("待选库 (hive)").run()
    assert not app.exception and app.warning
    assert app.session_state["current_conversation_id"] == original
    assert len(store.list_conversations()) == 1
    assert app.selectbox(key=f"db_sel_{original}").value == "原库 (hive)"
    assert load.call_count == 2


def test_sidebar_disambiguates_same_name_graphs_and_shortens_snapshot_ids():
    catalog = DatabaseCatalog(None, graph_choices=[
        {"id": key, "name": "订单"} for key in (0, "0", "livedb:test:" + "a" * 64, "livedb:test:" + "b" * 64)
    ])
    assert [catalog.conversation_target({"database_id": row["id"]}).name for row in catalog.graph_choices] == [
        "订单 [0]", "订单 ['0']", "订单 [aaaaaaaa]", "订单 [bbbbbbbb]",
    ]


def test_temporarily_unreadable_live_catalog_can_retry_in_place(tmp_path):
    store = ConversationStore(str(tmp_path / "chat.db"))
    target = "live:mysql:orders"
    current = store.create_conversation(
        "查询订单", database_id=target, target_revision="v1", database_name="订单库",
    )
    manager = Mock()
    manager.legacy_target_catalog.return_value = LegacyTargetCatalog(named_catalog_available=False)
    app = _launch(SimpleNamespace(conversation_store=store, live_manager=manager), current)
    assert "待核验" in _captions(app)[0] and app.chat_input[0].disabled
    assert "待核验" in app.selectbox(key=f"live_db_sel_{current}").value
    manager.check_target_connection.assert_not_called()
    manager.legacy_target_catalog.return_value = LegacyTargetCatalog(targets=[dict(
        id=target, name="订单库", target_revision="v1", dialect="mysql", can_execute=False,
    )])
    app.button(key="chat_recheck_target").click().run()
    assert "待核验" not in _captions(app)[0] and not app.chat_input[0].disabled
    assert app.session_state["current_conversation_id"] == current
    manager.check_target_connection.assert_called_once_with(target, expected_revision="v1")
    assert len(store.list_conversations()) == 1


@pytest.mark.parametrize("failed", [True, False])
def test_missing_and_unverifiable_live_targets(failed):
    manager = Mock()
    manager.legacy_target_catalog.return_value = LegacyTargetCatalog(
        named_catalog_available=not failed, unverified_ids={"live:oracle"},
    )
    catalog = DatabaseCatalog(SimpleNamespace(live_manager=manager))

    def lookup(key):
        return catalog.conversation_target({"database_id": key, "target_revision": "rev"})

    assert lookup("live:mysql:opaque") == ConversationTarget("live", "", "待核验" if failed else "已失效")
    assert lookup("live:mysql") == ConversationTarget("live", "MySQL", "已失效")
    assert lookup("live:oracle") == ConversationTarget("live", "Oracle", "待核验")
    assert catalog.conversation_target({"database_id_ambiguous": True}).status == "需重选"
    manager.legacy_target_catalog.assert_called_once_with()
