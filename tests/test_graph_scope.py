"""图谱内容与用户确认绑定，覆盖与清空限定在事务内核对过的节点和关系。"""

from copy import deepcopy
from unittest.mock import MagicMock, Mock

import pytest

from core.knowledge.graph_scope import GraphConflict, read_scope
from core.knowledge.neo4j_client import Neo4jClient


def _rows():
    edge = ["r", "HAS_TABLE", "db", "table", {"weight": 1}]
    return [
        {
            "uid": "db",
            "labels": ["Database"],
            "props": {"database_id": 0, "name": "sales"},
            "edges": [edge],
        },
        {
            "uid": "table",
            "labels": ["Table"],
            "props": {"name": "orders", "note": "private_note"},
            "edges": [edge],
        },
    ]


def _scope(rows):
    tx = Mock()
    tx.run.return_value = rows
    return read_scope(tx)


@pytest.mark.parametrize(
    "change",
    [
        lambda rows: rows[1]["props"].update(note="new"),
        lambda rows: rows[1]["labels"].append("Other"),
        lambda rows: rows[0]["edges"][0][4].update(weight=2),
        lambda rows: rows[0]["edges"][0].__setitem__(slice(2, 4), ["table", "db"]),
        lambda rows: rows[0]["edges"][0].__setitem__(1, "CONTAINS"),
    ],
)
def test_same_counts_and_database_id_do_not_authorize_changed_contents(change):
    old = _scope(_rows()).preview
    assert old["nodes"] == 2 and old["relationships"] == 1
    assert old["databases"] == [{"database_id": 0, "name": "sales"}]
    assert "private_note" not in str(old)
    rows = _rows()
    change(rows)
    new = _scope(rows)
    with pytest.raises(GraphConflict, match="预览"):
        new.verify(old)


def test_digest_stable_for_unordered_properties_and_relationships():
    rows = _rows()
    for row in rows:
        row["edges"].append(["other", "REF", "table", "db", {}])
    changed = deepcopy(rows)
    for row in changed:
        row["edges"].reverse()
        row["props"] = dict(reversed(row["props"].items()))
    _scope(changed).verify(_scope(rows).preview)


@pytest.mark.parametrize(
    "edge",
    [
        ["x", "READS", "process", "table", {}],
        ["x", "CONNECTS", "table", "archive", {}],
        ["x", "DERIVES_TO", "archive", "table", {}],
        ["x", "MAPPED_TO", "concept", "table", {}],
    ],
)
def test_no_delete_when_either_endpoint_is_outside_the_target(edge):
    rows = _rows()
    rows[1]["edges"].append(edge)
    tx = Mock()
    with pytest.raises(GraphConflict, match="范围外"):
        _scope(rows).delete(tx)
    tx.run.assert_not_called()


@pytest.mark.parametrize("nodes,rels", [(1, 1), (2, 0), (2, 1)])
def test_delete_only_reviewed_edges_then_nodes_and_reject_counter_mismatch(nodes, rels):
    scope = _scope(_rows())
    tx = Mock()
    tx.run.return_value.consume.return_value.counters = Mock(
        nodes_deleted=nodes, relationships_deleted=rels
    )
    if nodes == 2 and rels == 1:
        assert scope.delete(tx) == {"nodes": 2, "relationships": 1}
    else:
        with pytest.raises(GraphConflict):
            scope.delete(tx)
    assert tx.run.call_args_list[0].args[1]["ids"] == ["r"]
    if rels:
        assert tx.run.call_args_list[1].args[1]["ids"] == ["db", "table"]
    assert all("DETACH" not in call.args[0] for call in tx.run.call_args_list)


@pytest.mark.parametrize("clear", [True, False])
def test_same_size_change_between_confirmation_and_write_stops_both_actions(clear):
    client = Neo4jClient("bolt://unused", "test", "test")
    client.driver = Mock()
    tx = Mock()
    tx.run.return_value = _rows()
    client.execute_write_transaction = lambda work: work(tx)
    client._verify_import_targets = Mock()
    rows = _rows()
    rows[1]["props"]["note"] = "earlier"
    preview = _scope(rows).preview
    if clear:
        result = client.clear_knowledge_graph(expected_preview=preview)
    else:
        result = client.import_knowledge_graph(
            {"databases": [{"database_id": 0, "name": "sales"}]},
            overwrite=True,
            expected_preview=preview,
        )
    assert "预览" in result["error"] and result["nodes"] == result["relationships"] == 0
    tx.run.assert_called_once()
    assert "DELETE" not in tx.run.call_args.args[0]


def test_concept_only_import_detects_existing_concept_and_its_other_links():
    client = Neo4jClient("bolt://unused", "test", "test")
    client.driver = MagicMock()
    session = client.driver.session.return_value.__enter__.return_value
    row = {"uid": "c", "labels": ["BusinessConcept"], "props": {"name": "cost"}, "edges": []}
    session.run.return_value = [row]
    payload = {"concepts": [{"name": "cost"}]}
    preview = client.preview_knowledge_graph(payload)
    assert preview["nodes"] == preview["concepts"] == 1 and not preview["databases"]
    assert session.run.call_args.args[1] == {"refs": [], "concepts": ["cost"], "datasources": []}
    row["edges"].append(["cross", "MAPPED_TO", "c", "elsewhere", {}])
    with pytest.raises(GraphConflict):
        client.preview_knowledge_graph(payload)


class _State(dict):
    initialized = True


def test_clear_confirmation_bound_to_target_user_and_first_reviewed_contents(monkeypatch):
    from app.pages import knowledge_management as page

    ui = MagicMock()
    ui.session_state = _State()
    ui.columns.return_value = [MagicMock(), MagicMock()]
    ui.checkbox.return_value = True
    ui.button.return_value = False
    monkeypatch.setattr(page, "st", ui)
    monkeypatch.setattr(page, "_t", lambda value: value)
    client = Mock(uri="bolt://unused", database="one", user="a")
    counts = {"nodes": 2, "relationships": 1}
    client.preview_knowledge_graph.side_effect = [dict(counts, revision=str(i)) for i in range(3)]
    page._show_clear_controls(client, counts)
    first = ui.checkbox.call_args.kwargs["key"]
    client.database = "two"
    ui.button.return_value = True
    page._show_clear_controls(client, counts)
    second = ui.checkbox.call_args.kwargs["key"]
    client.user = "b"
    page._show_clear_controls(client, counts)
    assert len({first, second, ui.checkbox.call_args.kwargs["key"]}) == 3
    client.clear_knowledge_graph.assert_not_called()
    client.clear_knowledge_graph.return_value = {"error": "changed"}
    page._show_clear_controls(client, counts)
    client.clear_knowledge_graph.assert_called_once_with(
        expected_preview=dict(counts, revision="2")
    )
    assert "_clear_graph_preview" not in ui.session_state
