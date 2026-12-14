"""仅使用内存文档，覆盖解析、导入校验和事务内写入计数。"""

import json
from contextlib import nullcontext
from copy import deepcopy
from unittest.mock import Mock

import pytest

from app.pages.kg_builder import _schema_hint
from core.knowledge.neo4j_client import Neo4jClient
from core.lineage import (
    HiveSqlLineageParser,
    LineageDocument,
    LineageNeo4jLoader,
    LineageValidator,
    ParseStatus,
    count_lineage_edges_for_db,
    lineage_template_json,
)
from core.lineage.models import ParseIssue


def _doc():
    return LineageDocument.from_dict(json.loads(lineage_template_json()))


def _load_and_record(doc):
    client = Mock()
    client.atomic_writes.return_value = nullcontext()
    result = LineageNeo4jLoader(client).load(doc, {"id": "sales"})
    batches = [
        (call.args[0], call.args[1]["rows"]) for call in client._execute_write.call_args_list
    ]
    assert result["written"] == sum(len(rows) for _, rows in batches)
    return result, batches


def test_template_counts_nodes_and_relationships_and_preserves_omitted_attributes():
    data = _doc().to_dict()
    table = data["tables"][0]
    del table["comment"], table["partition_keys"]
    first = table["columns"][0]
    table["columns"][0] = {"id": first["id"], "name": first["name"]}
    stats, batches = _load_and_record(LineageDocument.from_dict(data))
    assert stats == {"written": 36}
    tables = next(rows for query, rows in batches if "MERGE (n:Table" in query)
    columns = next(rows for query, rows in batches if "MERGE (n:Column" in query)
    assert "comment" not in tables[0]["props"] and "partition_keys" not in tables[0]["props"]
    assert columns[0]["props"] == {"name": first["name"]}
    assert columns[1]["props"]["comment"] == "用户ID"


def test_sql_export_does_not_turn_unknown_column_attributes_into_explicit_overrides():
    doc = HiveSqlLineageParser().parse("INSERT INTO ads.x (q) SELECT a.total FROM ods.t a")
    restored = LineageDocument.from_dict(doc.to_dict())
    _, batches = _load_and_record(restored)
    rows = next(rows for query, rows in batches if "MERGE (n:Column" in query)
    assert next(r["props"] for r in rows if r["id"].endswith(".total")) == {"name": "total"}
    first = _doc().to_dict()["tables"][0]["columns"][0]
    assert first["is_primary_key"] is False and first["is_nullable"] is True


def test_literal_expression_retained_without_inventing_a_source_edge():
    doc = HiveSqlLineageParser(schema_hint={"ads.x": {"one_col": "INT", "id": "INT"}}).parse(
        "INSERT OVERWRITE TABLE ads.x SELECT 1 AS one_col, t.id FROM ods.t t"
    )
    assert len(doc.column_lineage) == 2 and not doc.column_lineage[0].source_column_ids
    assert any("没有源字段" in w for w in LineageValidator().validate(doc)["warnings"])
    _, batches = _load_and_record(doc)
    edges = next(
        rows for query, rows in batches if "MATCH (s:Column" in query and "DERIVES_TO" in query
    )
    assert [e["source"] for e in edges] == ["column:hive:prod:ods.t.id"]


def test_catalog_identity_survives_join_and_dependencies():
    doc = HiveSqlLineageParser().parse(
        "INSERT INTO outcat.ads.x (q,r) SELECT a.id,b.id FROM east.ods.t a "
        "JOIN west.ods.t b ON a.id=b.id WHERE b.id>0"
    )
    assert not LineageValidator().validate(doc, replace_existing=True)["errors"]
    assert {edge.source_table_id for edge in doc.table_lineage} == {
        "table:east:prod:ods.t",
        "table:west:prod:ods.t",
    }
    assert all(edge.target_table_id == "table:outcat:prod:ads.x" for edge in doc.table_lineage)
    east, west = "column:east:prod:ods.t.id", "column:west:prod:ods.t.id"
    assert [edge.source_column_ids for edge in doc.column_lineage] == [[east], [west]]
    assert [edge.source_column_id for edge in doc.dependency_lineage] == [east, west, west]
    assert not any(t.catalog == "hive" for t in doc.tables)


@pytest.mark.parametrize("problem", ["empty", "select", "partial", "failed", "parse_error"])
def test_incomplete_input_never_starts_a_replacement(problem):
    doc = _doc()
    if problem == "empty":
        doc = LineageDocument()
    elif problem == "select":
        doc = HiveSqlLineageParser().parse("SELECT amount FROM ods.orders")
    elif problem == "parse_error":
        doc.parse_issues.append(ParseIssue(issue_code="UNRESOLVED", severity="ERROR"))
    else:
        doc.sql_versions[0].parse_status = ParseStatus(problem.upper())
    client = Mock()
    with pytest.raises(ValueError, match="覆盖"):
        LineageNeo4jLoader(client).load(doc, {"id": "sales"}, replace_existing=True)
    client.execute_query.assert_not_called()
    client.atomic_writes.assert_not_called()


@pytest.mark.parametrize("problem", ["blank", "wrong_process", "duplicate", "expanded", "direct"])
def test_import_rejects_bad_lineage_keys_and_owners(problem):
    doc = _doc()
    edge = doc.column_lineage[0]
    if problem == "blank":
        edge.id = " "
    elif problem == "wrong_process":
        process = deepcopy(doc.processes[0])
        process.id = "other"
        doc.processes.append(process)
        edge.process_id = process.id
    elif problem == "duplicate":
        edge.source_column_ids *= 2
    elif problem == "expanded":
        other = deepcopy(edge)
        other.id += "#0"
        edge.source_column_ids.append(doc.tables[0].columns[1].id)
        doc.column_lineage.append(other)
    else:
        edge.source_column_ids = []
    assert LineageValidator().validate(doc)["errors"]


@pytest.mark.parametrize("rows", [[], [{}], [{"count": None}], [{"count": -1}]])
def test_failed_edge_count_cannot_be_used_as_an_empty_database(rows):
    client = Mock()
    client.execute_query.return_value = rows
    with pytest.raises(ValueError):
        count_lineage_edges_for_db(client, 0)
    assert client.execute_query.call_args.kwargs["raise_on_error"]


def test_constraint_creation_failure_prevents_writes():
    client = Mock()
    client.execute_query.side_effect = RuntimeError("offline")
    with pytest.raises(RuntimeError):
        LineageNeo4jLoader(client).load(_doc())
    assert client.execute_query.call_args.kwargs["raise_on_error"]
    client.atomic_writes.assert_not_called()


@pytest.mark.parametrize("matches,inputs", [(1, 1), (3, 2), (2, 1)])
def test_each_input_must_match_once_including_equal_total_mismatch(matches, inputs):
    client = Neo4jClient("bolt://unused", "test", "test")
    tx = Mock()
    result = tx.run.return_value
    result.keys.return_value = ["lineage_rows", "lineage_inputs"]
    result.single.return_value = {"lineage_rows": matches, "lineage_inputs": inputs}
    client.execute_write_transaction = lambda work: work(tx)
    with pytest.raises(ValueError, match="血缘写入"):
        client._execute_write_batch([("WRITE", {"rows": [{}, {}]})])


@pytest.mark.parametrize("star", ["*", "t.*"])
def test_star_followed_by_another_projection_uses_final_positions(star):
    parser = HiveSqlLineageParser(
        schema_hint={
            "ods.t": {"a": "INT", "b": "INT"},
            "ads.x": {"q": "INT", "r": "INT", "s": "INT"},
        }
    )
    doc = parser.parse(f"INSERT OVERWRITE TABLE ads.x SELECT {star}, t.a FROM ods.t t")
    assert not doc.parse_issues
    assert [
        (e.source_column_ids[0].split(".")[-1], e.target_column_id.split(".")[-1])
        for e in doc.column_lineage
    ] == [("a", "q"), ("b", "r"), ("a", "s")]


def test_mismatched_projection_cannot_create_an_invented_column():
    parser = HiveSqlLineageParser(schema_hint={"ads.x": {"q": "INT"}})
    doc = parser.parse("INSERT OVERWRITE TABLE ads.x SELECT t.a, t.b FROM ods.t t")
    assert doc.sql_versions[0].parse_status == ParseStatus.PARTIAL
    assert not doc.column_lineage
    assert doc.parse_issues[0].issue_code == "INSERT_COLUMN_COUNT_MISMATCH"


def test_ddl_hints_do_not_cross_databases_or_parse_calls():
    parser = HiveSqlLineageParser(schema_hint={"ads.x": {"q": "INT"}})
    doc = parser.parse(
        "CREATE TABLE foo.t (private_x STRING); INSERT INTO ads.x SELECT * FROM bar.t"
    )
    assert not doc.column_lineage
    assert not parser.parse("INSERT INTO ads.x SELECT * FROM foo.t").column_lineage


def test_uploaded_metadata_does_not_fall_back_to_another_catalog():
    table = {
        "catalog": "hive",
        "environment": "prod",
        "database": "ods",
        "name": "t",
        "columns": [{"name": "private_x"}],
    }
    hints = _schema_hint(json.dumps({"tables": [table]}))
    assert set(hints) == {"hive.prod.ods.t"}
    with pytest.raises(ValueError):
        _schema_hint(json.dumps({"tables": [table, table]}))
    table["columns"] *= 2
    with pytest.raises(ValueError):
        _schema_hint(json.dumps({"tables": [table]}))
