"""同库跨窗口刷新、离线校验和增量同步的页面行为。"""
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from app.pages.knowledge_management import get_knowledge_graph_template
from core.live_db.metadata_builder import LiveBuildTarget
from core.live_db.schema_sync import LiveSyncPreview


def _run(app):
    app.run()
    assert not app.exception and not app.error


@pytest.mark.parametrize("ctx,enabled,reason", [
    (None, True, "系统未初始化"),
    (SimpleNamespace(neo4j_client=None), False, "未启用"),
    (SimpleNamespace(neo4j_client=SimpleNamespace(driver=None)), True, "连接失败"),
])
def test_management_disconnected_validates_an_upload_without_writing(monkeypatch, ctx, enabled, reason):
    from app.pages import knowledge_management
    monkeypatch.setattr(knowledge_management, "NEO4J_ENABLED", enabled)
    upload = io.BytesIO(json.dumps(get_knowledge_graph_template()).encode())
    monkeypatch.setattr(st, "file_uploader", lambda *args, **kwargs: upload)
    app = AppTest.from_string("""
import streamlit as st
from app.pages.knowledge_management import show_knowledge_management
show_knowledge_management()
""")
    app.session_state.app_context = ctx
    _run(app)
    assert any(reason in item.value for item in [*app.info, *app.warning])
    assert any("1 张表、1 个字段" in item.value for item in app.info)
    assert app.get("download_button") and not app.button


def _window(database, user):
    app = AppTest.from_string("""
import streamlit as st
from app.graph_updates import follow_graph_updates, show_update, refresh_graph
follow_graph_updates(st.session_state.app_context)
show_update()
if "_graph_update" not in st.session_state and st.button("write"):
    refresh_graph("written", database_id=0)
""")
    ctx = SimpleNamespace(
        neo4j_client=SimpleNamespace(driver=True, uri="bolt://isolated-test", database=database, user=user),
        refresh_knowledge_index=Mock(),
    )
    app.session_state.app_context = ctx
    app.session_state.active_nav = "知识图谱构建"
    _run(app)
    return app, ctx.refresh_knowledge_index


def test_versions_refresh_other_sessions_once_without_republishing_or_crossing_databases():
    a, refresh_a = _window("one", "a")
    b, refresh_b = _window("one", "b")
    other, refresh_other = _window("two", "a")
    a.button[0].click()
    _run(a)
    refresh_a.assert_called_once()
    assert any("索引已就绪" in c.value for c in a.caption)
    refresh_b.assert_not_called()
    _run(b)
    _run(b)
    refresh_b.assert_called_once()
    _run(other)
    refresh_other.assert_not_called()
    next(btn for btn in a.button if btn.label == "查看知识库").click()
    _run(a)
    assert a.session_state["_open_kb_details_id"] == 0
    assert a.session_state.active_nav == "知识库管理"
    refresh_a.assert_called_once()


def test_statistics_require_explicit_request_and_drop_stale_cache_on_target_change():
    query = Mock(side_effect=[
        [{"databases": 1, "tables": 2, "columns": 3, "concepts": 4, "relationships": 5}], [], [],
    ])
    app = AppTest.from_string("""
import streamlit as st
from app.graph_status import render_graph_status
st.checkbox("AI")
render_graph_status(st.session_state.client)
""")
    client = SimpleNamespace(driver=True, uri="bolt://unused", database="one", user="x", execute_query=query)
    app.session_state.client = client
    _run(app)
    query.assert_not_called()
    app.button[0].click()
    _run(app)
    assert query.call_count == 3 and len(app.metric) == 5
    app.checkbox[0].check()
    _run(app)
    assert query.call_count == 3 and len(app.metric) == 5
    client.database = "two"
    _run(app)
    assert query.call_count == 3 and not app.metric


@pytest.mark.parametrize("warnings", [(), ("reflection incomplete",)])
def test_existing_graph_requires_review_and_confirmation_is_never_reused(monkeypatch, warnings):
    from app.pages import kg_builder as page
    from core.live_db import metadata_builder

    target = LiveBuildTarget("livedb:demo:id", "demo", True, False, "r")
    config = {"id": "demo", "name": "demo", "dialect": "mysql", "database": "example"}
    store = Mock()
    store.is_tested.return_value = True
    store.get.return_value = config
    preview = LiveSyncPreview(target, (), (), ("old",), (), (), (("old", "id"),), 2, (), warnings, "v")
    prepare = Mock(return_value=preview)
    monkeypatch.setattr(metadata_builder, "preview_live_sync", prepare)
    monkeypatch.setattr(page, "plan_live_build", lambda *args: target)
    monkeypatch.setattr(page, "_connection_version", lambda _: ("demo", "demo", "f", None))
    app = AppTest.from_string("""
import streamlit as st
from app.pages.kg_builder import _connection_to_build
st.session_state.selection = _connection_to_build(st.session_state.store, [st.session_state.config_row])
""")
    app.session_state.store = store
    app.session_state.config_row = config
    app.session_state.kg_connected = True
    app.session_state.kg_neo4j_client = SimpleNamespace(driver=True)
    _run(app)
    assert app.button(key="build_db").disabled
    prepare.assert_not_called()
    app.button(key="preview_live_sync").click()
    _run(app)
    assert not app.button(key="build_db").disabled
    assert any("关联 2 条" in item.value for item in app.warning)
    if warnings:
        assert not app.checkbox
    else:
        app.checkbox[0].check()
        _run(app)
    app.button(key="build_db").click()
    _run(app)
    assert app.session_state.selection[2] == {"expected_sync": preview, "retire_missing": not warnings}
    prepare.assert_called_once()
    app.button(key="preview_live_sync").click()
    _run(app)
    assert not app.checkbox or not app.checkbox[0].value
