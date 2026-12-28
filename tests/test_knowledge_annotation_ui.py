"""只测补充说明控件。所有保存、索引和图谱访问均为内存替身。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from app import knowledge_annotation as ui
from core.knowledge import annotations, details
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.neo4j_client import Neo4jClient
from core.knowledge.quality import Finding


@pytest.fixture
def page(monkeypatch):
    target = SimpleNamespace(revision="same-target")
    client = Neo4jClient("bolt://unused", "reader", "unused")
    client.execute_query = Mock(side_effect=AssertionError("表单不得自行查询图谱"))
    prepare, save, refresh = Mock(return_value=target), Mock(), Mock()
    monkeypatch.setattr(annotations, "prepare_annotation", prepare)
    monkeypatch.setattr(annotations, "save_annotation", save)
    monkeypatch.setattr(ui, "refresh_graph", refresh)
    data = dict(database_id=0, name="db", uid="database")
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_annotation import render_annotation
s = st.session_state
render_annotation(s.client, s.data, s.issue)
""", default_timeout=10)
    app.session_state.client = client
    app.session_state.data = data
    app.session_state.issue = Finding("column_comment", "t", "orders", "c", "id")
    return SimpleNamespace(app=app, client=client, target=target, data=data,
                           prepare=prepare, save=save, refresh=refresh)


def _ready(page):
    app = page.app.run()
    assert not app.exception and app.button[0].disabled and app.checkbox[0].disabled
    app.text_area[0].input("  订单主键  ").run()
    assert app.button[0].disabled
    app.checkbox[0].check().run()
    assert not app.button[0].disabled
    return app


def test_only_selected_missing_description_shows_annotation_form(page):
    col = dict(uid="c", name="id", description="  ", comment=None, inactive=False, links=[])
    table = dict(uid="t", name="orders", description="\n ", columns=[col], inactive=False, links=[])

    def query(statement, parameters=None, *, raise_on_error):
        db = dict(kind="database", db=0, info=page.data)
        if statement == details._OVERVIEW:
            return [db, dict(kind="counts", db=0, info=dict(tables=1, columns=1))]
        assert statement == details._DETAILS
        return [db, dict(kind="table", db=0, info=table)]

    page.client.execute_query = Mock(side_effect=query)
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_details import render_knowledge_details
render_knowledge_details(st.session_state.client)
""", default_timeout=10)
    app.session_state.client = page.client
    app.session_state["_open_kb_details_id"] = 0
    app.run()
    assert not app.exception and not app.text_area
    app.checkbox(key="kb_quality_0").check().run()
    assert not app.text_area
    key = "kb_quality_0_focus"
    selector = app.selectbox(key=key)
    selector.select(selector.options[1]).run()
    assert not app.text_area
    page.prepare.assert_not_called()
    for i, code in [(2, "table_comment"), (3, "column_comment")]:
        selector = app.selectbox(key=key)
        selector.select(selector.options[i]).run()
        assert not app.exception and len(app.text_area) == 1
        assert page.prepare.call_args.args[-1].code == code
        assert any("Neo4j" in c.value and "不修改源库" in c.value for c in app.caption)
        assert any("敏感" in c.value for c in app.caption)
    page.save.assert_not_called()
    table["comment"], col["comment"] = "补充表说明", "补充字段说明"
    app.run()
    assert not app.exception and not app.text_area
    assert app.dataframe[2].value["说明"][0] == "补充表说明"
    assert app.dataframe[3].value["说明"][0] == "补充字段说明"
    col["description"] = "源库提供的说明"
    app.run()
    assert app.dataframe[3].value["说明"][0] == "源库提供的说明"


def test_validation_and_single_save_followed_by_index_refresh(page):
    app = page.app.run()
    assert app.text_area[0].proto.max_chars == 500
    for invalid in ("   \n", "a\x00", "字" * 501):
        app.text_area[0].input(invalid).run()
        assert not app.exception and app.button[0].disabled and app.warning
    app.text_area[0].input("字" * 500).run()
    assert not app.checkbox[0].disabled and app.button[0].disabled
    app.checkbox[0].check().run()
    app.button[0].click().run()
    assert not app.exception
    page.save.assert_called_once_with(page.client, page.target, "字" * 500)
    page.refresh.assert_called_once_with("说明已保存到知识库。", database_id=0)
    page.client.execute_query.assert_not_called()


@pytest.mark.parametrize("change", [
    "text", "uri", "driver", "database_id", "database_uid", "object", "revision", "graph", "generation",
])
def test_old_save_click_cannot_apply_after_input_or_target_change(page, change):
    app = _ready(page)
    old_key = app.checkbox[0].key
    if change == "text":
        app.text_area[0].input("新内容")
    elif change == "uri":
        page.client.uri = "bolt://elsewhere"
    elif change == "driver":
        page.client.driver = object()
    elif change == "database_id":
        page.data["database_id"] = "0"
    elif change == "database_uid":
        page.data["uid"] = "recreated"
    elif change == "object":
        app.session_state.issue = replace(app.session_state.issue, column_uid="other")
    elif change == "revision":
        page.target.revision = "changed"
    elif change == "graph":
        app.session_state["_graph_seen"] = ("instance", 2)
    elif change == "generation":
        app.session_state["_graph_upload_generation"] = 1
    app.button[0].click().run()
    assert not app.exception and app.button[0].disabled
    assert old_key != app.checkbox[0].key and not app.checkbox[0].value
    page.save.assert_not_called()
    page.refresh.assert_not_called()


@pytest.mark.parametrize("failure", [
    annotations.AnnotationError("说明或对象已变化，请重新检查后再补充。"),
    GraphConflict("private"), RuntimeError("private"),
])
def test_save_conflict_and_driver_failures_do_not_expose_details_or_refresh(page, failure):
    app = _ready(page)
    page.save.side_effect = failure
    app.button[0].click().run()
    assert not app.exception
    notices = [n.value for n in (*app.warning, *app.error)]
    assert notices and all("private" not in n for n in notices)
    if isinstance(failure, annotations.AnnotationError):
        assert str(failure) in notices
    page.save.assert_called_once_with(page.client, page.target, "订单主键")
    page.refresh.assert_not_called()
    app.run()
    assert app.button[0].disabled


def test_prepare_failure_disables_form_and_only_displays_safe_annotation_errors(page):
    page.prepare.side_effect = annotations.AnnotationError("受管对象请在原始数据源中维护说明。")
    app = page.app.run()
    assert not app.exception and not app.text_area and "受管对象" in app.warning[0].value
    page.prepare.side_effect = GraphConflict("private")
    app.run()
    assert not app.exception and not app.text_area and "private" not in app.warning[0].value
    page.save.assert_not_called()
