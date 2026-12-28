"""图谱字段仅供本地检索。全部数据和向量均来自离线测试替身。"""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from core.app_context import ApplicationContext
from core.chain.sql_chain import SQLGenerationChain
from core.embedding_factory import EmbeddingFactory
from core.retrieval import bm25_tfidf
from core.retrieval.bm25_tfidf import KnowledgeRetriever
from core.sql.generator import SQLGenerator, create_sql_generator


def _context(tmp_path, tables, *, dense=False, cache=False):
    cfg = dict(neo4j_enabled=True, data_dir=tmp_path, faiss_enabled=dense, faiss_embedding_dim=2,
               index_cache_enabled=cache, index_cache_dir=tmp_path / "vectors")
    ctx = ApplicationContext(cfg)
    ctx._neo4j_client = SimpleNamespace(
        driver=object(), get_schema_metadata=Mock(return_value={"tables": tables}),
    )
    factory = EmbeddingFactory(provider="offline", dimensions=2)
    factory.get_embedding = Mock(return_value=np.float32([1, 0]))
    factory.get_embeddings_batch = Mock(side_effect=lambda docs: np.array(
        [[1, 0] if text.startswith("related") else [0, 1] for text in docs], dtype=np.float32))
    ctx._knowledge_retriever = KnowledgeRetriever(
        config=ctx._retriever_config(cfg), embedding_factory=factory,
    )
    ctx.refresh_knowledge_index()
    return ctx


def _table(name, *fields, db=0, description=""):
    return dict(name=name, database_id=db, description=description, columns=[
        dict(name=field, description=text) for field, text in fields
    ])


def test_local_trial_exact_identifier_chinese_phrase_table_priority_and_database_types(tmp_path):
    ctx = _context(tmp_path, [
        _table("items", ("sku_code", "商品货号"), ("promo", "营销渠道"), ("bill", "发票编号")),
        _table("orders", ("sku_code", "订单商品编码"), ("paid_lcy", "实际支付金额（元）")),
        _table("sku_code", description="编码字典"),
        _table("stock", ("reserved_sku_code", "已入库货号")),
        _table("orders", ("flight_id", "航班编号"), db="0"),
    ])
    owner = ctx.knowledge_retriever
    search = owner.search_local_schema
    hits = search("按SKU_CODE统计", database_id=0)
    assert [(h["table_name"], h["column_name"], h["reason"]) for h in hits] == [
        ("sku_code", None, "table_name"), ("items", "sku_code", "column_name"),
        ("orders", "sku_code", "column_name"),
    ]
    assert hits[0]["score"] > hits[1]["score"] and all(0 < h["score"] <= 1 for h in hits)
    assert search("sku_code", database_id=0, top_k=1) == hits[:1]
    assert search("编码字典", database_id=0)[0]["reason"] == "table_description"
    amount, = search("查询实际支付金额", database_id=0)
    assert amount["table_name"] == "orders" and amount["column_name"] == "paid_lcy"
    assert amount["matched_text"] == "实际支付金额（元）"
    assert amount["reason"] == "column_description"
    assert search("航班编号", database_id="0")[0]["column_name"] == "flight_id"
    for term in ("航班编号", "完全无关", "", "金", "id", "sku", "price_code", "___", "   "):
        assert not search(term, database_id=0)
    for invalid in (None, "0", 0.0, False, [], 2):
        assert not search("sku_code", database_id=invalid)
    assert not search("sku_code", database_id=0, top_k=0)
    owner.embedding_factory.get_embedding.assert_not_called()
    owner.embedding_factory.get_embeddings_batch.assert_not_called()
    ctx.neo4j_client.get_schema_metadata.assert_called_once_with(include_relationships=False)


def test_malformed_inactive_and_foreign_columns_do_not_poison_graph_startup(tmp_path):
    active = _table("orders", ("sku", ["ignored"]), description={"nested": "private-value"})
    active["columns"].extend([
        dict(name="id", comment="本店编号"), dict(name="inactive_only", schema_retired=True),
        dict(name="old", inactive=True), dict(name="foreign", database_id="0"),
        dict(name="conflict", table_name="customers"), dict(name="ambiguous", shared=True),
        dict(name="bad", database_id=False), dict(name="bad_type", description=123),
        dict(name=1), None, "invalid", {},
    ])
    ctx = _context(tmp_path, [active, dict(_table("gone", ("removed", "")), schema_retired=True)])
    owner = ctx.knowledge_retriever
    assert owner.retriever.documents == ["orders"]
    assert owner.search_local_schema("sku", database_id=0)[0]["column_name"] == "sku"
    assert owner.search_local_schema("本店编号", database_id=0)[0]["column_name"] == "id"
    for term in ("inactive_only", "old", "foreign", "conflict", "ambiguous", "bad",
                 "123", "gone", "removed", "private-value"):
        assert owner.search_local_schema(term, database_id=0) == []


def test_exact_qualified_lookup_never_combines_tables_or_databases(tmp_path):
    items = _table("Items", ("SKU_Code", "private field"), ("price", "金额"))
    items["columns"][1]["schema_retired"] = True
    ctx = _context(tmp_path, [
        items, _table("orders", ("SKU_Code", "订单条码"), ("price", "单价")),
        _table("Items", ("price", "跨库"), db="0"),
        _table("account", ("id", ""), ("ID", "")),
    ])
    owner = ctx.knowledge_retriever
    hit, = owner.search_local_schema(" items.SKU_code ", database_id=0)
    assert hit == dict(database_id=0, table_name="Items", column_name="SKU_Code",
                       matched_text="SKU_Code", score=1.0, reason="column_name")
    (node, score), = owner.retrieve_all("ITEMS.sku_code", database_id=0)
    assert score == 1 and node["node_type"] == "column"
    assert node["table_name"] == "Items" and node["name"] == "SKU_Code"
    assert "private field" not in str(node)
    assert owner.retrieve("Items.SKU_Code", node_type_filter="table",
                          database_id_filter=0)[0][0]["name"] == "Items"
    assert owner.search_local_schema("items.price", database_id="0")[0]["column_name"] == "price"
    for query in ("items.price", "orders.missing", "other.sku_code", "account.id"):
        assert not owner.search_local_schema(query, database_id=0)
        assert not owner.retrieve_all(query, database_id=0)
    owner.embedding_factory.get_embedding.assert_not_called()


def test_generator_factory_checks_qualified_fields_against_current_prompt_scope():
    client = Mock()
    client.get_schema_metadata.return_value = {"tables": [
        _table("orders", ("invoice_id", "cached note")), _table("other", ("invoice_id", "")),
    ]}
    generator = create_sql_generator(
        Mock(), client, None, config={"index_type": None, "few_shot_enabled": False},
        embedding_factory=EmbeddingFactory(provider="offline", dimensions=2),
    )
    schema = {
        "tables": [{"table_name": "orders"}, {"table_name": "other"}],
        "columns": [{"table_name": name, "column_name": "invoice_id", "column_comment": "current"}
                    for name in ("other", "orders")],
    }
    (hit, _), = generator._retrieve_knowledge("Orders.Invoice_ID", 0, schema)
    assert hit["node_type"] == "column" and hit["table_name"] == "orders"
    assert hit["description"] == "current" and "cached note" not in str(hit)
    schema["columns"].pop()
    assert not generator._retrieve_knowledge("Orders.Invoice_ID", 0, schema)
    assert not generator._retrieve_knowledge("Orders.missing", 0, schema)
    client.execute_query.assert_not_called()


def test_sql_pipeline_ranks_owner_without_copying_cached_field_text_to_prompt(tmp_path):
    ctx = _context(tmp_path, [_table("orders", ("invoice_id", "发票编号 private-field")),
                              _table("other", ("external_id", "发票编号"), db="0")])
    owner = ctx.knowledge_retriever
    model = Mock()
    generator = SQLGenerator(model, owner, SQLGenerationChain(model, retrieval_top_k=1))
    generator._get_schema_info = Mock(return_value={
        "tables": [{"table_name": "other"}, {"table_name": "orders", "table_comment": "fresh"}],
        "columns": [{"table_name": "orders", "column_name": "invoice_id", "column_comment": "current"}],
        "relationships": [],
    })
    generator._attach_lineage_notes = Mock()
    for term in ("查询发票编号", "查找INVOICE_ID对应的订单"):
        pipeline = generator._build_pipeline_context(term, "mysql", 0, False)
        hit, = pipeline["knowledge_results"]
        assert hit[0]["node_type"] == "table" and hit[0]["name"] == "orders"
        assert hit[0]["description"] == "fresh" and hit[0]["database_id"] == 0
        assert "private-field" not in repr(pipeline)
    assert not generator._retrieve_knowledge("invoice_id", 0, {"tables": [{"table_name": "other"}]})
    model.invoke.assert_not_called()
    owner.embedding_factory.get_embedding.assert_not_called()


def test_field_refresh_replaces_only_local_postings_and_never_persists_fields(tmp_path):
    table = _table("orders", ("invoice_id", "开票编号"), ("cost", "含税金额"))
    ctx = _context(tmp_path, [table])
    owner, index = ctx.knowledge_retriever, ctx.knowledge_retriever.retriever
    original = index._snapshot
    index.index_documents = Mock(wraps=index.index_documents)
    table["columns"].reverse()
    ctx.refresh_knowledge_index()
    assert index._snapshot is original
    table["columns"][0]["description"] = "折后价格"
    ctx.refresh_knowledge_index()
    updated = index._snapshot
    assert updated is not original and updated.dense is original.dense and updated.bm25 is original.bm25
    assert owner.search_local_schema("折后价格", database_id=0)
    assert owner.retrieve_all("折后价格", database_id=0)[0][0]["name"] == "orders"
    assert not owner.search_local_schema("含税金额", database_id=0)
    assert not owner.retrieve_all("含税金额", database_id=0)
    assert owner.save_index(str(tmp_path / "export"))
    with np.load(tmp_path / "export" / "hybrid-v1.npz", allow_pickle=False) as archive:
        assert "invoice_id" not in str(archive["manifest"])
    table["columns"][0]["schema_retired"] = True
    ctx.refresh_knowledge_index()
    assert not owner.search_local_schema("折后价格", database_id=0)
    index.index_documents.assert_not_called()


def test_failing_or_paused_field_rebuild_cannot_publish_half_a_snapshot(tmp_path, monkeypatch):
    table = _table("orders", ("one", "旧字段"))
    ctx = _context(tmp_path, [table])
    owner = ctx.knowledge_retriever
    original = owner.retriever._snapshot
    table["columns"][0]["name"] = "two"
    factory = bm25_tfidf.SchemaIndex
    monkeypatch.setattr(bm25_tfidf, "SchemaIndex", Mock(side_effect=RuntimeError("interrupted")))
    with pytest.raises(RuntimeError):
        ctx.refresh_knowledge_index()
    assert owner.retriever._snapshot is original
    started, resume = Event(), Event()

    def pause(tables):
        started.set()
        assert resume.wait(5)
        return factory(tables)

    monkeypatch.setattr(bm25_tfidf, "SchemaIndex", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        update = pool.submit(ctx.refresh_knowledge_index)
        try:
            assert started.wait(5)
            assert pool.submit(owner.search_local_schema, "one", database_id=0).result(timeout=2)
            assert not owner.search_local_schema("two", database_id=0)
        finally:
            resume.set()
        update.result(timeout=5)
    assert not owner.search_local_schema("one", database_id=0)
    assert owner.search_local_schema("two", database_id=0)


def test_misaligned_schema_is_not_published_or_used_for_scored_hits(tmp_path):
    from core.retrieval.schema_search import SchemaTable

    table = _table("orders", ("invoice_id", "开票编号"))
    owner = _context(tmp_path, [table]).knowledge_retriever
    index = owner.retriever
    fields = (SchemaTable.from_graph(dict(table, database_id="0")),)
    with pytest.raises(ValueError, match="归属"):
        index.refresh_schema_fields(index.documents, index.doc_metadata, fields)
    with pytest.raises(ValueError, match="归属"):
        index.index_documents(index.documents, index.doc_metadata, schema_tables=fields)
    assert owner.search_local_schema("invoice_id", database_id=0)
    assert not owner.search_local_schema("invoice_id", database_id="0")


def test_legacy_table_cache_keys_migrate_without_embedding_columns(tmp_path):
    from core.retrieval.vector_cache import VectorCache, _digest, save_arrays

    factory = EmbeddingFactory(provider="offline", dimensions=2)
    table = _table("orders", ("private_code", "备注"))
    cache = VectorCache(tmp_path, ("neo4j", "offline"), [table], factory, index_type="flat", configured_dim=2)
    # 上一版本对完整表字典计算指纹，包括字段列表。
    old_key = _digest((cache.namespace, table, "orders"))
    matrix = np.float32([[0, 1]])
    save_arrays(cache.path, keys=[old_key], vectors=matrix)
    compute = Mock(side_effect=AssertionError("缓存迁移不得调用模型"))
    np.testing.assert_array_equal(cache.resolve(["orders"], compute), matrix)
    with np.load(cache.path, allow_pickle=False) as saved:
        assert saved["keys"][0] != old_key
    table["columns"].clear()
    np.testing.assert_array_equal(cache.resolve(["orders"], compute), matrix)
    compute.assert_not_called()


@pytest.mark.skipif(not bm25_tfidf.FAISS_AVAILABLE, reason="requires FAISS")
def test_field_change_during_embedding_discards_stale_result(tmp_path):
    table = _table("orders", ("customer_id", "客户编号"))
    ctx = _context(tmp_path, [table], dense=True)
    owner = ctx.knowledge_retriever

    def change(_query):
        table["columns"].clear()
        ctx.refresh_knowledge_index()
        return np.float32([0, 1])

    owner.embedding_factory.get_embedding.side_effect = change
    assert owner.retrieve_all("customer_id", database_id=0) == []
    assert owner.search_local_schema("customer_id", database_id=0) == []
    owner.embedding_factory.get_embeddings_batch.assert_called_once_with(["orders"])


@pytest.mark.skipif(not bm25_tfidf.FAISS_AVAILABLE, reason="requires FAISS")
def test_dense_semantic_fallback_and_restart_reuse_table_only_vectors(tmp_path):
    tables = [_table("orders", ("private_code", "原始编码")), _table("related")]
    ctx = _context(tmp_path, tables, dense=True, cache=True)
    owner = ctx.knowledge_retriever
    factory = owner.embedding_factory
    factory.get_embeddings_batch.assert_called_once_with(["orders", "related"])
    assert owner.search_local_schema("原始编码", database_id=0)[0]["table_name"] == "orders"
    factory.get_embedding.assert_not_called()
    hits = owner.retrieve_all("原始编码", database_id=0)
    assert [row["name"] for row, score in hits] == ["orders", "related"]
    assert hits[0][1] > hits[1][1] > 0
    assert "private_code" not in json.dumps(hits) and "原始编码" not in repr(hits)
    factory.get_embedding.assert_called_once_with("原始编码")
    file = tmp_path / "vectors" / "knowledge-v2.npz"
    original = file.read_bytes()
    tables[0]["columns"][0]["description"] = "更新备注"
    ctx.refresh_knowledge_index()
    assert owner.search_local_schema("更新备注", database_id=0)[0]["column_name"] == "private_code"
    factory.get_embeddings_batch.assert_called_once()
    assert factory.get_embedding.call_count == 1
    tables[0]["columns"][0]["description"] = "启动后更新"
    after = _context(tmp_path, tables, dense=True, cache=True).knowledge_retriever
    after.embedding_factory.get_embeddings_batch.assert_not_called()
    after.embedding_factory.get_embedding.assert_not_called()
    assert file.read_bytes() == original
    assert after.search_local_schema("启动后更新", database_id=0)
