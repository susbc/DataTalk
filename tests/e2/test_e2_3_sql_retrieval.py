"""E2.3 SQL 安全、语义签名及现有 RAG／术语能力复用测试。"""
from __future__ import annotations

from unittest.mock import Mock

import numpy as np
import pytest

from core.mcp_tools.registry import TOOL_NAMES, build_tool_registry
from core.mcp_tools.services import DomainServices
from core.retrieval.bm25_tfidf import KnowledgeRetriever
from core.semantic.models import SemanticMetric, SemanticSnapshot, SemanticTerm
from tests.e2.helpers import make_gateway, make_identity


def sql_gateway():
    return make_gateway(build_tool_registry(DomainServices()).all_enabled())


def test_registry_contains_exactly_14_read_only_tools():
    registry = build_tool_registry(DomainServices())
    assert {spec.name for spec in registry.all_enabled()} == TOOL_NAMES
    assert len(registry.all_enabled()) == 14
    for descriptor in registry.descriptors():
        assert descriptor["annotations"]["readOnlyHint"] is True
        assert descriptor["annotations"]["destructiveHint"] is False
        assert descriptor["scope"]
        assert descriptor["limits"]["max_result_bytes"] > 0
        assert descriptor["input_schema"]["additionalProperties"] is False


def test_parse_validate_and_query_scope_use_existing_engines():
    gw = sql_gateway()
    identity = make_identity()
    parsed = gw.invoke("parse_sql", {"sql": "SELECT id FROM orders"}, identity)
    assert parsed["ok"] is True and parsed["data"]["success"] is True
    assert "raw_tree" not in parsed["data"]
    valid = gw.invoke("validate_sql", {
        "sql": "SELECT id FROM orders LIMIT 10", "allowed_tables": ["orders"],
    }, identity)
    assert valid["ok"] is True and valid["data"]["valid"] is True
    scoped = gw.invoke("check_query_scope", {
        "sql": "WITH x AS (SELECT id FROM orders) SELECT id FROM x",
        "allowed_tables": ["orders"],
    }, identity)
    assert scoped["data"]["tables"] == ["orders"]
    assert scoped["data"]["valid"] is True


@pytest.mark.parametrize("sql", [
    "SELECT id FROM orders; DROP TABLE orders",
    "SELECT PG_SLEEP(10)",
    "SELECT * FROM information_schema.tables",
    "SELECT * FROM sql_generation_history",
    "UPDATE orders SET amount = 0",
])
def test_sql_bypass_and_dangerous_inputs_fail_closed(sql):
    gw = sql_gateway()
    response = gw.invoke("check_query_scope", {"sql": sql}, make_identity())
    assert response["ok"] is True
    assert response["data"]["valid"] is False
    validated = gw.invoke("validate_sql", {"sql": sql}, make_identity())
    assert validated["data"]["valid"] is False


def test_semantic_signature_difference_is_not_result_equivalence_proof():
    gw = sql_gateway()
    same = gw.invoke("compare_semantic_signature", {
        "original_sql": "SELECT user_id, SUM(amount) FROM orders WHERE status = 'paid' GROUP BY user_id",
        "candidate_sql": "SELECT user_id, SUM(amount) FROM orders WHERE status = 'paid' GROUP BY user_id",
    }, make_identity())
    assert same["data"]["signature_consistent"] is True
    assert same["data"]["equivalence_proven"] is False
    assert "不证明查询结果等价" in same["data"]["note"]
    changed = gw.invoke("compare_semantic_signature", {
        "original_sql": "SELECT user_id FROM orders WHERE status = 'paid'",
        "candidate_sql": "SELECT user_id FROM orders WHERE status = 'refunded'",
    }, make_identity())
    assert changed["data"]["signature_consistent"] is False
    assert "filters" in changed["data"]["differences"]


def semantic_snapshot():
    return SemanticSnapshot(
        schema_version=1, model_version="2.0.0", datasource="sales", dialect="mysql",
        entities=(), relationships=(),
        metrics=(SemanticMetric(name="revenue", name_cn="收入", expression="SUM(amount)"),),
        terms=(SemanticTerm(term="总收入", target="metric:revenue"),), policies={},
        source_sha256="a" * 64, content_sha256="c" * 64,
        compiler_version="1.0.0", compiled_at="2026-12-01T00:00:00Z",
    )


def governed_record(record_id, tenant="tenant-e2", datasource="sales", dialect="mysql", query="查询收入"):
    return {
        "id": record_id, "tenant_id": tenant, "user_query": query,
        "generated_sql": "SELECT SUM(amount) FROM orders", "validation_status": "success",
        "execution_status": "success", "semantic_datasource": datasource,
        "semantic_dialect": dialect, "semantic_version": "2.0.0",
        "semantic_content_sha256": "c" * 64, "governance_validated": True,
    }


def few_shot_retriever():
    faiss = pytest.importorskip("faiss")
    retriever = object.__new__(KnowledgeRetriever)
    retriever.history_records = [
        governed_record(1), governed_record(2, tenant="other-tenant", query="其他租户收入"),
    ]
    retriever.history_embeddings = [np.array([1.0, 0.0]), np.array([0.0, 1.0])]
    retriever.history_index = faiss.IndexFlatIP(2)
    retriever.history_index.add(np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32))
    retriever.few_shot_top_k = 3
    retriever.few_shot_min_similarity = 0.0
    factory = Mock()
    factory.get_embedding.return_value = np.array([1.0, 0.0])
    factory._coerce_embedding_dim.side_effect = lambda value, dim: value[:dim]
    retriever.embedding_factory = factory
    return retriever


def test_real_faiss_few_shot_is_filtered_by_tenant_and_governance_identity():
    retriever = few_shot_retriever()
    gw = make_gateway(build_tool_registry(DomainServices(knowledge_retriever=retriever)).all_enabled())
    response = gw.invoke("search_few_shot", {
        "query": "查询收入", "datasource": "sales", "dialect": "mysql", "top_k": 2,
    }, make_identity())
    assert response["ok"] is True, response
    assert len(response["data"]["examples"]) == 1
    assert response["data"]["examples"][0]["id"] == 1
    assert len(response["source_info"]["snapshot_id"]) == 64


def test_business_terms_reuse_semantic_resolver_and_bm25():
    retriever = few_shot_retriever()
    from core.retrieval.bm25_tfidf import HybridRetriever
    retriever.retriever = HybridRetriever(index_type=None, embedding_factory=Mock())
    retriever.retriever.index_documents(
        ["总收入 营业收入 订单金额", "无关文档", "客户 地区 维度"],
        [{"node_id": "term-1", "node_type": "business_term", "name": "总收入", "description": "已支付订单金额"},
         {"node_id": "other", "node_type": "table", "name": "无关", "description": ""},
         {"node_id": "dimension", "node_type": "concept", "name": "地区", "description": "客户地区"}],
    )
    registry = Mock(get_snapshot=Mock(return_value=semantic_snapshot()))
    gw = make_gateway(build_tool_registry(DomainServices(
        knowledge_retriever=retriever, semantic_registry=registry,
    )).all_enabled())
    response = gw.invoke("search_business_terms", {
        "query": "总收入如何计算", "datasource": "sales", "top_k": 3,
    }, make_identity())
    assert response["ok"] is True, response
    assert response["data"]["semantic_matches"][0]["target"] == "metric:revenue"
    assert response["data"]["rag_matches"][0]["node_id"] == "term-1"
    assert response["semantic_version"] == "2.0.0"
