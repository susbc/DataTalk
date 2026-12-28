"""单库元数据检查的范围、误报防护、报告与界面定位。"""

import json
from copy import deepcopy
from unittest.mock import Mock

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from app.knowledge_quality import _messages
from core.knowledge import details, quality
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.neo4j_client import Neo4jClient


def _column(uid, name="id", **overrides):
    return dict(uid=uid, name=name, data_type="BIGINT", comment="internal description",
                inactive=False, links=[]) | overrides


def _table(uid, name, *columns, **overrides):
    return dict(uid=uid, name=name, columns=list(columns), description="internal description",
                inactive=False, links=[]) | overrides


def _db(*tables, database_id=0):
    return dict(database_id=database_id, name="sample", db_type="hive", tables=list(tables))


def _join(target, source="id", dest="id", **overrides):
    return dict(kind="CONNECTS", target=target, from_column=source, to_column=dest,
                operation="private", join_sql="private") | overrides


def test_skip_retired_and_expired_and_accept_hive_without_primary_keys():
    table = _table("a", "orders", _column("aa", data_type="  ", type="STRING"),
                   _column("ab", "old", schema_retired=True, data_type="", comment=""),
                   _column("ac", "id", inactive=True), description=" ", comment="use this")
    table["links"] = [
        _join("b", "old", "missing"), _join("b", "missing", "old"),
        _join("c", "missing"), _join("b", "missing", is_current=False), _join("b", "ID", "id"),
        _join("b", "missing", kind="DERIVES_TO"), _join("b", None, None, kind="REFERENCES"),
    ]
    db = _db(table, _table("b", "summary", _column("ba"), _column("bb", "old", inactive=True)),
             _table("c", "orders", schema_retired=True), _table("d", "other", _column("da", inactive=True)))
    original = deepcopy(db)
    report = quality.inspect_schema(db)
    assert (report.tables, report.columns, report.joins) == (3, 2, 1)
    assert report.findings == [] and db == original


def test_metadata_gaps_duplicate_names_and_conflicts_are_distinguished():
    bad = _table("a", "orders",
                 _column("aa", data_type=" ", comment=None, is_primary_key=True, is_nullable=True),
                 _column("ab"), description="\n", detached=True)
    report = quality.inspect_schema(_db(
        bad, _table("b", "orders"), _table("c", "orders", _column("ca"), schema="other"),
        _table("d", "restricted", hidden_columns=1)))
    errors = [i.code for i in report.findings if i.severity == "error"]
    assert sorted(errors) == sorted(["duplicate_table"] * 2 + ["duplicate_column"] * 2 + [
        "column_type", "detached", "empty_table", "hidden_columns",
    ])
    assert {i.code for i in quality.filtered(report, "tip", "", "")} == {
        "table_comment", "column_comment", "nullable_key",
    }
    found, = quality.filtered(report, "error", "column_type", "ORDeRs")
    assert (found.table_uid, found.column_uid) == ("a", "aa")
    assert quality.filtered(report, "tip", "column_type", "id") == []
    with pytest.raises(GraphConflict):
        quality.inspect_schema(_db(bad, bad))


@pytest.mark.parametrize("db,other", [(0, "0"), ("0", 0)])
def test_join_checks_require_visible_endpoints_and_never_copy_sql_or_external_names(db, other, monkeypatch):
    a = _table("a", "orders", _column("aa"), links=[
        _join("b", "id", "wrong_key"), _join("b", "id", "wrong_key"),
        _join("b", None, "id", kind="REFERENCES"),
        _join("b", None, None), _join("b", "private.name", "id"),
        _join("c", "private", "id"), _join("outside", "private", "id"),
        _join("d", "id", "hidden"), _join("e", "id", "not_declared"),
    ])
    b = _table("b", "users", _column("ba"), database_id=db)
    c = _table("c", "foreign_table", _column("ca"), database_id=other)
    d = _table("d", "partial", _column("da"), hidden_columns=1)
    report = quality.inspect_schema(_db(a, b, c, d, _table("e", "empty"), database_id=db))
    issues = [i for i in report.findings if i.code.startswith("join")]
    assert [(i.code, i.table, i.column) for i in issues] == [
        ("join_missing", "users", "wrong_key"), ("join_incomplete", "orders", ""),
        ("join_missing", "orders", ""), ("join_unspecified", "orders", ""),
    ]
    assert quality.filtered(report, "error", "join_missing", "wrong_key") == issues[:1]
    payload = quality.report_bytes(report, issues, _messages())
    for forbidden in (b"private", b"foreign_table", b"hidden", b"internal description", b"uid", b"sql"):
        assert forbidden not in payload
    doc = json.loads(payload)
    assert doc["database"] == "sample" and doc["database_id"] == db
    assert doc["selected"] == len(doc["findings"]) == 4 and doc["total"] == 6
    assert doc["findings"][0]["related_table"] == "orders"
    monkeypatch.setattr(quality, "_REPORT_LIMIT", 30)
    with pytest.raises(OverflowError):
        quality.report_bytes(report, issues, _messages())


def test_quality_on_demand_filter_navigation_and_paging_do_not_query_again(monkeypatch):
    client = Neo4jClient("bolt://unused", "unused", "unused")
    cols = [_column(f"id_{n}", f"field_{n:03}", data_type=None) for n in range(75)]
    info = _table("t", "sample", *cols, description="")

    def query(statement, parameters=None, *, raise_on_error):
        assert raise_on_error
        db = dict(kind="database", db=0, info={"name": "sample"})
        if statement == details._OVERVIEW:
            return [db, dict(kind="counts", db=0, info=dict(tables=1, columns=75, active_tables=1,
                active_columns=75, eligible_tables=1, eligible_columns=75))]
        assert statement == details._DETAILS and parameters == {"db": 0}
        return [db, dict(kind="table", db=0, info=info)]

    client.execute_query = Mock(side_effect=query)
    check = Mock(wraps=quality.inspect_schema)
    monkeypatch.setattr(quality, "inspect_schema", check)
    files = {}
    monkeypatch.setattr(st, "download_button", lambda label, data, name, **kw: files.update({name: data}))
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_details import render_knowledge_details
render_knowledge_details(st.session_state.client)
""", default_timeout=10)
    app.session_state.client = client
    app.session_state["_open_kb_details_id"] = 0
    app.run()
    assert not app.exception and client.execute_query.call_count == 2
    check.assert_not_called()
    assert "schema_quality.json" not in files
    app.checkbox(key="kb_quality_0").check().run()
    assert not app.exception and client.execute_query.call_count == 4
    assert json.loads(files["schema_quality.json"])["selected"] == 76
    assert len(app.dataframe[1].value) == 50
    app.number_input(key="kb_quality_0_page").set_value(2).run()
    assert len(app.dataframe[1].value) == 26
    app.selectbox(key="kb_quality_0_level").select("异常").run()
    app.selectbox(key="kb_quality_0_type").select("缺少字段类型").run()
    app.text_input(key="kb_quality_0_search").input("field_070").run()
    assert not app.exception and json.loads(files["schema_quality.json"])["selected"] == 1
    selector = app.selectbox(key="kb_quality_0_focus")
    selector.select(selector.options[1]).run()
    assert not app.exception and list(app.dataframe[3].value["字段名"]) == ["field_070"]
    assert app.selectbox(key="kb_lineage_0_t_object").value == "字段 71 · field_070"
    app.selectbox(key="kb_quality_0_focus").select("显示全部表和字段").run()
    assert not app.exception and len(app.dataframe[3].value) == 75
