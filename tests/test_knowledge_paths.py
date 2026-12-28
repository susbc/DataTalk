"""纯合成知识库中的 JOIN 路径、只读沙盒和 Streamlit 展示。"""

from copy import deepcopy
import json
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from app.knowledge_paths import _path_dot
from core.knowledge import details, join_paths as paths
from core.knowledge.graph_scope import GraphConflict


def _table(name, *keys, **attrs):
    return dict(name=name, uid=f"T:{name}", detached=False, inactive=False, links=[], columns=[
        dict(name=col, uid=f"C:{name}.{col}", data_type="INT", is_primary_key=col == "id",
             inactive=False, links=[]) for col in ("id", *keys)
    ]) | attrs


def _connect(a, b, left="id", right="id", source="manual_review", **kwargs):
    edge = dict(target=b["uid"], kind="CONNECTS", from_column=left, to_column=right,
                source=source, join_type="LEFT JOIN") | kwargs
    a["links"].append(edge)
    return edge


def _data(*tables, **attrs):
    return dict(database_id=0, uid="db:0", tables=list(tables)) | attrs


def _direct(**kwargs):
    a, b = _table("orders", "user_id"), _table("users")
    _connect(a, b, "user_id", **kwargs)
    return _data(a, b)


def _diamond():
    a = _table("orders", "project_id", "buyer", "shop_id")
    b = _table("projects")
    c = _table("shops", "customer")
    d = _table("users", "project_id")
    _connect(a, b, "project_id")
    _connect(d, b, "project_id", source="ddl_foreign_key", join_type="INNER JOIN")
    _connect(a, c, "shop_id", source="ddl_rule")
    _connect(c, d, "customer", source="ddl_foreign_key")
    _connect(a, d, "buyer", source="history_extracted")
    return _data(a, b, c, d)


def _find(data, **kwargs):
    return paths.find_paths(data, "orders", "users", **kwargs)


def test_reliable_bridges_beat_history_shortcut_and_preserve_original_directions():
    data = _diamond()
    before = deepcopy(data)
    report = _find(data)
    assert [p.tables for p in report.paths] == [
        ("orders", "projects", "users"), ("orders", "shops", "users"), ("orders", "users")
    ]
    assert [p.weakest_source for p in report.paths] == ["ddl_foreign_key", "ddl_rule", "history_extracted"]
    assert all(not p.preview_only for p in report.paths)
    assert not report.truncated and not report.search_limited
    assert data == before
    first, second = report.paths[0].steps
    assert first == paths.Step("orders", "project_id", "projects", "id", "LEFT JOIN", "manual_review")
    assert second == paths.Step("users", "project_id", "projects", "id", "INNER JOIN", "ddl_foreign_key")
    only, = _find(data, max_hops=1).paths
    assert only == report.paths[-1]
    reverse = paths.find_paths(data, "users", "orders")
    assert reverse.paths[0].tables == ("users", "projects", "orders")
    assert reverse.paths[0].steps == (second, first)
    data["tables"].reverse()
    for t in data["tables"]:
        t["links"].reverse()
        t["columns"].reverse()
    assert _find(data) == report


def test_simple_paths_stop_at_hop_limit_and_never_revisit_tables():
    nodes = [_table(f"t{i}") for i in range(paths.MAX_HOPS + 2)]
    for a, b in zip(nodes, nodes[1:]):
        _connect(a, b)
        _connect(a, a)
    data = _data(*nodes)
    assert not paths.find_paths(data, "t0", nodes[-1]["name"]).paths
    result, = paths.find_paths(data, "t0", nodes[-2]["name"]).paths
    assert len(set(result.tables)) == paths.MAX_HOPS + 1
    assert _path_dot(result).count("->") == paths.MAX_HOPS


def test_explicit_review_wins_over_other_sources_only_when_it_is_unambiguous():
    data = _direct()
    a, b = data["tables"]
    _connect(b, a, source="history_extracted", join_type="RIGHT JOIN")
    _connect(a, b, "user_id")
    expected = _find(data)
    assert expected.paths[0].steps[0].source == "manual_review"
    assert expected.paths[0].steps[0].from_column == "user_id"
    a["links"].reverse()
    data["tables"].reverse()
    assert _find(data) == expected
    _connect(a, b, join_type="INNER JOIN")
    result = _find(data, include_candidates=True)
    assert result.ambiguous_pairs == 1 and not result.paths


def test_source_order_and_conflicting_keys_without_manual_review():
    data = _direct(source="history_extracted")
    a, b = data["tables"]
    _connect(a, b, "user_id", source="ddl_foreign_key")
    assert _find(data).paths[0].weakest_source == "ddl_foreign_key"
    _connect(a, b, source="ddl_rule")
    assert not _find(data).paths


def test_historical_shortcut_cannot_replace_additional_conditions_on_a_reviewed_join():
    data = _direct(has_extra_condition=True)
    a, b = data["tables"]
    _connect(a, b, "user_id", source="history_extracted")
    assert not _find(data, include_candidates=True).paths
    a["links"][0]["has_extra_condition"] = False
    a["links"][1]["has_extra_condition"] = True
    assert _find(data).paths[0].weakest_source == "manual_review"


@pytest.mark.parametrize("attrs", [
    {"inactive": True}, {"is_current": False}, {"schema_retired": True},
    {"database_id": "0"}, {"schema_owner": False}, {"from_database_id": 1}, {"to_database_id": "0"},
    {"kind": "DERIVES_TO"}, {"kind": "REFERENCES"}, {"kind": "DEPENDS_ON"},
    {"target": "C:users.id"}, {"target": "missing"}, {"has_extra_condition": True},
    {"extra_condition": "secret"}, {"join_type": "NATURAL JOIN"}, {"join_type": None},
    {"join_type": "LEFT JOIN; SELECT secret"}, {"from_column": "user_Id"}, {"to_column": None},
    {"from_column": None, "to_column": None}, {"to_column": "other"}, {"shared": True},
])
def test_only_active_scoped_joins_with_complete_supported_keys(attrs):
    data = _direct(**attrs)
    assert not _find(data).paths
    if attrs.get("kind", "CONNECTS") == "CONNECTS" and not attrs.get("target"):
        assert not _find(data, include_candidates=True).paths


@pytest.mark.parametrize("attrs", [
    {"database_id": "0"}, {"schema_owner": False}, {"inactive": True}, {"is_current": False},
    {"schema_retired": True}, {"shared": True}, {"table_name": "users"}, {"is_partition": True},
    {"uid": None}, {"uid": "C:users.id"}, {"type": "VARCHAR(32)"}, {"data_type": "unknown"},
])
def test_columns_must_remain_current_owned_compatible_and_unique(attrs):
    data = _direct(source="ddl_rule")
    data["tables"][0]["columns"][1].update(attrs)
    assert not _find(data).paths


def test_duplicate_column_names_or_partial_composite_key():
    data = _direct()
    users = data["tables"][1]
    users["columns"].append(dict(name="ID", uid="other", data_type="INT", inactive=True))
    assert not _find(data).paths
    users["columns"][-1].update(name="tenant_id", is_primary_key=True)
    assert not _find(data).paths


@pytest.mark.parametrize("attrs", [
    {"database_id": "0"}, {"schema_owner": False}, {"inactive": True}, {"is_current": False},
    {"schema_retired": True}, {"shared": True}, {"detached": True}, {"hidden_columns": 1},
    {"uid": "T:orders"}, {"uid": "db:0"}, {"uid": ""}, {"detached": None},
])
def test_invalid_table_cannot_be_an_endpoint_or_intermediate(attrs):
    data = _diamond()
    data["tables"][1].update(attrs)
    assert "projects" not in paths.available_tables(data)
    with pytest.raises(GraphConflict):
        paths.find_paths(data, "orders", "projects")
    if attrs.get("uid") != "T:orders":
        assert all("projects" not in p.tables for p in _find(data).paths)


@pytest.mark.parametrize("attrs", [
    {"database_id": False}, {"database_id": "live:demo"}, {"is_current": False},
    {"schema_retired": True}, {"schema_owner": "0"},
])
def test_bad_database_is_rejected(attrs):
    data = _direct()
    data.update(attrs)
    with pytest.raises(GraphConflict):
        _find(data, include_candidates=True)


def test_ambiguous_names_self_path_and_malformed_identifiers_rejected():
    data = _direct()
    data["tables"].extend([_table("USERS", inactive=True), _table('bad" ] n0 -> n7 <script>')])
    assert paths.available_tables(data) == ["orders"]
    with pytest.raises(GraphConflict):
        _find(data)
    with pytest.raises(GraphConflict):
        paths.find_paths(data, "orders", "orders")


def test_named_connections_exclude_internal_tables_even_as_bridges_or_sandbox_endpoints():
    a, b, c = _table("orders"), _table("SQL_GENERATION_HISTORY"), _table("users")
    _connect(a, b)
    _connect(b, c)
    data = _data(a, b, c, db_type="mysql")
    assert _find(data).paths[0].tables == ("orders", "SQL_GENERATION_HISTORY", "users")
    data["database_id"] = "livedb:test"
    assert paths.available_tables(data) == ["orders", "users"]
    assert not _find(data, include_candidates=True).paths
    with pytest.raises(GraphConflict):
        paths.find_paths(data, "orders", "SQL_GENERATION_HISTORY")


def test_sandbox_requires_opt_in_and_never_fabricates_a_join_type(monkeypatch):
    users, orders = _table("users"), _table("orders", "user_id")
    items = _table("items", "order_id")
    _connect(items, orders, "order_id", source="ddl_foreign_key")
    data = _data(users, orders, items)
    original = deepcopy(data)
    discover = Mock(wraps=paths.join_discovery.discover_report)
    monkeypatch.setattr(paths.join_discovery, "discover_report", discover)
    assert not paths.find_paths(data, "items", "users").paths
    discover.assert_not_called()
    report = paths.find_paths(data, "items", "users", include_candidates=True)
    row, = report.paths
    assert row.preview_only and row.weakest_source == "candidate"
    assert row.steps[1] == paths.Step("orders", "user_id", "users", "id", None, "candidate", 90)
    assert json.loads(paths.export_report(report))["paths"][0]["preview_only"] is True
    assert "style=dashed" in _path_dot(row)
    assert not paths.find_paths(data, "items", "users").paths
    discover.assert_called_once()
    assert data == original


def test_invalid_reference_and_table_scope_do_not_reenter_via_candidates():
    data = _direct(kind="REFERENCES", from_database_id="0")
    assert not _find(data, include_candidates=True).paths
    data["tables"][0]["links"][0].update(from_database_id=None, has_extra_condition=True)
    assert not _find(data, include_candidates=True).paths


def test_json_report_and_dot_contain_only_structural_labels_and_direction():
    data = _direct(source="opaque_secret", uid="private", review_id="private",
                   join_sql="DROP SECRET", description="private", join_type=" left   JOIN ")
    data["tables"][0]["comment"] = "private"
    data["name"] = "private"
    result = paths.find_paths(data, "users", "orders")
    raw = paths.export_report(result).decode()
    report = json.loads(raw)
    step = report["paths"][0]["steps"][0]
    assert step["source"] == "other" and step["traversed_reverse"] is True
    assert step["join_type"] == "LEFT JOIN" and step["from_table"] == "orders"
    assert report["read_only"] and report["candidate_usage"] == "preview_only"
    dot = _path_dot(result.paths[0])
    assert "dir=back" in dot and "dashed" not in dot
    for marker in ("private", "secret", "db:0", "t:orders", "join_sql", "review_id"):
        assert marker not in (raw + dot).lower()
    bad = paths.Path(('x"/>]; n0->n2; <svg>\\N' + "x" * 400, "users"), result.paths[0].steps)
    dot = _path_dot(bad)
    assert dot.count("->") == 1 and "<" not in dot and "\\N" not in dot and len(dot) < 1024


def test_load_details_projection_and_legacy_missing_optional_fields():
    data = _direct()
    client = Mock()
    client.execute_query.return_value = [
        {"kind": "database", "db": 0, "info": {"name": "test", "uid": "db:0"}},
        *({"kind": "table", "db": 0, "info": t} for t in data["tables"]),
    ]
    assert _find(details.load_details(client, 0)).paths == _find(data).paths
    client.execute_query.assert_called_once()
    query = client.execute_query.call_args.args[0]
    for projected in ("e.schema_owner", "e.database_id", "e.from_database_id", "e.to_database_id",
                      "has_extra_condition", ".schema_retired", ".is_current"):
        assert projected in query
    assert "e.join_sql" not in query


def test_bounded_search_reports_all_truncations(monkeypatch):
    orders, users = _table("orders"), _table("users")
    bridges = [_table(f"bridge{i}", "owner") for i in range(paths.MAX_PATHS + 1)]
    for mid in bridges:
        _connect(orders, mid)
        _connect(mid, users, "owner")
    data = _data(orders, users, *bridges)
    report = _find(data)
    assert len(report.paths) == paths.MAX_PATHS and report.truncated
    assert [p.tables[1] for p in report.paths] == [b["name"] for b in bridges[:-1]]
    monkeypatch.setattr(paths, "MAX_EXPANSIONS", 1)
    assert _find(data).search_limited
    monkeypatch.setattr(paths, "MAX_EXPANSIONS", 20_000)
    heavy = _data(_table("orders", "user_id"), users,
                  *(_table(f"f{i}", "user_id") for i in range(200)))
    assert _find(heavy, include_candidates=True).candidates_limited


@pytest.mark.parametrize("option", ["MAX_TABLES", "MAX_COLUMNS", "MAX_LINKS"])
def test_input_scan_is_bounded(monkeypatch, option):
    monkeypatch.setattr(paths, option, 0)
    with pytest.raises(OverflowError):
        _find(_direct())


@pytest.mark.parametrize("args", [
    {"max_hops": False}, {"max_hops": 0}, {"max_hops": paths.MAX_HOPS + 1}, {"include_candidates": 1},
])
def test_invalid_search_options_rejected(args):
    with pytest.raises(ValueError):
        _find(_direct(), **args)


def test_read_only_streamlit_page_toggles_sandbox_graph_and_download():
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_paths import render_paths
render_paths(st.session_state.conn, st.session_state.example)
""")
    app.session_state.example = _data(_table("orders", "user_id"), _table("users"),
                                      _table("user_feedback"), database_id="livedb:test", db_type="mysql")
    client = Mock()
    app.session_state.conn = client
    app.run()
    assert not app.exception and not app.selectbox and not app.get("graphviz_chart")
    app.checkbox[0].check().run()
    assert any("内部表" in c.value for c in app.caption)
    assert "user_feedback" not in app.selectbox[0].options
    app.selectbox[0].select("users").run()
    app.selectbox[1].select("orders").run()
    assert not app.exception and app.info and not app.get("download_button")
    app.checkbox[1].check().run()
    assert not app.exception and "不参与 SQL 生成" in app.warning[0].value
    dot = app.get("graphviz_chart")[0].proto.spec
    assert "style=dashed" in dot and "dir=back" in dot
    assert list(app.dataframe[0].value["源字段"]) == ["orders.user_id"]
    assert list(app.dataframe[0].value["目标字段"]) == ["users.id"]
    assert list(app.dataframe[0].value["来源"]) == ["未确认候选"]
    assert list(app.dataframe[0].value["连接方式"]) == ["未选择"]
    assert app.get("download_button") and not app.button
    app.checkbox[1].uncheck().run()
    assert not app.exception and not app.get("graphviz_chart") and not app.get("download_button")
    assert not client.mock_calls


def test_streamlit_route_selection_and_hop_filter_update_graph_and_details():
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_paths import render_paths
render_paths(None, st.session_state.example)
""")
    app.session_state.example = _diamond()
    app.run()
    app.checkbox[0].check().run()
    app.selectbox[0].select("orders").run()
    app.selectbox[1].select("users").run()
    assert not app.exception and len(app.selectbox[2].options) == 3
    assert list(app.dataframe[0].value["来源"]) == ["人工确认", "声明外键"]
    assert list(app.dataframe[0].value["浏览方向"]) == ["顺向", "逆向"]
    app.selectbox[2].select(app.selectbox[2].options[1]).run()
    assert not app.exception and list(app.dataframe[0].value["来源"]) == ["命名推断", "声明外键"]
    app.slider[0].set_value(1).run()
    assert not app.exception and list(app.dataframe[0].value["来源"]) == ["历史 SQL"]
    assert app.get("graphviz_chart")[0].proto.spec.count("->") == 1
