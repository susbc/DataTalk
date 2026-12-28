"""纯本地的中英文词法检索。只用自建结构，词典命中不能扩大所属库或进入向量文档。"""

from unittest.mock import Mock

import pytest

from core.embedding_factory import EmbeddingFactory
from core.retrieval.bm25_tfidf import KnowledgeRetriever
from core.retrieval.schema_search import SchemaIndex, SchemaTable, active_tables


def _table(name, *columns, db=0, description=""):
    return SchemaTable(db, name, description, tuple(columns))


def test_concepts_are_bounded_by_identifier_tokens_and_do_not_change_english_search():
    index = SchemaIndex((
        _table("dept", ("SupportTickets", ""), ("lastLogin", ""), ("merchant_ref", "")),
        _table("StoreInventory", ("sku_key", "")),
        _table("inventoryarchive", ("preordered", ""), ("blogins", "")),
        _table("stockpile", ("code", "外部编号")),
    ))
    field, = index.search("今年工单统计", 0, 5)
    assert (field["matched_alias"], field["matched_text"], field["column_name"]) == (
        "工单", "SupportTickets", "SupportTickets",
    )
    assert index.search("登录", 0, 5)[0]["matched_text"] == "lastLogin"
    store, = index.search("门店库存", 0, 5)
    assert store["table_name"] == "StoreInventory" and store["matched_alias"] in {"门店", "库存"}
    for query in ("查询工", "宇宙飞船", "merch", "key", "id", "login",
                  "store", "order", "sku", "工单表.不存在", "外地编号", "spare_components", "   "):
        assert index.search(query, 0, 5) == []
    for query in ("SHOW MERCHANT_REF", "merchant_ref", "select Merchant_Ref from"):
        hit, = index.search(query, 0, 5)
        assert hit["score"] == 0.95 and hit["column_name"] == "merchant_ref" and "matched_alias" not in hit


def test_buyer_fallback_is_local_to_databases_without_an_explicit_role():
    index = SchemaIndex((
        _table("Customers"), _table("BuyerProfile"), _table("UserPayment"),
        _table("UserProfile", db="0"), _table("customer_orders", db="0"), _table("sellers", db="0"),
        _table("analytics", ("buyer_count", ""), db="0"),
    ))
    assert [hit["table_name"] for hit in index.search("买家", 0, 5)] == ["BuyerProfile"]
    fallback = index.search("买家", "0", 5)
    assert {hit["table_name"] for hit in fallback[:2]} == {"UserProfile", "customer_orders"}
    assert fallback[2]["table_name"] == "analytics"
    assert all(hit["matched_alias"] == "买家" for hit in fallback)
    assert index.search("卖家", "0", 5) == []


def test_unambiguous_table_and_qualified_names_take_priority_over_aliases():
    index = SchemaIndex((
        _table("product", ("sale_price", "")),
        _table("sale_price", ("c", "")),
        _table("catalog", ("Sale_Price", "")),
        _table("catalog", ("other_price", ""), db="0"),
    ))
    direct, *others = index.search("商品 SALE_PRICE 统计", 0, 5)
    assert direct["table_name"] == "sale_price" and direct["score"] == 1
    assert [x["score"] for x in others] == [0.95, 0.95]
    match, = index.search("CATALOG.sale_price", 0, 5)
    assert match["column_name"] == "Sale_Price" and match["score"] == 1
    assert "matched_alias" not in match
    for query in ("catalog.other_price", "product.unknown", "products.sale_price", "商品.c"):
        assert not index.search(query, 0, 5)


def test_shared_short_key_and_repeated_wide_table_comments_cannot_hide_distinct_entities():
    requested = {"Stores", "Inventory", "Payments"}
    tables = tuple(_table(n, ("id", ""), ("dt", "")) for n in sorted(requested))
    wide = tuple(
        _table(f"a_report_{i}", ("id", ""), ("dt", ""), ("value", "支付金额"),
               ("qty", "库存"), ("name", "门店名称"), ("code", "门店ID"))
        for i in range(10)
    )
    index = SchemaIndex((*wide, *tables))
    result = index.search("按 dt 和门店 ID 统计各门店的库存与支付金额", 0, 3)
    assert {r["table_name"] for r in result} == requested
    assert all(0 < r["score"] <= 1 and r["matched_alias"] in {"门店", "库存", "支付"} for r in result)
    for key in ("ID", "dt"):
        fields = index.search(key, 0, 30)
        assert len(fields) == 13 and all(r["score"] == 0.95 for r in fields)


def test_distinct_description_evidence_counts_but_duplicate_descriptions_do_not():
    repeated = tuple((f"copy_{i}", "借阅编号") for i in range(25))
    tables = (
        _table("a_repeat", *repeated),
        _table("b_code", ("code", "借阅编号")),
        _table("c_return", ("back_at", "归还时间")),
        _table("d_return", ("back_at", "归还时间")),
        _table("z_both", ("code", "借阅编号"), ("back_at", "归还时间")),
    )
    index = SchemaIndex(tables)
    result = index.search("按借阅编号查看归还时间", 0, 5)
    assert result[0]["table_name"] == "z_both"
    scores = {r["table_name"]: r["score"] for r in result}
    assert scores["z_both"] > scores["a_repeat"] == scores["b_code"]
    assert index.search("归还时间", 0, 1)[0]["score"] == 0.89


def test_alias_frequency_and_ownership_are_isolated_by_database_and_visibility():
    primary = _table("ledger", ("entry", ""))
    rows = [
        {"name": "cash_flow", "database_id": 0, "is_current": False},
        {"name": "flow", "database_id": 0, "schema_owner": "0"},
        {"name": "journal", "database_id": 0, "schema_retired": True},
        {"name": "reports", "database_id": 0, "columns": [
            {"name": "journal", "is_current": False},
            {"name": "flow", "schema_owner": "0"},
            {"name": "ledger", "shared": True},
        ]},
    ]
    clean, = tuple(map(SchemaTable.from_graph, active_tables(rows)))
    assert clean.name == "reports" and not clean.columns
    others = tuple(_table(f"flows_{i}", db="0") for i in range(100))
    local = SchemaIndex((primary, clean)).search("流水", 0, 10)
    index = SchemaIndex((primary, clean, *others))
    assert index.search("流水", 0, 10) == local and len(local) == 1
    assert index.search("流水", "0", 1)[0]["table_name"].startswith("flows_")
    for db in (None, False, [], 0.0, "missing"):
        assert not index.search("流水", db, 5)


@pytest.mark.parametrize("question", ["工单", "工单工单工单", "请问哪些工单"])
def test_alias_hint_stays_in_the_local_trial_and_never_becomes_a_document(question):
    factory = EmbeddingFactory(provider="offline", dimensions=2)
    factory.get_embedding = Mock(side_effect=AssertionError("不应调用模型"))
    factory.get_embeddings_batch = Mock(side_effect=AssertionError("不应调用模型"))
    owner = KnowledgeRetriever(config={"index_type": None}, embedding_factory=factory)
    table = _table("cases", ("support_tickets", "internal metadata"))
    owner.retriever.index_documents(
        ["cases"], [{"name": "cases", "database_id": 0, "node_type": "table"}],
        schema_tables=(table,),
    )
    trial, = owner.search_local_schema(question, database_id=0)
    assert trial["matched_alias"] == "工单" and trial["column_name"] == "support_tickets"
    node, = owner.retrieve_all(question, database_id=0)
    assert node[0]["name"] == "cases" and node[0]["content"] == "cases"
    assert not any(text in str(node) for text in ("工单", "matched_alias", "support_tickets", "internal metadata"))
    factory.get_embedding.assert_not_called()
    factory.get_embeddings_batch.assert_not_called()
