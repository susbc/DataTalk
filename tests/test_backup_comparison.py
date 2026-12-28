"""完整备份只读核验，使用内存事务及 Streamlit 测试运行器。"""
import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import streamlit as st
from neo4j.time import Date
from streamlit.testing.v1 import AppTest

from core.knowledge import backup
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.neo4j_client import Neo4jClient


class Reader:
    def __init__(self, rows):
        self.rows = rows
        self.scans = 0

    def run(self, query):
        if query == backup.GRAPH_COUNTS:
            return SimpleNamespace(single=lambda strict: {
                "nodes": len(self.rows),
                "relationships": sum(len(row["outgoing"]) for row in self.rows),
            })
        assert query == backup._READ, "只应执行只读查询"
        self.scans += 1
        return deepcopy(self.rows)


def _bind(rows):
    tx = Reader(rows)
    client = Neo4jClient("bolt://offline.invalid", "test", "test")
    client.driver = Mock()
    session = Mock()
    client.driver.session.return_value.__enter__ = Mock(return_value=session)
    client.driver.session.return_value.__exit__ = Mock(return_value=False)
    session.execute_read.side_effect = lambda work: work(tx)
    client.execute_write_transaction = Mock(side_effect=AssertionError("禁止写入"))
    client.execute_query = Mock(return_value=[{"n": 1}])
    payload = backup.parse_json(backup.dump_graph(client, 1_000_000).decode())
    tx.scans = 0
    return client, tx, payload


def _edge(target, value):
    return dict(target=target, kind="READS", props=dict(weight=value))


@pytest.fixture
def graph():
    return _bind([
        dict(uid="a", labels=["Task", "Process"], props=dict(enabled=True, sql="private SQL"),
             outgoing=[_edge("b", 1), _edge("b", 2), _edge("b", 2), _edge("a", 3)]),
        dict(uid="b", labels=["Table"], props=dict(d=Date(2026, 1, 1)), outgoing=[]),
        dict(uid="c", labels=[], props=dict(payload=bytearray(b"private")), outgoing=[]),
    ])


def test_reordered_internal_ids_labels_and_edges_match_without_property_disclosure(graph):
    client, tx, doc = graph
    preview = backup.preview_restore(client, doc)
    assert tx.scans == 0
    assert preview["node_types"] == {"Process:Task": 1, "Table": 1, "": 1}
    assert preview["relationship_types"] == {"READS": 4}
    assert preview["isolated_nodes"] == 1
    tx.rows.reverse()
    for item in tx.rows:
        item["uid"] = "fresh-" + item["uid"]
        item["labels"].reverse()
        item["outgoing"].reverse()
        for edge in item["outgoing"]:
            edge["target"] = "fresh-" + edge["target"]
    result = backup.compare_graph(client, doc)
    assert result["status"] == "equal"
    assert result["backup"] == result["current"]
    assert "private" not in str(result) and "fresh-" not in str(result)
    assert tx.scans == 2
    client.execute_write_transaction.assert_not_called()


@pytest.mark.parametrize("case, reason", [
    ("boolean", "node_properties"), ("date", "node_properties"),
    ("edge_type", "edge_properties"), ("multiplicity", "edge_properties"),
    ("direction", "topology"), ("loop", "topology"),
    ("label", "counts"), ("kind", "counts"), ("isolate", "counts"),
])
def test_equal_totals_do_not_prove_equality(graph, case, reason):
    client, tx, doc = graph
    process, table, _ = tx.rows
    edges = process["outgoing"]
    if case == "boolean":
        process["props"]["enabled"] = 1
    elif case == "date":
        table["props"]["d"] = "2026-01-01"
    elif case == "edge_type":
        edges[0]["props"]["weight"] = 1.0
    elif case == "multiplicity":
        edges[1]["props"]["weight"] = 1
    elif case == "direction":
        table["outgoing"].append(_edge("a", edges.pop(0)["props"]["weight"]))
    elif case == "loop":
        edges[-1]["target"] = "b"
    elif case == "label":
        process["labels"].remove("Task")
    elif case == "kind":
        edges[0]["kind"] = "WRITES"
    else:
        edges[0]["target"] = "c"
    result = backup.compare_graph(client, doc)
    assert result["status"] == "different" and result["reason"] == reason
    assert result["current"]["nodes"] == result["backup"]["nodes"]
    assert result["current"]["relationships"] == result["backup"]["relationships"]
    client.execute_write_transaction.assert_not_called()


def test_refinement_and_unresolved_symmetric_graph():
    # 相同属性的节点可通过相邻关系辨别。两个三环和一个六环的局部统计则相同。
    client, tx, doc = _bind([
        dict(uid=i, labels=["Item"], props={}, outgoing=[_edge((i + 1) % 6, 1)])
        for i in range(6)
    ])
    tx.rows[2]["outgoing"][0]["target"] = 0
    tx.rows[5]["outgoing"][0]["target"] = 3
    assert backup.compare_graph(client, doc)["status"] == "unknown"
    tx.rows[2]["outgoing"].clear()
    tx.rows[5]["outgoing"][0]["target"] = 0
    path = backup.parse_json(backup.dump_graph(client, 1_000_000).decode())
    tx.rows.reverse()
    assert backup.compare_graph(client, path)["status"] == "equal"


def test_tamper_or_unstable_read_never_reports_equality(graph):
    client, tx, doc = graph
    malformed = deepcopy(doc)
    malformed["edges"][0]["end"] = 999
    with pytest.raises(GraphConflict):
        backup.compare_graph(client, malformed)
    assert tx.scans == 0
    malformed["sha256"] = hashlib.sha256(backup._json(
        {k: malformed[k] for k in ("nodes", "edges")})).hexdigest()
    with pytest.raises(GraphConflict, match="端点"):
        backup.compare_graph(client, malformed)
    assert tx.scans == 0
    run = tx.run

    def changed(query):
        result = run(query)
        if query == backup._READ:
            tx.rows[0]["props"]["enabled"] = False
        return result

    tx.run = changed
    with pytest.raises(GraphConflict, match="已变化"):
        backup.compare_graph(client, doc)
    client.execute_write_transaction.assert_not_called()


def _app(graph, *, offline=False):
    client, _, doc = graph
    app = AppTest.from_string("""
import streamlit as st
from app.pages.knowledge_management import render_graph_import
render_graph_import(st.session_state.client, "", st.session_state.doc)
""", default_timeout=15)
    app.session_state.client = None if offline else client
    app.session_state.doc = doc
    return app.run()


def test_nonempty_graph_ui_only_compares_on_demand_and_invalidates_results(graph):
    client, tx, doc = graph
    app = _app(graph)
    assert not app.exception and tx.scans == 0
    assert [b.label for b in app.button] == ["与当前图库比对"]
    app.button[0].click().run()
    assert not app.exception and tx.scans == 2
    assert any("内容一致" in message.value for message in app.success)
    assert "private" not in str(app.session_state["_backup_comparison"])
    assert app.dataframe[0].value["差值（图库减备份）"].sum() == 0
    app.run()
    assert tx.scans == 2
    assert any("内容一致" in message.value for message in app.success)
    tx.rows[0]["outgoing"][0]["kind"] = "WRITES"
    app.button[0].click().run()
    assert tx.scans == 4 and not app.success
    assert any("内容不同" in message.value for message in app.warning)
    assert {-1, 1} <= set(app.dataframe[0].value["差值（图库减备份）"])
    app.session_state.doc = backup.parse_json(backup.dump_graph(client, 1_000_000).decode())
    app.run()
    assert "_backup_comparison" not in app.session_state
    assert not app.exception and not app.success
    assert all(button.label != "恢复完整图谱" for button in app.button)
    client.execute_write_transaction.assert_not_called()


def test_ui_read_failure_discards_success_without_printing_driver_exception(graph):
    client, tx, _ = graph
    app = _app(graph)
    app.button[0].click().run()
    assert app.success
    tx.run = Mock(side_effect=RuntimeError("private SQL"))
    app.button[0].click().run()
    assert not app.exception and not app.success
    assert "_backup_comparison" not in app.session_state
    assert any("无法确认图库内容" in w.value for w in app.warning)
    assert all("private" not in w.value for w in app.warning)
    client.execute_write_transaction.assert_not_called()


def test_empty_target_read_and_failed_read_do_not_authorize_restore(graph):
    client, tx, _ = graph
    client.execute_query.return_value = []
    tx.rows.clear()
    app = _app(graph)
    app.button[0].click().run()
    assert not app.exception and not app.success
    assert any("内容不同" in w.value for w in app.warning)
    assert app.button[-1].label == "恢复完整图谱" and app.button[-1].disabled
    app.session_state["_graph_seen"] = ("another revision",)
    app.run()
    assert tx.scans == 2 and "_backup_comparison" not in app.session_state
    client.execute_query.side_effect = RuntimeError("private SQL")
    app.run()
    assert not app.exception and not app.button
    assert len(app.dataframe) == 1
    assert all("private" not in warning.value for warning in app.warning)
    client.execute_write_transaction.assert_not_called()


def test_offline_preview_neither_connects_nor_exports_properties(graph, monkeypatch):
    download = Mock()
    monkeypatch.setattr(st, "download_button", download)
    connect = Mock(side_effect=AssertionError("离线测试禁止连接"))
    monkeypatch.setattr(Neo4jClient, "connect", connect)
    app = _app(graph, offline=True)
    assert not app.button and not app.exception
    assert len(app.dataframe) == 1
    payload = download.call_args.args[1]
    assert json.loads(payload)["relationship_types"] == {"READS": 4}
    assert b"private" not in payload
    connect.assert_not_called()
