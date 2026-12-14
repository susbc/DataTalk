"""生成 SQL 时，候选知识和图谱关系都必须属于选中的知识库。"""

from html import unescape
from unittest.mock import Mock

import numpy as np
import pytest

from core.chain.sql_chain import SQLGenerationChain
from core.embedding_factory import EmbeddingFactory
from core.retrieval.bm25_tfidf import KnowledgeRetriever
from core.sql.generator import SQLGenerator


@pytest.mark.parametrize("failure", ["offline", "exception", "empty"])
def test_unavailable_graph_does_not_supply_local_columns_or_issue_generation(failure):
    graph = Mock()
    local = Mock()
    local.get_table_schema.return_value = [{"table_name": "orders"}]
    local.get_column_schema.return_value = [{"column_name": "local_only"}]
    graph.execute_query.side_effect = [
        [],
        RuntimeError("unavailable") if failure == "exception" else [],
        [{"table_name": "orders"}],
    ]
    if failure == "offline":
        graph.driver = None
    model = Mock()
    model.invoke.return_value.content = "SELECT 1"
    retriever = Mock(history_index=None)
    retriever.retrieve_all.return_value = []
    generator = SQLGenerator(model, retriever, SQLGenerationChain(model), db_client=local, neo4j_client=graph)
    generator._attach_lineage_notes = Mock()
    result = generator.generate_sql("查询订单", target_database_id="sales", auto_save_history=False)
    assert result["status"] == "error" and not result["sql"]
    model.invoke.assert_not_called()
    local.get_table_schema.assert_not_called()
    local.get_column_schema.assert_not_called()


def test_database_and_type_are_filtered_before_bm25_cutoff():
    retriever = KnowledgeRetriever(
        config={"index_type": None}, embedding_factory=EmbeddingFactory(provider="offline"),
    )
    docs = ["orders orders orders"] * 4 + ["orders status catalog owner"] + ["unrelated"] * 9
    metadata = [
        {"database_id": "other", "name": "foreign", "node_type": "table"},
        {"database_id": "other", "db_id": "target", "name": "conflicting", "node_type": "table"},
        {"database_id": "target", "name": "column1", "node_type": "column"},
        {"database_id": "target", "name": "column2", "node_type": "column"},
        {"db_id": "target", "name": "wanted", "node_type": "table"},
    ] + [{}] * 9
    retriever.retriever.index_documents(docs, metadata)
    rows = retriever.retrieve("orders", top_k=1, node_type_filter="table", database_id_filter="target")
    assert [item["name"] for item, _ in rows] == ["wanted"]
    assert rows[0][0]["index"] == 4 and rows[0][0]["content"] == docs[4]
    rows = retriever.retrieve_all("orders", top_k=20, database_id="target")
    assert {item["name"] for item, _ in rows} == {"wanted", "column1", "column2"}


def test_common_term_in_other_databases_does_not_suppress_the_only_local_match():
    retriever = KnowledgeRetriever(
        config={"index_type": None}, embedding_factory=EmbeddingFactory(provider="offline"),
    )
    retriever.retriever.index_documents(
        ["orders"] * 7 + ["products"],
        [{"database_id": "other"}] * 6 + [{"database_id": "local"}] * 2,
    )
    rows = retriever.retrieve_all("orders", top_k=2, database_id="local")
    assert [item["content"] for item, _ in rows] == ["orders"]


@pytest.mark.parametrize("legacy_index_only", [False, True])
def test_dense_candidates_outside_global_top_100_still_rank_in_their_own_database(legacy_index_only):
    pytest.importorskip("faiss")
    factory = EmbeddingFactory(provider="offline", dimensions=2)
    factory.get_embeddings_batch = Mock(return_value=np.array(
        [[1, 0]] * 105 + [[0.6, 0.8], [0.8, 0.6]], dtype=np.float32,
    ))
    factory.get_embedding = Mock(return_value=np.array([1, 0], dtype=np.float32))
    retriever = KnowledgeRetriever(
        config={"bm25_weight": 0, "dense_weight": 1}, embedding_factory=factory,
    )
    retriever.retriever.index_documents(
        ["foreign"] * 105 + ["secondary", "primary"],
        [{"database_id": 1}] * 105 + [{"database_id": 2}] * 2,
    )
    if legacy_index_only:
        retriever.retriever.dense_embedder.embedding_matrix = None
    rows = retriever.retrieve_all("query", top_k=1, database_id=2)
    assert [item["content"] for item, _ in rows] == ["primary"]
    assert rows[0][0]["index"] == 106
    assert retriever.retrieve_all("query", database_id=3) == []
    factory.get_embedding.assert_called_once_with("query")


def test_graph_prompt_excludes_relationships_with_an_out_of_scope_endpoint():
    graph = Mock()
    graph.execute_query.side_effect = [
        [],  # 方言探测器构造时预读数据库列表。
        [{"table_name": "orders"}, {"table_name": "customers"}],
        [
            {"from_table": "orders", "to_table": "customers", "join_type": "INNER"},
            {"from_table": "orders", "to_table": "other_payroll", "extra_condition": "secret_code"},
            {"from_table": "other_audit", "to_table": "customers", "extra_condition": "secret_code"},
        ],
    ]
    model = Mock()
    model.invoke.return_value.content = "SELECT * FROM orders"
    retriever = Mock(history_index=None)
    retriever.retrieve_all.return_value = []
    generator = SQLGenerator(model, retriever, SQLGenerationChain(model), neo4j_client=graph)
    generator._attach_lineage_notes = Mock()
    result = generator.generate_sql("查询订单", target_database_id="sales", auto_save_history=False)
    assert result["status"] == "success"
    prompt = unescape(model.invoke.call_args.args[0][0].content)
    assert "orders -> customers" in prompt
    assert "other_payroll" not in prompt and "other_audit" not in prompt and "secret_code" not in prompt
    query, params = graph.execute_query.call_args.args
    assert "t1 IN scope_tables AND t2 IN scope_tables" in query
    assert params == {"database_id": "sales"}
    for call in graph.execute_query.call_args_list[-2:]:
        assert "d.database_id IS NULL AND d.id = $database_id" in call.args[0]
