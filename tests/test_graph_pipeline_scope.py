"""构建流水线及历史增强不能把同名表挂到其他库。"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from core.graph_builder.extractors.base import BaseExtractor
from core.graph_builder.extractors.offline_extractor import OfflineExtractor
from core.graph_builder.loader.weight_initializer import rebalance_with_history
from core.graph_builder.main import GraphBuilderPipeline
from core.graph_builder.models import (
    BusinessConceptIR, ColumnIR, DatabaseIR, RelationshipIR, SchemaExtractResult, TableIR,
)
from core.knowledge.neo4j_client import Neo4jClient


def _extract(tmp_path, **data):
    source = tmp_path / "source.json"
    source.write_text(json.dumps({
        "databases": [{"database_id": 0, "name": "sales"}, {"database_id": 2, "name": "other"}],
        **data,
    }), encoding="utf-8")
    return GraphBuilderPipeline().extract_from_json(str(source))


@pytest.mark.parametrize("target", [{}, {"database": "typo"}, {"database_id": 99},
                                   {"database_id": 0, "database": "other"}])
def test_table_requires_unambiguous_database(tmp_path, target):
    with pytest.raises(ValueError):
        _extract(tmp_path, tables=[{"name": "orders", **target}])


@pytest.mark.parametrize("target", [{"to_database": "typo"}, {"to_database_id": 2},
                                   {"to_database_id": 0, "to_database": "other"}, {"to_table": "missing"}])
def test_relationship_must_match_a_declared_table_in_its_database(tmp_path, target):
    with pytest.raises(ValueError):
        _extract(tmp_path, tables=[{"name": "orders", "database_id": 0}, {"name": "people", "database_id": 0}],
                 relationships=[{"from_table": "orders", "to_table": "people",
                                 "from_column": "uid", "to_column": "id", **target}])


def test_failed_id_lookup_stops_ddl_build():
    client = Mock()
    client.execute_query.side_effect = RuntimeError("driver details")
    with pytest.raises(ValueError, match="数据库 ID"):
        OfflineExtractor(neo4j_client=client)


def _source(db_id, name):
    return SchemaExtractResult(
        databases=[DatabaseIR(id=db_id, database_id=db_id, name=name)],
        tables=[
            TableIR(database_id=db_id, database=name, name="orders", columns=[
                ColumnIR(name="id", data_type="INT", is_primary_key=True),
                ColumnIR(name="person_id", data_type="INT"),
            ]),
            TableIR(database_id=db_id, database=name, name="person", columns=[
                ColumnIR(name=f"pk_{name}", data_type="INT", is_primary_key=True),
            ]),
        ],
    )


def test_ddl_inference_uses_primary_keys_from_each_database():
    first, second = _source(0, "first"), _source(3, "second")
    first.tables.extend(second.tables)
    joins = BaseExtractor._infer_relationships_from_schema(first)
    assert [(j.from_database_id, j.to_database_id, j.to_column) for j in joins] == [
        (0, 0, "pk_first"), (3, 3, "pk_second"),
    ]


def test_pipeline_never_picks_lowest_global_id_for_concepts_or_joins():
    client = Neo4jClient("bolt://unused", "test", "test")
    client.driver = MagicMock()
    session = client.driver.session.return_value.__enter__.return_value
    tx = Mock()
    session.execute_write.side_effect = lambda work: work(tx)
    pipeline = GraphBuilderPipeline(neo4j_client=client)
    pipeline.result = _source(0, "sales")
    pipeline.result.concepts = [BusinessConceptIR(name="Order", mapped_tables=["orders"])]
    pipeline.result.relationships = [
        RelationshipIR(from_table="orders", from_column="person_id", from_database="sales",
                       to_table="person", to_column="pk_sales", to_database="sales"),
    ]
    calls = []

    def run(query, params):
        calls.append((query, params))
        n = len(next(iter(params.values()))) if params and isinstance(next(iter(params.values())), list) else 1
        return [SimpleNamespace(data=lambda: {"count": n})]

    tx.run.side_effect = run
    stats = pipeline.load()
    session.execute_write.assert_called_once()
    session.run.assert_not_called()
    assert stats["weight_normalized"] == 1
    mapped, = [(q, p) for q, p in calls if "MAPPED_TO" in q]
    assert "database_id" in mapped[0] and "LIMIT 1" not in mapped[0]
    edges, = [p["relationships"] for q, p in calls if "MERGE (from)-[r:CONNECTS" in q]
    assert edges[0]["from_database_id"] == edges[0]["to_database_id"] == 0


def test_history_rejects_ambiguous_endpoints_and_rolls_back_event():
    client = Mock()
    tx = Mock()
    client.execute_write_transaction.side_effect = lambda work: work(tx)

    def run(query, params):
        if "AS event_id" in query:
            return []
        if "CREATE (b:JoinLearningBatch)" in query:
            return Mock()
        if "RETURN from.database_id as database_id" in query:
            return [SimpleNamespace(data=lambda: {"database_id": 0}), SimpleNamespace(data=lambda: {"database_id": 2})]
        pytest.fail("歧义端点不能继续")

    tx.run.side_effect = run
    with pytest.raises(ValueError):
        rebalance_with_history([{"left_table": "orders", "right_table": "users",
                                 "from_column": "uid", "to_column": "id"}], client,
                               source_sql_id="sql", sql_sha256="a" * 64)


def test_inference_discards_ambiguous_cross_database_or_unknown_tables(monkeypatch):
    from core.graph_builder.enrichment import concept_tagger, relation_infer

    result = _source(0, "sales")
    result.tables.append(TableIR(database="finance", database_id=2, name="person"))
    result.tables.append(TableIR(database="finance", database_id=2, name="ledger"))
    model = Mock()
    monkeypatch.setattr(relation_infer, "create_llm", Mock(return_value=model))
    monkeypatch.setattr(concept_tagger, "create_llm", Mock(return_value=model))
    infer = relation_infer.RelationInferencer()
    model.invoke.return_value.content = json.dumps([
        {"from_table": "orders", "to_table": name, "from_column": "person_id", "to_column": "pk_sales"}
        for name in ("person", "ledger", "unseen")
    ])
    assert infer.infer(result) == []
    model.invoke.return_value.content = "not json"
    rel, = infer.infer(result)
    assert (rel.from_database_id, rel.to_database_id, rel.to_column) == (0, 0, "pk_sales")
    model.invoke.return_value.content = '{"person":{"tags":[]}, "orders":{"tags":[]}, "unseen":{"tags":[]}}'
    concept, = concept_tagger.ConceptTagger().generate(result)
    assert concept.mapped_tables == ["orders"]


def test_missing_write_does_not_commit_or_continue_to_statistics():
    client = Neo4jClient("bolt://unused", "test", "test")
    client.driver = MagicMock()
    session = client.driver.session.return_value.__enter__.return_value
    tx = Mock()
    tx.run.return_value = [SimpleNamespace(data=lambda: {"count": 0})]
    session.execute_write.side_effect = lambda work: work(tx)
    pipeline = GraphBuilderPipeline(neo4j_client=client)
    pipeline.result = _source(0, "sales")
    with pytest.raises(RuntimeError, match="装载数量"):
        pipeline.load()
    tx.run.assert_called_once()
    session.run.assert_not_called()


def test_failed_extraction_clears_prior_batch(tmp_path):
    pipeline = GraphBuilderPipeline()
    pipeline.result = _source(0, "sales")
    path = tmp_path / "invalid.json"
    path.write_text('{"databases":[{"name":"first"},{"name":"second"}],"tables":[{"name":"users"}]}')
    with pytest.raises(ValueError):
        pipeline.extract_from_json(str(path))
    with pytest.raises(ValueError, match="extract"):
        pipeline.load()


@pytest.mark.parametrize("status,is_live,target,learn", [
    ("success", 0, "0", True), ("success", 0, None, False), ("success", 1, "0", False),
    ("success", None, "0", False), ("pending", 0, "0", False), ("fail", 0, "0", False),
])
def test_history_confirmation_requires_known_valid_local_target(monkeypatch, status, is_live, target, learn):
    from streamlit.testing.v1 import AppTest
    from core.graph_builder.loader import weight_initializer
    record = {
        "id": 5, "generated_sql": "SELECT * FROM orders o JOIN person p ON o.person_id = p.id",
        "validation_status": status, "sql_dialect": "sqlite",
        "is_live_target": is_live, "target_database_id": target,
    }
    db = Mock()
    db.get_history_list.return_value = [record]
    db.get_history_detail.return_value = record
    apply = Mock(return_value={"created": 1, "updated": 0})
    monkeypatch.setattr(weight_initializer, "rebalance_with_history", apply)
    app = AppTest.from_string("from app.pages.history import show_history\nshow_history()")
    app.session_state["app_context"] = SimpleNamespace(db_client=db, neo4j_client=Mock(), conversation_store=None)
    app.run()
    next(b for b in app.button if b.label == "提取&增强").click().run()
    next(b for b in app.button if b.label == "确认增强到知识图谱").click().run()
    assert not app.exception
    if learn:
        apply.assert_called_once()
        assert apply.call_args.kwargs["database_id"] == "0"
    else:
        assert app.warning
        apply.assert_not_called()


@pytest.mark.parametrize("database_id", ["0", 0])
def test_history_text_id_cannot_choose_between_string_and_numeric_database(database_id):
    client = Mock()
    tx = Mock()
    client.execute_write_transaction.side_effect = lambda work: work(tx)
    tx.run.return_value = [SimpleNamespace(data=lambda: {"id": 0}), SimpleNamespace(data=lambda: {"id": "0"})]
    with pytest.raises(ValueError, match="原知识库"):
        rebalance_with_history(
            [{"left_table": "orders", "right_table": "users", "from_column": "uid", "to_column": "id"}],
            client, database_id=database_id, source_sql_id="history", sql_sha256="a" * 64,
        )
    tx.run.assert_called_once()
    query, params = tx.run.call_args.args
    assert "toString(coalesce(" in query and params == {"db": "0"}


def test_explicit_cross_database_relationship_keeps_each_endpoint_type(tmp_path):
    result = _extract(
        tmp_path, databases=[{"database_id": "0", "name": "old"}, {"database_id": 0, "name": "new"}],
        tables=[{"name": "orders", "database": "old"}, {"name": "orders", "database": "new"}],
        relationships=[{"from_table": "orders", "from_database_id": 0, "from_column": "uid",
                        "to_table": "orders", "to_database_id": "0", "to_column": "id"}],
    )
    edge, = result.relationships
    assert (edge.from_database, edge.from_database_id) == ("new", 0)
    assert (edge.to_database, edge.to_database_id) == ("old", "0")
