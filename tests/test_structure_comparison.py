"""本地结构版本、筛选报告及两个上传入口的离线回归。"""
import io
import json
from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from app import knowledge_versions as ui
from app.pages import knowledge_management
from core.knowledge import details
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.neo4j_client import Neo4jClient
from core.knowledge.versions import structure_digest


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "DATA_DIR", tmp_path)
    result = ui._store()
    assert result.path.parent == tmp_path
    return result


@pytest.fixture
def client():
    c = Neo4jClient("bolt://offline.invalid", "reader", "unused")
    c.driver = Mock()
    c.execute_query = Mock(return_value=[])
    c.execute_write_transaction = Mock(side_effect=AssertionError("禁止实际图谱写入"))
    c.preview_knowledge_graph = Mock(return_value={
        "nodes": 3, "relationships": 2, "concepts": 0,
        "databases": [{"database_id": 0, "name": "sales"}], "revision": "one",
    })
    c.import_knowledge_graph = Mock(return_value={"nodes": 6, "relationships": 5})
    yield c
    c.driver.session.assert_not_called()
    c.execute_write_transaction.assert_not_called()


def _payload(client, *, latest=False, db=0, name="sales"):
    columns = [
        dict(name="id", data_type="BIGINT" if latest else "INT"),
        dict(name="day", data_type="DATE", is_partition=latest),
        dict(name="status", data_type="TEXT", schema_retired=latest),
        dict(name="amount" if latest else "legacy", data_type="DECIMAL"),
    ]
    data = dict(database_id=db, name=name, db_type="mysql", db_language="SQL",
                description="new" if latest else "old", password="never-export",
                tables=[dict(name="orders", columns=columns, sql="never-export")])
    entry = dict(database_id=db, selectable=True, counts=Counter(tables=1, columns=len(columns)))
    return details.export_structure(client, data, entry, 65536)


def _widget(widgets, label):
    item, = [widget for widget in widgets if widget.label == label]
    return item


def _archive(client):
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_versions import render_archive
render_archive(st.session_state.client)
""", default_timeout=15)
    app.session_state.client = client
    return app.run()


def _pick(app, label, version):
    box = _widget(app.selectbox, label)
    choice, = [entry for entry in box.options if entry.startswith(f"#{version.id} · ")]
    box.select(choice).run()
    assert not app.exception and not app.error


def test_structure_changes_include_database_and_column_definitions(client):
    old = _payload(client)
    new = _payload(client, latest=True)
    changes = details.compare_structure(client, new, old.decode())
    by_column = {change["column"]: change for change in changes}
    assert len(changes) == 6
    assert by_column[""]["table"] == "" and by_column[""]["fields"] == ["description"]
    assert not by_column[""]["review"]
    assert by_column["day"]["fields"] == ["is_partition"]
    assert by_column["day"]["before"]["is_partition"] is False
    assert by_column["day"]["after"]["is_partition"] is True
    assert by_column["id"]["fields"] == ["data_type"]
    assert by_column["id"]["before"]["data_type"] == "INT"
    assert by_column["id"]["after"]["data_type"] == "BIGINT"
    assert by_column["status"]["kind"] == "retired"
    assert by_column["amount"]["kind"] == "added"
    assert by_column["legacy"]["kind"] == "removed"
    assert {c["column"] for c in changes if c["review"]} == {"day", "id", "status", "legacy"}
    assert "never-export" not in json.dumps(changes)
    for other in (_payload(client, db="0"), _payload(client, name="renamed")):
        with pytest.raises(GraphConflict):
            details.compare_structure(client, new, other.decode())
    assert details.compare_structure(client, old, old.decode()) == []
    client.execute_query.assert_not_called()


def test_inherited_retirement_and_explicit_field_flag_are_distinct(client):
    active = _payload(client)
    doc = json.loads(active)
    doc["nodes"][1]["properties"]["schema_retired"] = True
    retired = json.dumps(doc)
    changes = details.compare_structure(client, active, retired)
    assert len(changes) == 5
    assert all(change["kind"] == "reactivated" for change in changes)
    doc["nodes"][2]["properties"]["schema_retired"] = True
    change, = details.compare_structure(client, json.dumps(doc).encode(), retired)
    assert change["column"] == "id" and change["fields"] == ["directly_retired"]
    assert change["before"]["schema_retired"] and change["after"]["schema_retired"]


def test_changed_database_dialect_needs_review_even_if_all_tables_match(client):
    original = _payload(client)
    changed = json.loads(original)
    changed["nodes"][0]["properties"].update(db_type="postgresql", db_language="PL/pgSQL")
    change, = details.compare_structure(client, json.dumps(changed).encode(), original.decode())
    assert (change["table"], change["column"]) == ("", "")
    assert change["kind"] == "modified" and change["review"]
    assert set(change["fields"]) == {"db_type", "db_language"}


@pytest.mark.parametrize("node, field, invalid", [
    (0, "description", {"sql": "private"}), (0, "db_type", 0),
    (1, "schema", ["private"]), (1, "is_view", "false"),
    (2, "data_type", {"token": "private"}), (2, "is_partition", 1),
])
def test_malformed_prior_attributes_do_not_enter_diff_or_download(client, node, field, invalid):
    current = _payload(client)
    malformed = json.loads(current)
    malformed["nodes"][node]["properties"][field] = invalid
    with pytest.raises(GraphConflict) as caught:
        details.compare_structure(client, current, json.dumps(malformed))
    assert "private" not in str(caught.value)
    client.execute_query.assert_not_called()


def test_invalid_uploaded_comparison_produces_warning_without_report(client, monkeypatch):
    current = _payload(client)
    previous = json.loads(current)
    previous["nodes"][0]["properties"]["description"] = {"sql": "private SQL"}
    monkeypatch.setattr(st, "file_uploader", lambda *args, **kwargs: io.BytesIO(json.dumps(previous).encode()))
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_details import _compare
_compare(st.session_state.client, st.session_state.payload, 0)
""", default_timeout=15)
    app.session_state.client = client
    app.session_state.payload = current
    app.run()
    _widget(app.checkbox, "对比历史结构").check().run()
    assert not app.exception and app.warning
    assert "private" not in app.warning[0].value
    assert not app.dataframe and not app.get("download_button")
    client.execute_query.assert_not_called()


def test_diff_ignores_unknown_legacy_attributes_that_archive_rejects(client, store):
    prior = json.loads(_payload(client))
    for node in prior["nodes"]:
        node["properties"]["external_note"] = "not-in-report"
    historical = json.dumps(prior)
    changes = details.compare_structure(client, _payload(client, latest=True), historical)
    assert changes and "not-in-report" not in json.dumps(changes)
    with pytest.raises(GraphConflict):
        store.save(client, historical.encode())
    assert not store.path.exists()


def test_uploaded_comparison_resets_filters_when_file_changes(client):
    app = AppTest.from_string("""
import streamlit as st
from app.structure_comparison import render_comparison
render_comparison(st.session_state.client, st.session_state.latest,
                  st.session_state.previous, key="upload")
""", default_timeout=15)
    app.session_state.client = client
    app.session_state.latest = _payload(client, latest=True)
    app.session_state.previous = _payload(client).decode()
    app.run()
    _widget(app.checkbox, "只看建议复核项").check().run()
    _widget(app.multiselect, "按变更类型筛选").select("变更 (3)").run()
    assert len(app.dataframe[0].value) == 2
    previous = json.loads(app.session_state.previous)
    previous["nodes"][3]["properties"].pop("is_partition")
    app.session_state.previous = json.dumps(previous)
    app.run()
    assert not app.error and not app.exception
    assert not _widget(app.checkbox, "只看建议复核项").value
    assert not _widget(app.multiselect, "按变更类型筛选").value
    frame = app.dataframe[0].value
    assert len(frame) == 6
    assert "分区键=未记录" in frame.loc[frame["字段名"] == "day", "历史结构"].item()
    app.session_state.previous = app.session_state.latest.decode()
    app.run()
    assert app.success and not app.dataframe and not app.get("download_button")
    client.execute_query.assert_not_called()


@pytest.mark.parametrize("newest_first", [True, False])
def test_history_peers_direction_review_filter_and_export(store, client, monkeypatch, newest_first):
    old, _ = store.save(client, _payload(client))
    new, _ = store.save(client, _payload(client, latest=True))
    store.save(client, _payload(client, db="0"))
    store.save(client, _payload(client, name="renamed"))
    store.save(client, _payload(client, db=1))
    reports = []

    def capture(label, *, data, file_name, **kwargs):
        if file_name == "schema_diff.json":
            reports.append(json.loads(data))

    monkeypatch.setattr(st, "download_button", capture)
    app = _archive(client)
    first, second = (new, old) if newest_first else (old, new)
    _pick(app, "选择已保存版本", first)
    mode = _widget(app.radio, "版本操作")
    assert mode.value == "查看" and "对比两个版本" in mode.options
    mode.set_value("对比两个版本").run()
    assert _widget(app.selectbox, "选择另一个历史版本").options == [ui._label(second)]
    _pick(app, "选择另一个历史版本", second)
    report = reports[-1]
    assert report["format"] == "datatalk_schema_diff"
    assert report["before"] == {"version_id": old.id, "sha256": old.digest}
    assert report["after"] == {"version_id": new.id, "sha256": new.digest}
    assert report["total"] == report["included"] == 6
    assert "never-export" not in json.dumps(report)
    frame = app.dataframe[0].value
    assert list(frame.columns[-2:]) == [f"版本 #{old.id}", f"版本 #{new.id}"]
    assert "库级属性" in list(frame["表名"])
    assert "分区键=是" in frame.loc[frame["字段名"] == "day", f"版本 #{new.id}"].item()
    _widget(app.checkbox, "只看建议复核项").check().run()
    assert reports[-1]["included"] == len(app.dataframe[0].value) == 4
    assert all(change["review"] for change in reports[-1]["changes"])
    _widget(app.multiselect, "按变更类型筛选").select("变更 (3)").run()
    assert reports[-1]["total"] == 6 and reports[-1]["included"] == 2
    assert {c["column"] for c in reports[-1]["changes"]} == {"day", "id"}
    count = len(reports)
    _widget(app.multiselect, "按变更类型筛选").set_value(["新增 (1)"]).run()
    assert not app.exception and not app.dataframe and len(reports) == count
    assert any("没有符合筛选条件的差异" in caption.value for caption in app.caption)
    client.execute_query.assert_not_called()
    client.import_knowledge_graph.assert_not_called()


def test_deleted_peer_no_longer_available_in_archive(store, client):
    old, _ = store.save(client, _payload(client))
    new, _ = store.save(client, _payload(client, latest=True))
    store.save(client, _payload(client, db="0"))
    store.save(client, _payload(client, name="renamed"))
    app = _archive(client)
    _pick(app, "选择已保存版本", new)
    _widget(app.radio, "版本操作").set_value("对比两个版本").run()
    _pick(app, "选择另一个历史版本", old)
    assert app.dataframe
    store.delete(client, old)  # 另一个窗口删除被比较的旧版本
    app.run()
    assert not app.exception and not app.dataframe
    _pick(app, "选择已保存版本", new)
    assert "对比两个版本" not in _widget(app.radio, "版本操作").options
    assert all(box.label != "选择另一个历史版本" for box in app.selectbox)
    with pytest.raises(GraphConflict):
        store.read(client, old)


@pytest.fixture(params=["management", "builder"])
def upload_page(request, client, monkeypatch):
    context = SimpleNamespace(neo4j_client=client, refresh_knowledge_index=Mock())
    app = AppTest.from_string("""
import streamlit as st
from app.pages import kg_builder, knowledge_management
if st.session_state.entry == "builder":
    kg_builder._render_file_builder()
else:
    knowledge_management.show_knowledge_management()
""", default_timeout=15)
    app.session_state.entry = request.param
    app.session_state.app_context = context
    app.session_state.kg_connected = True
    app.session_state.kg_neo4j_client = client
    app.session_state.upload = _payload(client)

    def upload(label, **kwargs):
        if st.session_state.get("_graph_upload_generation", 0):
            return None
        file = io.BytesIO(st.session_state.upload)
        file.name, file.size = "schema.json", len(file.getvalue())
        return file

    monkeypatch.setattr(knowledge_management, "NEO4J_ENABLED", True)
    monkeypatch.setattr(st, "file_uploader", upload)
    return app


def test_upload_defaults_to_local_only_and_never_writes_graph(upload_page, client, store):
    app = upload_page.run()
    assert not app.exception and not app.error and not store.path.exists()
    assert _widget(app.radio, "单库结构文件用途").value == "仅保存本地版本"
    assert all(b.label not in ("直接导入", "覆盖并导入") for b in app.button)
    _widget(app.text_input, "版本备注（可选）").input("review").run()
    _widget(app.button, "保存上传的结构").click().run()
    _widget(app.button, "保存上传的结构").click().run()
    version, = store.list(client)
    assert version.note == "review" and version.database_id == 0
    assert version.digest == structure_digest(app.session_state.upload)
    assert not app.exception and not app.error
    client.preview_knowledge_graph.assert_not_called()
    client.import_knowledge_graph.assert_not_called()
    app.session_state.app_context.refresh_knowledge_index.assert_not_called()


def test_graph_mode_requires_current_preview_and_confirmation(upload_page, client, store):
    app = upload_page.run()
    _widget(app.radio, "单库结构文件用途").set_value("导入当前图库").run()
    assert _widget(app.button, "覆盖并导入").disabled
    assert all(button.label != "保存上传的结构" for button in app.button)
    _widget(app.checkbox, "确认覆盖以上内容").check().run()
    assert not _widget(app.button, "覆盖并导入").disabled
    preview = client.preview_knowledge_graph.return_value
    preview["revision"] = "two"
    app.run()
    assert _widget(app.button, "覆盖并导入").disabled
    client.import_knowledge_graph.assert_not_called()
    _widget(app.checkbox, "确认覆盖以上内容").check().run()
    _widget(app.button, "覆盖并导入").click().run()
    assert not app.exception and not app.error and not store.path.exists()
    client.import_knowledge_graph.assert_called_once_with(
        json.loads(app.session_state.upload), overwrite=True, expected_preview=preview)
    app.session_state.app_context.refresh_knowledge_index.assert_called_once()


def test_replaced_file_does_not_inherit_graph_mode(upload_page, client, store):
    app = upload_page.run()
    _widget(app.radio, "单库结构文件用途").set_value("导入当前图库").run()
    _widget(app.checkbox, "确认覆盖以上内容").check().run()
    app.session_state.upload = _payload(client, latest=True)
    app.run()
    assert _widget(app.radio, "单库结构文件用途").value == "仅保存本地版本"
    assert not app.checkbox and not store.path.exists()
    client.import_knowledge_graph.assert_not_called()


@pytest.mark.parametrize("invalid", ["token", "partition", "nested", "edge", "foreign", "identity"])
def test_unexpected_or_malformed_data_never_enters_archive(upload_page, store, client, invalid):
    doc = json.loads(upload_page.session_state.upload)
    if invalid == "token":
        doc["nodes"][0]["properties"]["password"] = "secret"
    elif invalid == "partition":
        doc["nodes"][2]["properties"]["is_partition"] = 1
    elif invalid == "nested":
        doc["nodes"][0]["properties"]["description"] = {"sql": "secret"}
    elif invalid == "edge":
        doc["edges"][0]["properties"]["expression"] = "secret"
    elif invalid == "foreign":
        doc["nodes"].append({"label": "Database", "properties": {"database_id": "0", "name": "other"}})
    else:
        doc["nodes"][1]["properties"]["database_id"] = "0"
    payload = json.dumps(doc).encode()
    upload_page.session_state.upload = payload
    app = upload_page.run()
    assert not app.exception
    assert all(item.label != "单库结构文件用途" for item in app.radio)
    assert all(item.label != "保存上传的结构" for item in app.button)
    with pytest.raises(GraphConflict):
        store.save(client, payload)
    assert not store.path.exists()
    client.import_knowledge_graph.assert_not_called()
