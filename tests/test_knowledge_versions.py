"""结构版本库、独立恢复及用户确认流程。不连接真实图库。"""
import json
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from app import knowledge_versions as ui
from core.knowledge import details
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.neo4j_client import Neo4jClient
from core.knowledge.versions import VersionStore, structure_digest


@pytest.fixture
def client():
    client = Neo4jClient("bolt://isolated", "reader", "unused")
    client.preview_knowledge_graph = Mock(return_value={"nodes": 0, "relationships": 0, "fingerprint": "empty"})
    client.import_knowledge_graph = Mock(return_value={"nodes": 3, "relationships": 2})
    return client


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "DATA_DIR", tmp_path)
    return ui._store()


def _payload(client, db=0, retired=True):
    entry = dict(database_id=db, selectable=True, counts=Counter(tables=1, columns=1))
    data = dict(database_id=db, name="sales", db_type="mysql", password="private", tables=[
        dict(name="orders", description="订单", columns=[
            dict(name="id", data_type="INT", schema_retired=retired)])])
    return details.export_structure(client, data, entry, 65536)


def test_active_saves_only_deduplicate_consecutive_identical_structures(store, client):
    assert store.list(client) == [] and not store.path.exists()
    first, created = store.save(client, _payload(client), " before ")
    assert first.note == "before" and created
    assert first.digest == structure_digest(_payload(client))
    assert store.save(client, _payload(client)) == (first, False)
    second, _ = store.save(client, _payload(client, retired=False))
    third, created = store.save(client, _payload(client))
    assert created and third.id > second.id and first.digest == third.digest
    assert store.list(client, 0) == [third, second, first]
    assert store.path.stat().st_mode & 0o077 == 0
    assert b"private" not in store.read(client, first)
    assert len(details.compare_structure(client, _payload(client, retired=False), store.read(client, first).decode())) == 1


def test_concurrent_save_creates_only_one_version(store, client):
    payload = _payload(client)
    with ThreadPoolExecutor(max_workers=6) as pool:
        records = list(pool.map(lambda _: store.save(client, payload), range(18)))
    assert sum(created for _, created in records) == 1
    assert len(set(version for version, _ in records)) == 1


def test_versions_scoped_to_graph_database_account_and_id_type(store, client):
    one, _ = store.save(client, _payload(client))
    two, _ = store.save(client, _payload(client, "0"))
    assert store.list(client, "0") == [two] and store.list(client, 0) == [one]
    for key in ("user", "uri", "database"):
        initial = getattr(client, key)
        setattr(client, key, "other")
        assert store.list(client) == []
        with pytest.raises(GraphConflict):
            store.restore_copy(client, one, "new")
        with pytest.raises(GraphConflict):
            store.delete(client, two)
        setattr(client, key, initial)
    with pytest.raises(GraphConflict):
        store.delete(client, replace(two, digest=one.digest))
    store.delete(client, two)
    with pytest.raises(GraphConflict):
        store.restore_copy(client, two, "other")
    assert store.list(client) == [one]
    client.import_knowledge_graph.assert_not_called()


@pytest.mark.parametrize("tamper", ["extra", "edge", "mixed", "version"])
def test_store_rejects_unexpected_metadata_and_scope(store, client, tamper):
    doc = json.loads(_payload(client))
    if tamper == "extra":
        doc["nodes"][0]["properties"]["password"] = "private"
    if tamper == "edge":
        doc["edges"][0]["properties"] = {"expression": "private"}
    if tamper == "mixed":
        doc["nodes"][-1]["properties"]["database_id"] = "0"
    if tamper == "version":
        doc["version"] = "1.0"
    with pytest.raises(GraphConflict):
        store.save(client, json.dumps(doc).encode())
    assert not store.path.exists()


def test_corrupt_or_unrelated_local_store_cannot_replace_current_schema(store, client, tmp_path):
    other = VersionStore(tmp_path / "unrelated.db", 65536)
    with sqlite3.connect(other.path) as conn:
        conn.execute("CREATE TABLE other(id)")
    original = other.path.read_bytes()
    with pytest.raises(GraphConflict):
        other.save(client, _payload(client))
    assert other.path.read_bytes() == original
    item, _ = store.save(client, _payload(client))
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE knowledge_versions SET payload=?", (b"{}",))
    with pytest.raises(GraphConflict):
        store.restore_copy(client, item, "copy")
    client.preview_knowledge_graph.assert_not_called()
    assert store.save(client, _payload(client))[1]


def test_copy_rebinds_all_nodes_edges_and_checks_empty_preview(store, client):
    source, _ = store.save(client, _payload(client))
    for name in ("sales", "  ", "x" * 129, "a\nb"):
        with pytest.raises(GraphConflict):
            store.restore_copy(client, source, name)
    client.preview_knowledge_graph.assert_not_called()
    new_id = store.restore_copy(client, source, "新库")
    assert new_id.startswith("copy:")
    doc, = client.import_knowledge_graph.call_args.args
    assert client.import_knowledge_graph.call_args.kwargs == dict(
        overwrite=False, expected_preview=client.preview_knowledge_graph.return_value)
    targets = doc["nodes"] + [e[k] for e in doc["edges"] for k in ("start", "end")]
    assert all(n["properties"]["database_id"] == new_id for n in targets)
    assert all(n["properties"]["name"] == "新库" for n in targets if n["label"] == "Database")
    assert doc["nodes"][0]["properties"]["schema_source"] == "schema_copy"
    assert doc["nodes"][-1]["properties"]["schema_retired"] is True
    assert client.validate_knowledge_graph_json(doc)["valid"]
    assert source.database_id == 0 and b"schema_copy" not in store.read(client, source)
    client.preview_knowledge_graph.return_value["nodes"] = 2
    with pytest.raises(GraphConflict):
        store.restore_copy(client, source, "冲突")
    client.preview_knowledge_graph.side_effect = OSError("private")
    with pytest.raises(GraphConflict) as caught:
        store.restore_copy(client, source, "断线")
    assert "private" not in str(caught.value)
    assert client.import_knowledge_graph.call_count == 1


def test_copy_longer_id_does_not_reapply_upload_limit_to_internal_document(store, client):
    raw = _payload(client)
    store.max_bytes = len(raw)
    version, _ = store.save(client, raw)
    store.restore_copy(client, version, "copy")
    doc, = client.import_knowledge_graph.call_args.args
    assert len(json.dumps(doc, ensure_ascii=False).encode()) > len(raw)
    assert client.validate_knowledge_graph_json(doc)["valid"]
    with pytest.raises(GraphConflict):
        store.save(client, raw + b" ")


def _page(client, current=None):
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_versions import render_versions, render_archive
c = st.session_state.app_context.neo4j_client
if st.session_state.payload:
    render_versions(c, dict(database_id=0), dict(name="sales"), st.session_state.payload)
render_archive(c)
""", default_timeout=15)
    app.session_state.app_context = SimpleNamespace(neo4j_client=client, refresh_knowledge_index=Mock())
    app.session_state.payload = current
    return app.run()


def test_ui_save_compare_remove_only_selected_version(store, client):
    app = _page(client, _payload(client))
    assert not app.exception and not store.path.exists()
    app.checkbox[0].check().run()
    app.text_input[0].input("v1").run()
    app.button[0].click().run()
    assert not app.exception and store.list(client)[0].note == "v1"
    app.session_state.payload = _payload(client, retired=False)
    app.selectbox[0].select(app.selectbox[0].options[0]).run()
    assert not app.exception and len(app.dataframe[0].value) == 1
    app.radio[0].set_value("删除本地版本").run()
    assert app.button[-1].disabled
    app.checkbox[-1].check().run()
    app.button[-1].click().run()
    assert not app.exception and not store.list(client)
    client.import_knowledge_graph.assert_not_called()


def test_ui_archive_copy_resets_confirmation_on_rename_and_success(store, client):
    store.save(client, _payload(client))
    app = _page(client)
    app.selectbox[0].select(app.selectbox[0].options[0]).run()
    app.radio[0].set_value("恢复为独立副本").run()
    assert app.button[0].disabled
    app.checkbox[0].check().run()
    assert not app.button[0].disabled
    app.text_input[0].input("restored").run()
    assert app.button[0].disabled and not app.checkbox[0].value
    app.checkbox[0].check().run()
    confirmed_key = app.checkbox[0].key
    app.button[0].click().run()
    assert not app.exception and app.session_state["_open_kb_details_id"].startswith("copy:")
    # st.rerun 后 AppTest 的旧控件树可能仍包含已清理的输入框。直接检查新一轮的控件状态。
    assert confirmed_key not in app.session_state
    assert [v for k, v in app.session_state.filtered_state.items() if k.startswith("mode_")] == ["查看"]
    assert client.import_knowledge_graph.call_count == 1
    app.session_state.app_context.refresh_knowledge_index.assert_called_once()
