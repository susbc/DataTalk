"""图谱文件的读写完整性，全部使用内存数据。"""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from core.knowledge.neo4j_client import Neo4jClient


@pytest.fixture
def client():
    instance = Neo4jClient("bolt://unused", "test", "test")
    instance.driver = Mock()
    instance._execute_write_batch = Mock()
    return instance


def _doc():
    db = {"label": "Database", "properties": {"database_id": 0, "name": "sales"}}
    table = {"label": "Table", "properties": {"database_id": 0, "name": "orders"}}
    col = {
        "label": "Column",
        "properties": {"database_id": 0, "table_name": "orders", "name": "qty"},
    }
    return {
        "nodes": [db, table, col],
        "edges": [
            {"type": "HAS_TABLE", "start": deepcopy(db), "end": deepcopy(table)},
            {"type": "HAS_COLUMN", "start": deepcopy(table), "end": deepcopy(col)},
        ],
    }


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["edges"][0]["end"]["properties"].update(name="absent"),
        lambda d: d["edges"][1]["end"]["properties"].update(database_id="0"),
        lambda d: d["nodes"].append(deepcopy(d["nodes"][1])),
        lambda d: d["edges"].append(deepcopy(d["edges"][0])),
        lambda d: d["nodes"][1]["properties"].update(database_id=False),
        lambda d: d["edges"][0]["end"].update(properties=1),
        lambda d: d["edges"][0].update(type="___"),
        lambda d: d.update(edges=1),
        lambda d: d.update(edges=None, databases=[]),
        lambda d: d.update(
            edges=[{"type": "HAS_TABLE", "start": d["nodes"][0], "end": d["nodes"][2]}]
        ),
        lambda d: d["edges"].append(
            {"type": "HAS_COLUMN", "start": d["nodes"][0], "end": d["nodes"][2]}
        ),
    ],
)
def test_invalid_document_cannot_trigger_cleanup(client, change):
    doc = _doc()
    change(doc)
    assert not client.validate_knowledge_graph_json(doc)["valid"]
    assert "error" in client.import_knowledge_graph(doc, overwrite=True)
    client._execute_write_batch.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    [
        {"tables": 123},
        {"tables": [{"columns": False}]},
        {"databases": [2]},
        {"relationships": [None]},
        {"columns": [None]},
        {"nodes": 2, "edges": []},
    ],
)
def test_invalid_json_shapes_do_not_crash_preview(client, bad):
    assert not client.validate_knowledge_graph_json(bad)["valid"]


@pytest.mark.parametrize(
    "extra",
    [
        {"tables": [{}]},
        {"tables": [{"name": "orders", "columns": [{}]}]},
        {"columns": [{"name": ""}]},
        {"concepts": [{"name": " "}]},
        {"concepts": [{"name": "order", "related_tables": "orders"}]},
        {"relationships": [{"from_table": "orders"}]},
        {
            "relationships": [
                {"from_table": "orders", "to_table": "items", "relationship_type": "?"}
            ]
        },
        {"tables": [{"name": "orders", "database_id": []}]},
        {"columns": [{"name": "qty", "table_name": ["orders"]}]},
        {"tables": [{"name": "orders", "columns": [{"name": "id", "database_id": False}]}]},
        {"tables": [{"name": "orders", "columns": [{"name": "id", "database_id": 1}]}]},
        {"tables": [{"name": "orders", "database_id": 0, "database": "other"}]},
        {"tables": [{"name": "orders"}, {"name": "orders"}]},
        {"relationships": [{"from_table": "orders", "to_table": "missing"}]},
        {"databases": [{"name": "a"}, {"name": "b"}], "tables": [{"name": "orders"}]},
        {"databases": [{"name": "sales"}, {}]},
    ],
)
def test_legacy_invalid_entries_block_overwrite_before_cleanup(client, extra):
    doc = {"databases": [{"database_id": 0, "name": "sales"}], **extra}
    assert not client.validate_knowledge_graph_json(doc)["valid"]
    assert "error" in client.import_knowledge_graph(doc, overwrite=True)
    client._execute_write_batch.assert_not_called()


def test_legacy_preserves_numeric_and_text_ids_for_identically_named_tables(client):
    refs = [{"database_id": 0, "name": "sales"}, {"database_id": "0", "name": "archive"}]
    graph = client._legacy_to_v2(
        {
            "databases": refs,
            "tables": [{"database_id": ref["database_id"], "name": "orders"} for ref in refs],
        }
    )
    assert client.validate_knowledge_graph_json(graph)["database_refs"] == refs
    assert len(graph["nodes"]) == 4


def test_legacy_column_inference_uses_database_and_name(client):
    refs = [{"database_id": 0, "name": "sales"}, {"database_id": 1, "name": "archive"}]
    doc = {
        "databases": refs,
        "columns": [{"name": "id", "database_id": i} for i in range(2)],
        "relationships": [
            {"from_table": table, "to_table": "id", "database_id": i}
            for i, table in enumerate(["orders", "items"])
        ],
    }
    assert client.validate_knowledge_graph_json(doc)["valid"]
    graph = client._legacy_to_v2(doc)
    assert [n["properties"]["table_name"] for n in graph["nodes"] if n["label"] == "Column"] == [
        "orders",
        "items",
    ]
    doc["relationships"].append({"from_table": "users", "to_table": "id", "database_id": 0})
    assert not client.validate_knowledge_graph_json(doc)["valid"]


def test_column_cannot_be_attached_to_another_declared_table(client):
    doc = _doc()
    other = {"label": "Table", "properties": {"database_id": 0, "name": "other"}}
    doc["nodes"].append(other)
    doc["edges"][1]["start"] = other
    assert "归属" in client.validate_knowledge_graph_json(doc)["errors"][0]


def test_snapshot_managed_database_rejects_manual_import(client):
    tx = Mock()
    tx.run.return_value = [{"requested_id": 0, "existing_id": 0, "managed": True}]
    with pytest.raises(ValueError, match="快照"):
        client._verify_import_targets(tx, _doc())


def test_stale_compatibility_fields_cannot_expand_concept_cleanup(client):
    doc = _doc()
    doc.update(datasource="other", concepts=[{"name": "do_not_delete"}])
    result = client.import_knowledge_graph(doc, overwrite=True)
    assert "error" not in result
    writes = client._execute_write_batch.call_args.args[0]
    assert all("DELETE c" not in query for query, _ in writes)


def test_foreign_semantic_concept_cannot_request_cleanup(client):
    doc = _doc()
    doc["nodes"].append(
        {
            "label": "BusinessConcept",
            "properties": {
                "name": "metric:other:total",
                "datasource": "other",
                "source": "git_semantic_model",
            },
        }
    )
    assert "error" in client.import_knowledge_graph(doc, overwrite=True)
    client._execute_write_batch.assert_not_called()


def _rows(kind):
    def node(label, key, props, target=None):
        return {
            "labels": [label],
            "node_id": key,
            "properties": props,
            "outgoing": [
                {
                    "type": kind or ("HAS_TABLE" if key == "d" else "HAS_COLUMN"),
                    "target": target,
                    "properties": {},
                }
            ]
            if target
            else [],
        }

    return [
        node("Column", "c", {"name": "amount"}, None),
        node("Table", "t", {"name": "orders"}, "c"),
        node("Database", "d", {"database_id": 0, "name": "sales"}, "t"),
    ]


@pytest.mark.parametrize("kind", [None, "CONTAINS"])
def test_export_infers_ids_in_memory_and_resolves_edges_by_node(client, kind):
    rows = _rows(kind)
    client._execute_write = Mock()
    client.execute_query = Mock(return_value=rows)
    exported = client.export_knowledge_graph()
    client._execute_write.assert_not_called()
    client.execute_query.assert_called_once()
    assert "SET " not in client.execute_query.call_args.args[0]
    assert exported["columns"] == [{"database_id": 0, "table_name": "orders", "name": "amount"}]
    assert len(exported["edges"]) == 2
    assert rows == _rows(kind)
    assert client.validate_knowledge_graph_json(exported)["valid"]
    del client._execute_write
    assert client.import_knowledge_graph(exported, overwrite=True)["relationships"] == 2


@pytest.mark.parametrize("issue", ["orphan", "shared", "stale", "mismatch"])
def test_export_refuses_to_silently_drop_or_guess_owners(client, issue):
    rows = _rows(None)
    if issue == "orphan":
        rows[1]["outgoing"] = []
    elif issue == "shared":
        other = deepcopy(rows[2])
        other.update(node_id="other", properties={"database_id": 2, "name": "other"})
        rows.append(other)
    elif issue == "stale":
        rows[2]["outgoing"][0]["target"] = "gone"
    else:
        rows[0]["properties"]["database_id"] = 5
    client.execute_query = Mock(return_value=rows)
    client._execute_write = Mock()
    assert client.export_knowledge_graph() == {}
    client._execute_write.assert_not_called()


@pytest.mark.parametrize("matched", [0, 2])
def test_ambiguous_or_missing_relationship_aborts_transaction(matched):
    client = Neo4jClient("bolt://unused", "test", "test")
    tx = Mock()
    result = tx.run.return_value
    result.keys.return_value = ["imported_relationships"]
    result.single.return_value = {"imported_relationships": matched}
    client.execute_write_transaction = lambda work: work(tx)
    with pytest.raises(ValueError, match="唯一写入"):
        client._execute_write_batch([("WRITE", {})], expected_relationships=1)


@pytest.mark.parametrize(
    "preview,current",
    [
        ([], [{"database_id": 0, "name": "sales"}]),
        ([{"database_id": 0, "name": "sales"}], []),
        ([{"database_id": 0, "name": "sales"}], [{"database_id": 0, "name": "archive"}]),
    ],
)
def test_import_preview_is_rechecked_in_write_transaction(client, preview, current):
    tx = Mock()
    tx.run.return_value = current
    client.import_knowledge_graph(_doc(), overwrite=bool(preview), expected_existing=preview)
    with pytest.raises(ValueError, match="预览"):
        client._execute_write_batch.call_args.kwargs["preflight"](tx)
    tx.run.assert_called_once()


def test_plain_concept_cannot_replace_an_existing_semantic_concept(client):
    doc = {
        "nodes": [{"label": "BusinessConcept", "properties": {"name": "metric:finance:total"}}],
        "edges": [],
    }
    tx = Mock()
    tx.run.return_value = [{"conflict": 1}]
    client.import_knowledge_graph(doc)
    with pytest.raises(ValueError, match="概念"):
        client._execute_write_batch.call_args.kwargs["preflight"](tx)


def test_parallel_lineage_references_remain_distinct(client):
    doc = _doc()
    for key in ("first", "second"):
        doc["edges"].append(
            {
                "type": "DERIVES_TO",
                "start": doc["nodes"][1],
                "end": doc["nodes"][1],
                "properties": {"id": key},
            }
        )
    assert client.import_knowledge_graph(doc)["relationships"] == 4
    batch = client._execute_write_batch.call_args
    assert batch.kwargs["expected_relationships"] == 4
    assert [
        params["rel_key"]["relationship_key"] for q, params in batch.args[0] if "DERIVES_TO" in q
    ] == [
        "first",
        "second",
    ]
