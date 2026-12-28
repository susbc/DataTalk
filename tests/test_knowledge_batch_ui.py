"""批量补充说明的 Streamlit 控件。上传与表格编辑在 1.29 中用内存替身。"""

import csv
import io
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from app import knowledge_batch as ui
from core.knowledge import annotation_batch, annotations
from core.knowledge.neo4j_client import Neo4jClient


@pytest.fixture
def page(monkeypatch):
    client = Neo4jClient("bolt://unused", "tester", "unused")
    client.driver = Mock()
    client.execute_query = Mock(side_effect=AssertionError("编辑页面不应自行查询图谱"))
    client.execute_write_transaction = Mock(side_effect=AssertionError("测试不得写图谱"))
    data = dict(name="sales", database_id=0, uid="db-uid", db_type="mysql", tables=[
        dict(name="orders", schema="shop", detached=False, uid="table-uid", columns=[
            dict(name="id", uid="column-id", data_type="INT"),
            dict(name="total", uid="column-total", data_type="DECIMAL"),
            dict(name="hidden", uid="column-other", data_type="TEXT", comment="private"),
        ], links=[], create_statement="private SQL")
    ])
    p = SimpleNamespace(
        client=client, data=data, upload=None, downloads={}, edits={}, editor=None, original=[],
        options=dict(provider="demo", model="offline", api_key="private-key", base_url="private-endpoint"),
        model=Mock(), save=Mock(side_effect=lambda client, updates: len(updates)), refresh=Mock(),
    )
    p.model.invoke.return_value = SimpleNamespace(content=json.dumps({"1": "编号草稿", "2": "金额草稿"}))

    def editor(rows, *, key, disabled, num_rows, **kwargs):
        assert disabled == ["#", "schema", "table", "column"] and num_rows == "fixed"
        p.editor, p.original = key, deepcopy(rows)
        return [dict(row, **p.edits.get(key, {}).get(i, {})) for i, row in enumerate(rows)]

    def upload(*args, **kwargs):
        if p.upload is not None:
            file = io.BytesIO(p.upload)
            file.name, file.size = "same.csv", len(p.upload)
            return file
        return None

    monkeypatch.setattr(st, "data_editor", editor)
    monkeypatch.setattr(st, "file_uploader", upload)
    monkeypatch.setattr(st, "download_button", lambda label, payload, name, **kw: p.downloads.update({name: payload}))
    monkeypatch.setattr(ui, "active_graph_model", lambda: (p.options, ""))
    monkeypatch.setattr(annotation_batch, "create_llm", Mock(return_value=p.model))
    monkeypatch.setattr(annotations, "save_annotations", p.save)
    monkeypatch.setattr(ui, "refresh_graph", p.refresh)
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_quality import render_quality
render_quality(st.session_state.data, client=st.session_state.client)
""", default_timeout=10)
    app.session_state.data, app.session_state.client = data, client
    p.app = app
    app.run()
    assert not app.exception and p.editor is None
    app.checkbox(key="kb_quality_0").check().run()
    assert not app.exception and p.editor is None
    app.checkbox(key="kb_quality_0_batch").check().run()
    assert not app.exception and p.editor and app.radio[0].value == "手动填写"
    p.save.assert_not_called()
    p.model.invoke.assert_not_called()
    return p


def _button(app, label):
    return next(b for b in app.button if b.label == label)


def _confirm(app):
    assert _button(app, "保存本批说明").disabled
    approval, = [c for c in app.checkbox if c.key.startswith("approve_notes_")]
    assert not approval.value
    approval.check().run()
    assert not app.exception and not _button(app, "保存本批说明").disabled
    return _button(app, "保存本批说明")


def _upload_csv(page):
    app = page.app
    app.radio[0].set_value("导入 CSV").run()
    assert not app.exception and not app.button
    rows = list(csv.reader(io.StringIO(page.downloads["knowledge_notes.csv"].decode("utf-8-sig"))))
    rows[2][4] = "  商品编号  "
    stream = io.StringIO(newline="")
    csv.writer(stream).writerows(rows)
    page.upload = stream.getvalue().encode("utf-8-sig")
    app.run()
    assert not app.exception and len(page.original) == 1
    assert page.original[0]["column"] == "id" and page.original[0]["note"] == "商品编号"


def _choose_ai(page):
    app = page.app
    app.radio[0].set_value("AI 草稿").run()
    assert _button(app, "生成说明草稿").disabled
    picker = app.multiselect[0]
    picker.select(picker.options[1]).select(picker.options[2]).run()
    page.model.invoke.assert_not_called()
    assert not app.exception and not _button(app, "生成说明草稿").disabled
    return _button(app, "生成说明草稿")


def _review_ai(page):
    _choose_ai(page).click().run()
    app = page.app
    assert not app.exception and ui._AI_DRAFT in app.session_state
    assert [r["note"] for r in page.original] == ["编号草稿", "金额草稿"]
    assert all(r["accept"] is False for r in page.original)
    assert not any(b.label == "保存本批说明" for b in app.button)
    page.save.assert_not_called()
    page.edits[page.editor] = {0: {"note": "不采纳的手动修改"}, 1: {"note": "  订单实付金额  ", "accept": True}}
    app.run()
    assert not app.exception and list(app.dataframe[0].value["说明"]) == ["订单实付金额"]


@pytest.mark.parametrize("mode", ["manual", "csv", "ai"])
def test_batch_preview_review_and_single_save(page, mode):
    app = page.app
    if mode == "manual":
        assert [r["column"] for r in page.original] == ["", "id", "total"]
        assert not app.button
        page.edits[page.editor] = {0: {"note": " 订单表 "}, 1: {"note": "  "}, 2: {"note": "总金额"}}
        app.run()
        expected = [(None, "订单表"), ("column-total", "总金额")]
    elif mode == "csv":
        _upload_csv(page)
        page.edits[page.editor] = {0: {"note": "订单编号"}}
        app.run()
        expected = [("column-id", "订单编号")]
    else:
        _review_ai(page)
        expected = [("column-total", "订单实付金额")]
        prompt = page.model.invoke.call_args.args[0]
        assert "hidden" not in prompt and "private" not in prompt
    assert list(app.dataframe[0].value["说明"]) == [value for _, value in expected]
    button = _confirm(app)
    page.save.assert_not_called()
    button.click().run()
    assert not app.exception and not app.error
    client, updates = page.save.call_args.args
    assert client is page.client
    assert [(obj.finding.column_uid, note) for obj, note in updates] == expected
    assert all(obj.database_id == 0 and obj.database_uid == "db-uid" for obj, _ in updates)
    app.run()
    page.save.assert_called_once()
    page.refresh.assert_called_once_with(
        f"已保存 {len(expected)} 条说明，未修改源数据库。", database_id=0)
    assert page.model.invoke.call_count == int(mode == "ai")
    assert ui._AI_DRAFT not in app.session_state
    page.client.execute_query.assert_not_called()


@pytest.mark.parametrize("change", [
    "text", "upload", "model", "selection", "accept", "target", "driver", "database_id", "revision", "generation",
])
def test_old_confirmed_click_cannot_write_after_changes(page, change):
    app = page.app
    if change == "upload":
        _upload_csv(page)
    elif change in ("model", "selection", "accept"):
        _review_ai(page)
    else:
        page.edits[page.editor] = {1: {"note": "已核对的内容"}}
        app.run()
    save = _confirm(app)
    if change == "text":
        page.edits[page.editor][1]["note"] = "变更后的内容"
    elif change == "upload":
        page.upload = page.upload.replace("商品编号".encode(), "另一份模板".encode())
    elif change == "model":
        page.options["model"] = "new-model"
    elif change == "selection":
        app.multiselect[0].unselect(app.multiselect[0].options[1])
    elif change == "accept":
        page.edits[page.editor][0]["accept"] = True
    elif change == "target":
        page.data["tables"][0]["columns"][0]["uid"] = "recreated-column"
    elif change == "driver":
        page.client.driver = Mock()
    elif change == "database_id":
        page.data["database_id"] = "0"
    elif change == "revision":
        app.session_state["_graph_seen"] = ("other", 1)
    else:
        app.session_state["_graph_upload_generation"] = 1
    save.click().run()
    assert not app.exception and not any(c.value for c in app.checkbox if c.key.startswith("approve_notes_"))
    assert not any(b.label == "保存本批说明" and not b.disabled for b in app.button)
    if change in ("model", "selection"):
        assert ui._AI_DRAFT not in app.session_state
    page.save.assert_not_called()
    page.refresh.assert_not_called()


def test_ai_regeneration_even_with_identical_output_discards_previous_review(page):
    _review_ai(page)
    app = page.app
    _confirm(app)
    previous = page.editor
    _button(app, "生成说明草稿").click().run()
    assert not app.exception and page.model.invoke.call_count == 2
    assert previous != page.editor and not any(row["accept"] for row in page.original)
    assert not any(b.label == "保存本批说明" for b in app.button)
    assert not any(c.key.startswith("approve_notes_") for c in app.checkbox)
    page.save.assert_not_called()
    page.refresh.assert_not_called()


def test_batch_range_limit_and_switch_reset_the_editor(page):
    app = page.app
    page.data["tables"][0]["columns"].extend(
        dict(uid=f"c{i}", name=f"field_{i}", data_type="INT") for i in range(100)
    )
    app.run()
    batch = app.checkbox(key="kb_quality_0_batch")
    if not batch.value:
        batch.check().run()
    assert not app.exception and len(page.original) == 100
    page.edits[page.editor] = {0: {"note": "第一页"}}
    app.run()
    save = _confirm(app)
    first_key = page.editor
    picker = next(s for s in app.selectbox if s.label == "选择填写范围")
    picker.select(picker.options[1])
    save.click().run()
    assert not app.exception and first_key != page.editor and len(page.original) == 3
    assert not any(c.value for c in app.checkbox if c.key.startswith("approve_notes_"))
    page.save.assert_not_called()


def test_refresh_error_after_commit_reports_success_without_retry(page):
    app = page.app
    page.edits[page.editor] = {1: {"note": "订单编号"}}
    page.refresh.side_effect = RuntimeError("private refresh details")
    app.run()
    _confirm(app).click().run()
    assert not app.exception and any("已保存" in w.value for w in app.warning)
    assert all("private" not in w.value for w in app.warning)
    app.run()
    page.save.assert_called_once()
    page.refresh.assert_called_once()


@pytest.mark.parametrize("problem", ["upload", "model", "identity", "save"])
def test_errors_hide_private_data_and_never_refresh(page, problem):
    app = page.app
    if problem == "upload":
        page.upload = b"private,invalid,header"
        app.radio[0].set_value("导入 CSV").run()
    elif problem == "model":
        page.model.invoke.side_effect = RuntimeError("private model response")
        _choose_ai(page).click().run()
    else:
        page.edits[page.editor] = {1: {"note": "编号"}}
        app.run()
        button = _confirm(app)
        if problem == "identity":
            page.edits[page.editor][1]["column"] = "private"
        else:
            page.save.side_effect = RuntimeError("private connection details")
        button.click().run()
    assert not app.exception and (app.error or app.warning)
    assert all("private" not in m.value for m in (*app.error, *app.warning, *app.info, *app.text, *app.caption))
    assert page.save.call_count == int(problem == "save")
    page.refresh.assert_not_called()
