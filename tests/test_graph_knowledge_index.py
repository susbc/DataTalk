"""血缘、旧图谱与命名连接的索引归属和刷新行为。"""

from unittest.mock import Mock

import pytest

from core.app_context import ApplicationContext
from core.embedding_factory import EmbeddingFactory
from core.knowledge.neo4j_client import Neo4jClient
from core.retrieval.bm25_tfidf import KnowledgeRetriever


def _graph(*records):
    graph = Neo4jClient("", "", "")
    graph.driver = Mock()
    graph.execute_query = Mock(return_value=list(records))
    graph.get_relationships = Mock(return_value=[])
    return graph


def _context(graph):
    config = {"neo4j_enabled": True, "faiss_enabled": False}
    ctx = ApplicationContext(config)
    ctx._neo4j_client = graph
    ctx._knowledge_retriever = KnowledgeRetriever(
        config=ctx._retriever_config(config),
        embedding_factory=EmbeddingFactory(provider="offline", dimensions=8),
    )
    return ctx


def test_mixed_graph_uses_containment_and_preserves_legacy_columns():
    graph = _graph(
        {"name": "facts", "owner_ids": ["kb:hive"], "columns": [{"name": "amount"}]},
        {"name": "users", "database_id": 0, "columns": [{"name": "id", "type": "INT"}]},
        {"name": "empty", "database_id": "a", "owner_ids": ["a"], "columns": []},
    )
    data = graph.get_schema_metadata()
    query = graph.execute_query.call_args.args[0]
    assert "HAS_TABLE|CONTAINS" in query and "HAS_COLUMN|CONTAINS" in query
    assert "BELONGS_TO" in query and "coalesce(d.database_id, d.id)" in query
    assert "collect(DISTINCT d)" in query and "WITH DISTINCT t, owners, c" in query
    graph.get_relationships.assert_called_once_with()
    assert [t["database_id"] for t in data["tables"]] == ["kb:hive", 0, "a"]
    assert data["table_columns"] == {"facts": ["amount"], "users": ["id"], "empty": []}
    assert data["table_column_details"]["users"][0]["type"] == "INT"
    assert data["columns"][0] == {"name": "amount", "database_id": "kb:hive", "table_name": "facts"}


def test_typed_owners_isolate_same_name_tables_in_metadata_and_search():
    graph = _graph(
        {"name": "orders", "owner_ids": [0], "description": "retail", "columns": [{"name": "sku"}]},
        {"name": "orders", "owner_ids": ["0"], "description": "travel", "columns": [{"name": "flight"}]},
    )
    data = graph.get_schema_metadata()
    assert not data["table_columns"] and not data["table_column_details"]
    assert [(t["database_id"], t["columns"][0]["name"]) for t in data["tables"]] == [
        (0, "sku"), ("0", "flight"),
    ]
    ctx = _context(graph)
    ctx.refresh_knowledge_index()
    for target, expected in ((0, "retail"), ("0", "travel")):
        results = ctx.knowledge_retriever.retrieve_all("orders", database_id=target)
        assert [(node["database_id"], node["description"]) for node, _ in results] == [
            (target, expected)
        ]


def test_ambiguous_and_conflicting_owners_are_excluded():
    graph = _graph(
        {"name": "shared", "owner_ids": [1, 2], "database_id": 1},
        {"name": "conflict", "owner_ids": ["1"], "database_id": 1},
        {"name": "invalid", "owner_ids": [False]},
        {"name": "unowned", "owner_ids": []},
        {"name": "reserved", "owner_ids": ["live:mysql:foreign"]},
        {"name": "items", "owner_ids": [0], "columns": [
            {"name": "wrong_table", "table_name": "products"},
            {"name": "wrong_database", "database_id": "0"},
            {"name": "shared_column", "shared": True},
            {"name": "bad_id", "database_id": False},
            {"name": "id", "database_id": 0},
        ]},
    )
    data = graph.get_schema_metadata()
    assert [t["name"] for t in data["tables"]] == ["items"]
    assert data["table_columns"] == {"items": ["id"]}
    assert {row["table"] for row in data["ownership_issues"]} == {
        "shared", "conflict", "invalid", "unowned", "reserved", "items",
    }
    assert {row["column"] for row in data["ownership_issues"] if row["table"] == "items"} == {
        "wrong_table", "wrong_database", "shared_column", "bad_id",
    }


def test_refresh_retains_last_good_index_on_error_and_accepts_an_empty_graph():
    graph = _graph({"name": "orders", "owner_ids": ["kb:hive"], "description": None})
    ctx = _context(graph)
    ctx._db_client = Mock()
    retriever = ctx.knowledge_retriever
    ctx.refresh_knowledge_index()
    graph.get_relationships.assert_not_called()
    assert retriever.retriever.documents == ["orders"]

    def fail_read(query, parameters=None, *, raise_on_error=False):
        if raise_on_error:
            raise ConnectionError("read failed")
        return []

    graph.execute_query.side_effect = fail_read
    with pytest.raises(ConnectionError, match="read failed"):
        ctx.refresh_knowledge_index()
    assert retriever.retrieve_all("orders", database_id="kb:hive")
    graph.driver = None
    with pytest.raises(ConnectionError):
        ctx.refresh_knowledge_index()
    ctx._db_client.get_table_schema.assert_not_called()
    assert retriever.retriever.documents == ["orders"]

    graph.driver = Mock()
    graph.execute_query.side_effect = None
    graph.execute_query.return_value = [{"name": "sales", "owner_ids": ["kb:hive"]}]
    ctx.refresh_knowledge_index()
    assert retriever.retriever.documents == ["sales"]
    graph.execute_query.return_value = []
    ctx.refresh_knowledge_index()
    assert ctx.knowledge_retriever is retriever
    assert not retriever.retriever.documents


def test_column_only_refresh_keeps_the_current_table_index():
    graph = _graph({"name": "orders", "owner_ids": [0], "columns": [{"name": "sku"}]})
    ctx = _context(graph)
    ctx.refresh_knowledge_index()
    index = ctx.knowledge_retriever.retriever
    index.index_documents = Mock(wraps=index.index_documents)
    graph.execute_query.return_value[0]["columns"] = [{"name": "price"}]
    ctx.refresh_knowledge_index()
    index.index_documents.assert_not_called()
    graph.execute_query.return_value[0]["owner_ids"] = ["0"]
    ctx.refresh_knowledge_index()
    index.index_documents.assert_called_once()
    assert index.doc_metadata[0]["database_id"] == "0"


def test_catalog_refresh_handles_longer_copy_names_and_keeps_previous_catalog_on_failure():
    from core.sql.dialect_detector import SQLDialectDetector

    original = dict(name="sales", database_id=0, db_type="mysql")
    clone = dict(original, name="sales · v1", database_id="copy:1")
    graph = _graph(original)
    ctx = _context(graph)
    detector = SQLDialectDetector(graph)
    ctx._sql_generator = Mock(dialect_detector=detector)
    graph.execute_query.side_effect = [
        [original, clone], [{"name": "orders", "owner_ids": [0]}],
        [original], ConnectionError("read failed"),
        [original], [{"name": "orders", "owner_ids": [0]}],
    ]
    ctx.refresh_knowledge_index()
    assert detector.detect_from_query("查询 sales · v1 的订单") == ("mysql", "copy:1")
    assert detector.detect_from_query("查询 sales 的订单") == ("mysql", 0)
    with pytest.raises(ConnectionError):
        ctx.refresh_knowledge_index()
    assert detector.get_database_info("copy:1")["name"] == clone["name"]
    ctx.refresh_knowledge_index()
    assert detector.get_database_info("copy:1") is None
