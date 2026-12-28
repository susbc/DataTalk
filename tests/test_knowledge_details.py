"""按库只读浏览、归属覆盖和结构导出。"""

import io
import json
from unittest.mock import Mock

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from core.knowledge import details
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.neo4j_client import Neo4jClient


def _row(kind, db, **info):
    return {"kind": kind, "db": db, "info": info}


def _catalogue():
    for db in (0, "0"):
        yield _row("database", db, name="shared", schema_source="named_live_db", schema_revision="rev")
        yield _row("counts", db, tables=2, active_tables=1, eligible_tables=1,
                   columns=3, active_columns=1, eligible_columns=1)


def _selected(db):
    return [
        _row("database", db, name="shared", schema_revision="rev", schema_diff_summary="同步完成",
             password="private", create_statement="private"),
        _row("table", db, name="orders", uid="a", inactive=False, links=[
            {"kind": "CONNECTS", "target": "outside", "operation": "private"},
            {"kind": "DERIVES_TO", "target": "b", "operation": "INSERT"},
        ], columns=[
            dict(name="id", data_type="BIGINT", uid="aa", inactive=False, links=[]),
            dict(name="old", uid="ab", schema_retired=True, inactive=True, comment="退役字段",
                 links=[{"kind": "DERIVES_TO", "target": "ba"}]),
        ]),
        _row("table", db, name="summary", uid="b", inactive=True, schema_retired=True,
             links=[], columns=[dict(name="total", uid="ba", inactive=True, links=[])]),
    ]


@pytest.fixture
def client():
    c = Neo4jClient("bolt://unused", "unused", "unused")

    def query(statement, parameters=None, *, raise_on_error):
        assert raise_on_error
        if statement == details._OVERVIEW:
            return list(_catalogue())
        assert statement == details._DETAILS
        return _selected(parameters["db"])

    c.execute_query = Mock(side_effect=query)
    c.validate_knowledge_graph_json = Mock(wraps=c.validate_knowledge_graph_json)
    return c


@pytest.mark.parametrize("db", [0, "0"])
def test_structure_roundtrip_is_scoped_and_read_only(client, db):
    entry, = [e for e in details.overview(client) if e["database_id"] == db]
    data = details.load_details(client, db)
    assert client.execute_query.call_args.args[1] == {"db": db}
    payload = details.export_structure(client, data, entry, 65536)
    client.validate_knowledge_graph_json.assert_called_once()
    assert b"private" not in payload and b"outside" not in payload and b"uid" not in payload
    doc = json.loads(payload)
    assert client.validate_knowledge_graph_json(doc)["summary"] == {"tables": 2, "columns": 3, "edges": 5}
    assert all(n["properties"]["database_id"] == db for n in doc["nodes"])
    assert {n["properties"]["name"] for n in doc["nodes"] if n["properties"].get("schema_retired")} == {
        "summary", "old",
    }
    assert {e["type"] for e in doc["edges"]} == {"HAS_TABLE", "HAS_COLUMN"}
    with pytest.raises(GraphConflict):
        details.export_structure(client, data, entry, 1)
    with pytest.raises(GraphConflict):
        details.export_structure(client, data, dict(entry, database_id="0" if db == 0 else 0), 65536)
    entry["counts"]["invalid_columns"] = 1
    with pytest.raises(GraphConflict):
        details.export_structure(client, data, entry, 65536)


def test_conflicting_and_orphan_owners_are_not_selectable(client):
    rows = list(_catalogue()) + [
        _row("database", 0, name="duplicate"), _row("database", False, name="bad_id"),
        _row("orphans", "0", orphans=2, active_orphans=1),
        _row("counts", "missing", tables=1, active_tables=1, eligible_tables=1),
    ]
    client.execute_query = Mock(return_value=rows)
    items = details.overview(client)
    entry, = [e for e in items if e["selectable"]]
    assert entry["database_id"] == "0"
    assert entry["counts"]["columns"] == 5 and entry["counts"]["active_columns"] == 2
    assert entry["counts"]["invalid_columns"] == 2
    assert all(e["counts"]["eligible_tables"] == 0 for e in items if not e["selectable"])
    for invalid in (False, 0.0, None, "", "live:reserved"):
        with pytest.raises(GraphConflict):
            details.load_details(client, invalid)
    for invalid_rows in ([], _selected("0"), _selected(0) + _selected(0)):
        client.execute_query = Mock(return_value=invalid_rows)
        with pytest.raises(GraphConflict):
            details.load_details(client, 0)


def test_search_and_lineage_are_local_even_with_same_names(client):
    data = details.load_details(client, 0)
    a, b = data["tables"]
    assert details.search_tables(data, "OrDeR") == [a]
    assert details.search_tables(data, "bigint") == [a]
    assert details.search_tables(data, "退役") == [a]
    assert details.search_tables(data, "total") == [b]
    links = details.adjacent_links(data, a)
    assert [(e["source"], e["target"]) for e in links] == [
        ("orders", "summary"), ("orders.old", "summary.total")
    ]
    assert all(e["direction"] == "out" and e["inactive"] for e in links)
    assert all(e["direction"] == "in" for e in details.adjacent_links(data, b))


def _page(client):
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_details import render_knowledge_details
render_knowledge_details(st.session_state.demo_client)
""", default_timeout=15)
    app.session_state.demo_client = client
    return app


def test_streamlit_overview_loads_lazily_and_shows_retirement(client):
    app = _page(client)
    app.run()
    assert not app.exception and client.execute_query.call_count == 1
    client.validate_knowledge_graph_json.assert_not_called()
    assert list(app.dataframe[0].value["字段归属覆盖"]) == ["1/1", "1/1"]
    assert list(app.dataframe[0].value["停用"]) == [3, 3]
    app.selectbox[0].select("shared · 0").run()
    assert not app.exception and not app.warning and len(app.get("download_button")) == 1
    assert client.execute_query.call_args.args[1]["db"] == 0
    assert any("同步完成" in text.value for text in app.text)
    assert list(app.dataframe[2].value["状态"]) == ["在用", "停用"]
    app.text_input[0].input("total").run()
    assert not app.exception
    assert list(app.dataframe[1].value["表名"]) == ["summary"]
    assert list(app.dataframe[2].value["状态"]) == ["停用"]
    assert list(app.dataframe[3].value["方向"]) == ["上游", "上游"]
    app.selectbox[0].select("shared · '0'").run()
    assert not app.exception and client.execute_query.call_args.args[1]["db"] == "0"


def _payload(client, db):
    entry, = [e for e in details.overview(client) if e["database_id"] == db]
    return details.export_structure(client, details.load_details(client, db), entry, 65536)


def test_local_comparison_checks_typed_id_name_and_inherited_retirement(client):
    current = _payload(client, 0)
    foreign = _payload(client, "0")
    client.execute_query = Mock(side_effect=AssertionError("文件对比不能访问图谱"))
    assert details.compare_structure(client, current, current.decode()) == []
    for prior in (foreign.decode(), current.decode().replace("shared", "other"),
                  '{"nodes":[]}', current.decode().replace('"schema_retired":true', '"schema_retired":"yes"')):
        with pytest.raises(GraphConflict):
            details.compare_structure(client, current, prior)
    old = json.loads(current)
    for node in old["nodes"]:
        p = node["properties"]
        if p["name"] == "summary":
            p["schema_retired"] = False
        if p["name"] == "id":
            p["data_type"] = "INT"
    old["nodes"] = [n for n in old["nodes"] if n["properties"]["name"] != "old"]
    old["edges"] = [e for e in old["edges"] if e["end"]["properties"]["name"] != "old"]
    changes = details.compare_structure(client, current, json.dumps(old))
    assert [(c["table"], c["column"]) for c in changes] == [
        ("orders", "id"), ("orders", "old"), ("summary", ""), ("summary", "total")
    ]
    assert changes[0]["before"]["data_type"] == "INT" and changes[0]["after"]["data_type"] == "BIGINT"
    assert changes[1]["before"] is None and changes[1]["after"]["schema_retired"]
    assert all(not c["before"]["schema_retired"] and c["after"]["schema_retired"] for c in changes[2:])
    client.execute_query.assert_not_called()


def test_open_after_build_and_opt_in_comparison(client, monkeypatch):
    prior = _payload(client, 0).replace(b"BIGINT", b"INT")
    upload = Mock(return_value=io.BytesIO(prior))
    monkeypatch.setattr(st, "file_uploader", upload)
    app = _page(client)
    app.session_state["_open_kb_details_id"] = 0
    app.run()
    assert not app.exception and app.selectbox[0].value == "shared · 0"
    assert "_open_kb_details_id" not in app.session_state
    upload.assert_not_called()
    app.checkbox[0].check().run()
    assert not app.exception and not app.warning
    assert upload.call_args.kwargs["key"] == "kb_compare_upload_0"
    assert "BIGINT" in app.dataframe[1].value["当前结构"][0]
    app.session_state["_open_kb_details_id"] = "0"
    app.run()
    assert not app.exception and app.selectbox[0].value == "shared · '0'"
    assert not app.checkbox[0].value
    for invalid in (False, "missing"):
        app.session_state["_open_kb_details_id"] = invalid
        app.run()
        assert not app.exception and app.selectbox[0].value is None
        assert len(app.dataframe) == 1 and not app.get("download_button")
