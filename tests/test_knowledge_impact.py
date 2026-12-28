"""在内存中验证单库血缘遍历及 Streamlit 控件，无需连接 Neo4j。"""

from copy import deepcopy
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from app.knowledge_details import _impact_dot
from core.knowledge import details, lineage_impact as impact
from core.knowledge.graph_scope import GraphConflict


def _link(uid, kind="DERIVES_TO", **props):
    return {"target": uid, "kind": kind, **props}


def _table(uid, *targets, **props):
    return dict(uid=uid, name=uid, columns=[dict(uid=uid + ".id", name="id", inactive=False, links=[])],
                inactive=False, links=[_link(dst) for dst in targets]) | props


def _analyze(*tables, root="a", columns=False, upstream=False, hops=3, include=False):
    return impact.analyze(dict(database_id=0, tables=tables), root, columns=columns,
                          upstream=upstream, hops=hops, include_inactive=include)


def test_diamond_cycles_parallel_edges_and_upstream_flow():
    graph = [_table("a", "a", "c", "b", "b"), _table("b", "d"), _table("c", "d"),
             _table("d", "a", "e"), _table("e")]
    original = deepcopy(graph)
    result = _analyze(*graph)
    assert [h.name for h in result.hits] == list("abcde")
    assert result.hits[-1].path == (0, 1, 3, 4)
    assert [(i, j) for i, j, _ in result.edges] == [(0, 1), (0, 2), (1, 3), (2, 3), (3, 4)]
    assert not result.depth_limited and not result.size_limited
    result = _analyze(*graph, root="e", upstream=True, hops=2)
    assert [h.name for h in result.hits] == list("edbc")
    assert result.hits[-1].path == (3, 1, 0) and result.depth_limited
    assert [(i, j) for i, j, _ in result.edges] == [(1, 0), (2, 1), (3, 1)]
    assert graph == original


def test_typed_database_boundary_and_no_table_to_column_or_join_inference():
    a, b, c = _table("a", "b", "c.id", "unowned"), _table("b", database_id="0"), _table("c")
    a["links"].extend(_link("c", kind) for kind in ("CONNECTS", "DEPENDS_ON", "REFERENCES"))
    a["columns"][0]["links"] = [
        _link("c.id", expression="do not read", sql="do not read"),
        _link("b.id"), _link("c"), _link("elsewhere.id"),
    ]
    c["columns"][0]["links"] = [_link("d.id")]
    d = _table("d")
    data = [a, b, c, d]
    assert not _analyze(*data).edges
    fields = _analyze(*data, root="a.id", columns=True)
    assert [h.name for h in fields.hits] == ["a.id", "c.id", "d.id"]
    assert "do not read" not in repr(fields)
    c["columns"][0]["schema_owner"] = False
    assert not _analyze(*data, root="a.id", columns=True).edges
    for root in ("b", "a.id", "unowned"):
        with pytest.raises(GraphConflict):
            _analyze(*data, root=root)
    with pytest.raises(GraphConflict):
        _analyze(a, a)
    with pytest.raises(GraphConflict):
        impact.analyze({"database_id": False, "tables": [a]}, "a", columns=False, upstream=True, hops=1)


def test_loaded_projection_discards_edges_to_missing_endpoints_and_rejects_bad_id_types():
    table = _table("a", "b", "outside")
    rows = [
        dict(kind="database", db=0, info={"name": "shared"}),
        dict(kind="table", db=0, info=table),
        dict(kind="table", db=0, info=_table("b")),
    ]
    client = Mock()
    client.execute_query.return_value = rows
    data = details.load_details(client, 0)
    assert "outside" not in repr(data)
    assert len(impact.analyze(data, "a", columns=False, upstream=False, hops=1).edges) == 1
    client.execute_query.assert_called_once_with(details._DETAILS, {"db": 0}, raise_on_error=True)
    for invalid in (False, 0.0, "0"):
        table["columns"][0]["database_id"] = invalid
        with pytest.raises(GraphConflict):
            details.load_details(client, 0)


def test_retired_parent_invalidates_field_paths_and_current_tie_wins():
    a, b, c, d = _table("a", "b", "c"), _table("b", "d", inactive=True), _table("c", "d"), _table("d")
    a["columns"][0]["links"] = [_link("b.id")]
    b["columns"][0]["links"] = [_link("c.id")]
    fields = _analyze(a, b, c, root="a.id", columns=True)
    assert fields.excluded_inactive and not fields.edges
    fields = _analyze(a, b, c, root="a.id", columns=True, include=True)
    assert fields.hits[1].inactive and not fields.hits[2].inactive
    assert fields.hits[2].path_inactive and all(offline for _, _, offline in fields.edges)
    result = _analyze(a, b, c, d, include=True)
    assert result.hits[3].path == (0, 2, 3) and not result.hits[3].path_inactive
    a["links"][1]["is_current"] = False
    assert not _analyze(a, b, c, d).edges
    assert _analyze(a, b, c, d, include=True).hits[3].path_inactive
    a["links"].append(_link("c", is_current=True))
    assert [h.name for h in _analyze(a, b, c, d).hits] == list("acd")


def test_scan_and_output_limits_are_enforced(monkeypatch):
    for invalid in (0, True, 1.5, impact.MAX_HOPS + 1):
        with pytest.raises(ValueError):
            _analyze(_table("a"), hops=invalid)
    broad = [_table(str(i)) for i in range(40)]
    root = _table("a", *(t["uid"] for t in broad))
    result = _analyze(root, *broad)
    assert result.size_limited and len(result.hits) == impact.MAX_NODES
    dense = [_table(str(i), *map(str, range(8, 16))) for i in range(8)]
    result = _analyze(_table("a", *map(str, range(8))), *dense, *broad[8:16])
    assert result.size_limited and len(result.edges) == impact.MAX_EDGES
    monkeypatch.setattr(impact, "MAX_SCAN_EDGES", 5)
    with pytest.raises(OverflowError):
        _analyze(root, *broad)
    monkeypatch.setattr(impact, "MAX_SCAN_NODES", 10)
    with pytest.raises(OverflowError):
        _analyze(*broad, root="0")


def test_untrusted_labels_use_only_safe_short_dot_text():
    target = _table("b", name='"/>]; n5->n6;\n<svg>&' + "x" * 4096 + '\\N')
    dot = _impact_dot(_analyze(_table("a", "b"), target))
    assert dot.count("->") == 1 and 'n0 -> n1;' in dot
    assert "<" not in dot and "\\N" not in dot and len(dot) < 1024


def test_streamlit_switches_level_direction_depth_and_retired_objects():
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_details import _render_impact
data = st.session_state.example
_render_impact(data, data["tables"][0])
""")
    a, b, c = _table("a", "b"), _table("b", "c"), _table("c")
    c["columns"][0]["links"] = [_link("b.id", is_current=False)]
    b["columns"][0]["links"] = [_link("a.id")]
    app.session_state.example = dict(database_id="0", tables=[a, b, c])
    app.run()
    assert not app.exception and "n1 -> n2" in app.get("graphviz_chart")[0].proto.spec
    assert list(app.dataframe[0].value["跳数"]) == [1, 2]
    app.slider[0].set_value(1).run()
    assert not app.exception and any("第 1 跳" in c.value for c in app.caption)
    app.selectbox[0].select("字段 1 · id").run()
    assert not app.exception and app.info and not app.get("graphviz_chart")
    app.radio[0].set_value("上游").run()
    assert not app.exception and list(app.dataframe[0].value["对象"]) == ["1 · b.id"]
    app.slider[0].set_value(3).run()
    assert any("已排除" in c.value for c in app.caption)
    app.checkbox[0].check().run()
    assert not app.exception and list(app.dataframe[0].value["路径状态"]) == ["有效", "失效"]
    assert app.dataframe[0].value["最短路径"][1] == "2 · c.id → 1 · b.id → 0 · a.id"
    assert "style=dashed" in app.get("graphviz_chart")[0].proto.spec
