"""导入的数据库和归属关系必须与预览、实际写入一致。仅使用内存记录。"""

from copy import deepcopy
from unittest.mock import MagicMock, Mock

import pytest

from core.knowledge.graph_json import infer_export_keys
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.neo4j_client import Neo4jClient


@pytest.fixture
def client():
    c = Neo4jClient("bolt://unused", "test", "test")
    c.driver = MagicMock()
    return c


def _legacy():
    return {
        "tables": [{"name": "orders", "database": "sales"}],
        "columns": [{"name": "amount", "table_name": "orders"}],
    }


def test_undeclared_database_one_never_enters_preview_or_writes(client):
    source = _legacy()
    before = deepcopy(source)
    expected = [{"database_id": "sales", "name": "sales"}]
    result = client.validate_knowledge_graph_json(source)
    assert result["database_refs"] == expected
    assert result["summary"] == {"tables": 1, "columns": 1, "edges": 2}
    session = client.driver.session.return_value.__enter__.return_value
    session.run.return_value = []
    preview = client.preview_knowledge_graph(source)
    assert session.run.call_args.args[1]["refs"] == expected
    client._execute_write_batch = Mock()
    stats = client.import_knowledge_graph(source, expected_preview=preview)
    assert stats["nodes"] == 3 and stats["relationships"] == 2
    writes = client._execute_write_batch.call_args.args[0]
    for _, params in writes[:3]:
        assert params["props"]["database_id"] == "sales"
    for _, params in writes[3:]:
        assert params["start_key"]["database_id"] == params["end_key"]["database_id"] == "sales"
    assert source == before


@pytest.mark.parametrize("existing_id,existing_name", [(0, "sales"), ("sales", "archive")])
def test_name_only_cannot_replace_unrelated_target_even_after_preview(client, existing_id, existing_name):
    source = client._legacy_to_v2(_legacy())
    before = deepcopy(source)
    conflict = [{
        "requested_id": "sales", "requested_name": "sales",
        "existing_id": existing_id, "existing_name": existing_name,
    }]
    session = client.driver.session.return_value.__enter__.return_value
    session.run.return_value = conflict
    with pytest.raises(GraphConflict, match="数据库 ID"):
        client.preview_knowledge_graph(source)
    tx = Mock()
    tx.run.return_value = conflict
    client.execute_write_transaction = lambda work: work(tx)
    result = client.import_knowledge_graph(source, overwrite=True)
    assert "数据库 ID" in result["error"]
    tx.run.assert_called_once()
    assert "DELETE" not in tx.run.call_args.args[0]
    assert source == before


@pytest.mark.parametrize("change", [
    lambda d: d["tables"][0].pop("database"),
    lambda d: d["tables"].append({"name": "orders", "database": "archive"}),
    lambda d: d["columns"][0].update(database="archive"),
    lambda d: d["columns"][0].update(table_name="unknown"),
    lambda d: d["tables"][0].update(database="live:mysql"),
    lambda d: d["tables"][0].update(columns=[{"name": "qty", "database": []}]),
    lambda d: d.update(concepts=[{"name": "cost", "related_tables": ["unknown"]}]),
    lambda d: d.update(relationships=[{
        "relationship_type": "CONNECTS", "from_table": "orders", "to_table": "orders",
        "from_database": "archive",
    }]),
])
def test_ambiguous_or_contradictory_legacy_ownership_never_writes(client, change):
    source = _legacy()
    change(source)
    assert "error" in client.import_knowledge_graph(source, overwrite=True)
    client.driver.session.assert_not_called()


def test_legacy_references_resolve_against_unique_declared_tables(client):
    source = _legacy()
    source["tables"][0]["columns"] = [{"name": "cid"}]
    source["tables"].append({"name": "customer", "database_id": 0, "database": "crm"})
    source["columns"][0].pop("table_name")
    source["relationships"] = [
        {"from_table": "orders", "to_table": "amount"},
        {"from_table": "orders", "from_column": "cid", "to_table": "customer", "to_column": "id"},
    ]
    source["concepts"] = [{"name": "cost", "related_tables": ["orders"]}]
    graph, errors = client._prepare_graph(source)
    assert not errors
    by_type = {e["type"]: e for e in graph["edges"]}
    assert by_type["CONNECTS"]["end"]["properties"]["database_id"] == 0
    for kind in ("CONNECTS", "HAS_COLUMN", "RELATED_TO"):
        assert by_type[kind]["start"]["properties"]["database_id"] == "sales"
    assert client.validate_knowledge_graph_json(source)["summary"] == {"tables": 2, "columns": 2, "edges": 6}


def _offline():
    return {
        "databases": [{"name": "sales", "database_id": 0}, {"name": "crm", "database_id": "0"}],
        "tables": [
            {"name": "orders", "database": "sales", "columns": [{"name": "customer_id"}]},
            {"name": "customer", "database": "crm"},
        ],
        "columns": [{"table_name": "customer", "name": "id"}],
        "relationships": [{
            "from_table": "orders", "from_column": "customer_id",
            "to_table": "customer", "to_column": "id", "weight": 0.5,
        }],
        "concepts": [{"name": "buyer", "mapped_tables": ["customer"], "related_tables": ["customer"]}],
    }


@pytest.mark.parametrize("kind", [None, "foreign_key", "FOREIGN_KEY"])
def test_offline_foreign_key_and_concept_mapping_preserve_builder_semantics(client, kind):
    source = _offline()
    if kind:
        source["relationships"][0]["relationship_type"] = kind
    original = deepcopy(source)
    graph, errors = client._prepare_graph(source)
    assert not errors
    join, mapping = graph["edges"][-2:]
    assert join["type"] == "CONNECTS" and mapping["type"] == "MAPPED_TO"
    assert join["properties"]["relationship_type"] == (kind or "foreign_key")
    assert join["properties"]["weight"] == 0.5 and join["properties"]["source"] == "manual"
    assert join["properties"]["join_type"] == "LEFT JOIN"
    assert join["start"]["properties"]["database_id"] == 0
    assert join["end"] == mapping["end"]
    assert mapping["start"]["label"] == "BusinessConcept"
    assert mapping["end"]["properties"] == {"database_id": "0", "name": "customer"}
    assert client.validate_knowledge_graph_json(source)["summary"] == {"tables": 2, "columns": 2, "edges": 6}
    assert source == original


@pytest.mark.parametrize("side", ["from_column", "to_column"])
def test_offline_join_column_must_belong_to_this_endpoint_when_known(client, side):
    source = _offline()
    source["relationships"][0][side] = "id" if side == "from_column" else "customer_id"
    assert side in client.import_knowledge_graph(source, overwrite=True)["error"]
    client.driver.session.assert_not_called()
    if side == "from_column":
        del source["tables"][0]["columns"]
    else:
        del source["columns"]
    assert client.validate_knowledge_graph_json(source)["valid"]


@pytest.mark.parametrize("mapped", ["orders", [None], ["missing"]])
def test_invalid_offline_concept_mapping_blocks_import(client, mapped):
    source = _offline()
    source["concepts"][0]["mapped_tables"] = mapped
    assert "error" in client.import_knowledge_graph(source, overwrite=True)
    client.driver.session.assert_not_called()


def test_offline_mapped_table_must_be_unique_across_databases(client):
    source = _offline()
    source["tables"].append({"name": "customer", "database_id": 0})
    source["columns"][0]["database_id"] = "0"
    source["relationships"][0]["to_database_id"] = "0"
    assert not client.validate_knowledge_graph_json(source)["valid"]
    source["concepts"][0]["database_id"] = "0"
    assert client.validate_knowledge_graph_json(source)["valid"]


@pytest.mark.parametrize("edge_index", [0, 1])
def test_composite_keys_alone_cannot_replace_ownership_edges(client, edge_index):
    graph = client._legacy_to_v2(_legacy())
    del graph["edges"][edge_index]
    assert "归属关系" in client.import_knowledge_graph(graph, overwrite=True)["error"]
    client.driver.session.assert_not_called()


def test_contains_and_reverse_column_edges_preserve_parent_and_direction(client):
    graph = client._legacy_to_v2(_legacy())
    db, table, column = graph["nodes"]
    graph["edges"] = [
        {"type": "CONTAINS", "start": db, "end": table},
        {"type": "HAS_TABLE", "start": db, "end": table},
        {"type": "BELONGS_TO", "start": column, "end": table},
    ]
    assert client.validate_knowledge_graph_json(graph)["valid"]
    session = client.driver.session.return_value.__enter__.return_value
    session.run.return_value = []
    client.preview_knowledge_graph(graph)
    assert "BELONGS_TO" in session.run.call_args.args[0]
    column["properties"] = {"name": "amount"}
    infer_export_keys({"d": db, "t": table, "c": column}, [
        ("d", "CONTAINS", "t", {}), ("c", "BELONGS_TO", "t", {}),
    ])
    assert column["properties"] == {"name": "amount", "database_id": "sales", "table_name": "orders"}
    graph["edges"][-1].update(start=table, end=column)
    assert not client.validate_knowledge_graph_json(graph)["valid"]


@pytest.mark.parametrize("kind", ["DERIVES_TO", "DEPENDS_ON"])
@pytest.mark.parametrize("first", [0, 1])
def test_mixing_keyed_and_unkeyed_lineage_edges_is_rejected_in_either_order(client, first, kind):
    graph = client._legacy_to_v2(_legacy())
    table = graph["nodes"][1]
    parallel = [{"type": kind, "start": table, "end": table, "properties": {}} for _ in range(2)]
    parallel[first]["properties"]["id"] = "lineage1"
    graph["edges"].extend(parallel)
    assert "并行关系" in client.import_knowledge_graph(graph, overwrite=True)["error"]
    client.driver.session.assert_not_called()
    parallel[1 - first]["properties"]["id"] = "lineage2"
    assert client.validate_knowledge_graph_json(graph)["valid"]
