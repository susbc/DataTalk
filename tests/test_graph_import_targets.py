"""JSON 覆盖导入仅影响明确指定的数据库。"""
from unittest.mock import Mock

import pytest

from core.knowledge.neo4j_client import Neo4jClient


@pytest.fixture
def client():
    return Neo4jClient("bolt://unused", "test", "test")


def _payload(**database):
    return {"nodes": [{"label": "Database", "properties": database}], "edges": []}


def test_v2_preview_and_cleanup_ignore_legacy_mirrors_and_keep_zero(client):
    payload = _payload(database_id=0, id=8, name="sales")
    payload.update(databases=[{"database_id": 3}], tables=[{"name": "old", "database_id": 4}])
    target = {"database_id": 0, "name": "sales"}
    assert client.get_import_database_refs(payload) == [target]
    client.execute_query = Mock(return_value=[target])
    assert client.get_existing_import_databases(payload) == [target]
    tx = Mock()
    tx.run.return_value = []
    client.execute_write_transaction = lambda work: work(tx)
    client.clear_databases_from_import(payload)
    query, params = client.execute_query.call_args.args
    assert params == target
    assert "$database_id IS NULL AND d.name = $name" in query
    assert "coalesce(d.database_id, d.id) = $database_id" in query
    scope_query, scope = tx.run.call_args.args
    assert scope["refs"] == [target]
    assert "ref.database_id IS NULL AND d.name = ref.name" in scope_query
    assert "coalesce(d.database_id, d.id) = ref.database_id" in scope_query
    assert "NOT other IN targets" in tx.run.call_args_list[1].args[0]


def test_legacy_zero_preserved_in_node_keys_nested_columns_and_relationships(client):
    legacy = {
        "databases": [{"id": 9, "name": "archive"}, {"database_id": 0, "name": "sales"}],
        "tables": [
            {"database_id": 0, "name": "orders", "columns": [{"name": "amount"}]},
            {"database": "sales", "name": "items", "columns": [{"name": "price"}]},
        ],
        "columns": [{"database_id": 0, "table_name": "orders", "name": "id"}],
        "relationships": [{
            "relationship_type": "CONNECTS", "database_id": 9,
            "from_database_id": 0, "from_table": "orders",
            "to_database_id": 0, "to_table": "items",
        }],
    }
    graph = client._legacy_to_v2(legacy)
    assert {node["key"] for node in graph["nodes"]} == {
        "Database:9", "Database:0", "Table:0:orders", "Table:0:items",
        "Column:0:orders:amount", "Column:0:orders:id", "Column:0:items:price",
    }
    edge = next(edge for edge in graph["edges"] if edge["type"] == "CONNECTS")
    assert edge["start"]["key"] == "Table:0:orders"
    assert edge["end"]["key"] == "Table:0:items"
    client._execute_write = Mock()
    client._merge_node("Database", {"database_id": 0, "id": 9, "name": "sales"})
    query, params = client._execute_write.call_args.args
    assert "database_id: $key.database_id" in query
    assert params["key"]["database_id"] == 0


def test_legacy_name_only_does_not_infer_database_one(client):
    graph = client._legacy_to_v2({
        "databases": [{"name": "sales"}],
        "tables": [{"name": "orders", "columns": [{"name": "id"}]}],
    })
    assert client.get_import_database_refs(graph) == [{"database_id": None, "name": "sales"}]
    tx = Mock()
    tx.run.side_effect = [[{"requested_id": None, "existing_id": 0}], []]
    client._verify_import_targets(tx, graph)
    _, params = tx.run.call_args.args
    assert params["ids"] == [] and params["names"] == ["sales"]


@pytest.mark.parametrize("extra", [
    {"tables": [{"database_id": 2, "name": "sales"}]},
    {"tables": [{"database": "archive", "name": "sales"}]},
    {"columns": [{"database_id": 2, "table_name": "orders", "name": "id"}]},
    {"relationships": [{"from_database_id": 2, "from_table": "orders"}]},
])
def test_legacy_foreign_references_cannot_extend_declared_targets(client, extra):
    legacy = {"databases": [{"database_id": 0, "name": "sales"}], **extra}
    assert client.get_import_database_refs(legacy) == legacy["databases"]
    with pytest.raises(ValueError, match="声明范围"):
        client.get_existing_import_databases(legacy)
    with pytest.raises(ValueError, match="声明范围"):
        client._legacy_to_v2(legacy)


def test_legacy_without_database_list_previews_all_inferred_targets(client):
    legacy = {"columns": [{"database_id": 0, "table_name": "orders", "name": "id"}]}
    client.execute_query = Mock(return_value=[])
    client.get_existing_import_databases(legacy)
    assert client.execute_query.call_args.args[1]["database_id"] == 0


def test_conflicting_name_and_explicit_id_abort_before_cleanup(client):
    tx = Mock()
    tx.run.return_value = [{"requested_id": 0, "existing_id": 1}]
    with pytest.raises(ValueError, match="名称"):
        client._verify_import_targets(tx, _payload(database_id=0, name="archive"))
    tx.run.assert_called_once()
    assert tx.run.call_args.args[1]["refs"] == [{"database_id": 0, "name": "archive"}]


@pytest.mark.parametrize("label", ["Table", "Column"])
def test_out_of_scope_merge_key_is_rejected(client, label):
    payload = _payload(database_id=0, name="sales")
    payload["nodes"].append({
        "label": label, "properties": {"database_id": 1, "name": "id", "table_name": "orders"}
    })
    tx = Mock()
    tx.run.return_value = []
    with pytest.raises(ValueError, match="覆盖范围"):
        client._verify_import_targets(tx, payload)


def test_shared_table_or_column_aborts_overwrite_even_if_cleanup_skips_it(client):
    tx = Mock()
    tx.run.side_effect = [[], [{"conflict": 1}]]
    with pytest.raises(ValueError, match="共享"):
        client._verify_import_targets(tx, _payload(database_id=0, name="sales"))
    query, params = tx.run.call_args.args
    assert "[:HAS_TABLE|CONTAINS]->(t)" in query
    assert "[:HAS_COLUMN|CONTAINS]->(c)" in query
    assert "NOT other IN targets" in query
    assert params == {"ids": [0], "names": [], "keys": [0]}


def test_semantic_new_version_can_replace_the_same_database(client):
    payload = _payload(database_id="a" * 64, name="sales", datasource="sales",
                       source="git_semantic_model", semantic_version="v2")
    tx = Mock()
    tx.run.side_effect = [[{"requested_id": "a" * 64, "existing_id": "a" * 64}], []]
    client._verify_import_targets(tx, payload)
    assert tx.run.call_args.args[1]["ids"] == ["a" * 64]
