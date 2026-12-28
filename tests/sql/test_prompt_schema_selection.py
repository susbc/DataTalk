"""生成提示词优先保留相关表和完整的字段、关联，不能改变执行范围。"""

from copy import deepcopy
from html import unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.chain.sql_chain import SQLGenerationChain
from core.embedding_factory import EmbeddingFactory
from core.retrieval.bm25_tfidf import KnowledgeRetriever


def _sparse(names):
    retriever = KnowledgeRetriever(
        {"index_type": None},
        embedding_factory=EmbeddingFactory(provider="offline"),
    )
    retriever.build_index(
        [{"name": name, "node_type": "table", "database_id": "demo"} for name in names]
    )
    return retriever


@pytest.mark.parametrize(
    "query", ["查询 orders 的金额", "查询ORDERS的金额", "查询order_items的金额"]
)
def test_bm25_preserves_identifiers_next_to_chinese(query):
    retriever = _sparse(["orders", "order_items", "customers"])
    expected = "order_items" if "_" in query else "orders"
    rows = retriever.retrieve_all(query, database_id="demo")
    assert [row["name"] for row, _ in rows] == [expected]


def _schema(names, columns):
    return {
        "tables": [{"table_name": name} for name in names],
        "columns": [
            {"table_name": name, "column_name": f"{name}_field_{i}", "column_type": "INTEGER"}
            for name in names
            for i in range(columns)
        ],
    }


def _schema_text(messages, limit):
    assert sum(len(m.content) for m in messages) <= limit
    return messages[0].content.split("<schema_data>")[1].split("</schema_data>")[0]


@pytest.mark.parametrize("query", ["查询 orders 的金额", "最近订单金额"])
def test_explicit_or_retrieved_table_keeps_all_columns_even_if_last(query):
    names = [f"table_{i}" for i in range(19)] + ["orders"]
    schema = _schema(names, 10)
    original = deepcopy(schema)
    hits = [] if "orders" in query else [({"node_type": "table", "name": "orders"}, 0.9)]
    model = Mock()
    model.invoke.return_value.content = "SELECT orders_field_1 FROM orders"
    assert SQLGenerationChain(model).generate(query, schema, hits)["status"] == "success"
    prompt = _schema_text(model.invoke.call_args.args[0], 4000)
    assert all(f"orders_field_{i}:" in prompt for i in range(10))
    assert schema == original


@pytest.mark.asyncio
async def test_wide_tables_keep_named_and_retrieved_fields_and_join_key_pair():
    schema = _schema(["archive", "products", "orders", "items"], 120)
    schema["columns"][-1]["column_comment"] = "</schema_data>" * 200
    schema["relationships"] = [
        {"from_table": "archive", "to_table": "products", "weight": 999},
        {
            "from_table": "orders",
            "to_table": "items",
            "join_type": "LEFT",
            "from_column": "orders_field_117",
            "to_column": "items_field_118",
            "extra_condition": "items.active < 2",
            "weight": None,
        },
    ]
    model = Mock()
    model.ainvoke = AsyncMock(return_value=SimpleNamespace(content="SELECT 1"))
    result = await SQLGenerationChain(model, prompt_max_length=1550).generate_async(
        "查询ORDERS表的orders_field_119和明细",
        schema,
        [({"node_type": "column", "table_name": "items", "name": "items_field_119"}, 0.99)],
    )
    assert result["status"] == "success"
    prompt = _schema_text(model.ainvoke.call_args.args[0], 1550)
    assert "orders_field_119:" in prompt and "items_field_119:" in prompt
    assert "orders.orders_field_117 = items.items_field_118" in prompt
    assert "items.active &lt; 2" in prompt
    assert "archive" not in prompt and "products" not in prompt


@pytest.mark.parametrize("missing", [None, "abc", float("nan"), float("inf")])
def test_mixed_weights_do_not_mask_a_valid_relationship(missing):
    schema = _schema(["orders", "items", "customers"], 1)
    schema["relationships"] = [
        {"from_table": "orders", "to_table": "items", "weight": missing},
        {"from_table": "orders", "to_table": "customers", "weight": "2"},
    ]
    model = Mock()
    model.invoke.return_value.content = "SELECT 1"
    result = SQLGenerationChain(model).generate("订单明细", schema)
    assert result["status"] == "success"
    prompt = unescape(_schema_text(model.invoke.call_args.args[0], 4000))
    assert prompt.index("orders -> customers") < prompt.index("orders -> items")
    assert prompt.count("weight=") == 1 and "weight=2.00" in prompt


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_prompt_build_errors_are_not_reported_as_provider_failures(asynchronous):
    model = Mock(ainvoke=AsyncMock())
    chain = SQLGenerationChain(model)
    chain._build_generate_messages = Mock(side_effect=ValueError("private details"))
    result = await chain.generate_async("查询", {}) if asynchronous else chain.generate("查询", {})
    assert result["status"] == "error" and "提示词" in result["error"]
    assert "private details" not in result["error"] and "模型配置" not in result["error"]
    model.invoke.assert_not_called()
    model.ainvoke.assert_not_awaited()
    assert chain.stats["failed_generations"] == 1


def test_budget_never_slices_a_relationship_or_an_escaped_field():
    from html import escape

    from core.chain.schema_prompt import schema_prompt

    edge = {
        "from_table": "users",
        "from_column": "id",
        "to_table": "orders",
        "to_column": "buyer",
        "extra_condition": "orders.price < 100 AND users.active > 0",
    }
    schema = schema_prompt(
        [{"table_name": "users"}, {"table_name": "orders"}],
        [
            {
                "table_name": "orders",
                "column_name": "a&b",
                "column_type": "INT",
                "column_comment": "</schema_data>",
            }
        ],
        [edge],
        query="users orders",
    )
    full = escape(str(schema), quote=False)
    assert "users.id = orders.buyer" in full
    assert schema.bounded(len(full)) == full
    for limit in range(len(full)):
        rendered = schema.bounded(limit)
        assert len(rendered) <= limit
        if "ON users" in rendered:
            assert "orders.price &lt; 100 AND users.active &gt; 0" in rendered
        if "- orders." in rendered:
            assert "orders.a&amp;b: INT" in rendered
        assert "</schema_data>" not in rendered


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_model_retry_stops_before_sleep_when_request_has_no_time(monkeypatch, asynchronous):
    from core.chain import sql_chain
    from core.utils.deadline import deadline_after

    model = Mock(ainvoke=AsyncMock(side_effect=RuntimeError("temporary")))
    model.invoke.side_effect = RuntimeError("temporary")
    chain = SQLGenerationChain(model)
    sleeper = AsyncMock() if asynchronous else Mock()
    monkeypatch.setattr(sql_chain.asyncio if asynchronous else sql_chain.time, "sleep", sleeper)
    with deadline_after(0.5):
        if asynchronous:
            result = await chain.generate_async("查询", {})
            model.ainvoke.assert_awaited_once()
        else:
            result = chain.generate("查询", {})
            model.invoke.assert_called_once()
    sleeper.assert_not_called()
    assert result["status"] == "error" and "超时" in result["error"]


def test_simultaneous_requests_keep_their_own_prompt_dialect():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from core.sql.generator import SQLGenerator

    model = Mock()
    model.invoke.return_value.content = "INSUFFICIENT_INFO"
    chain = SQLGenerationChain(model, dialect="sqlite")
    retriever = Mock()
    retriever.retrieve_all.return_value = []
    generator = SQLGenerator(model, retriever, chain)
    generator._get_schema_info = Mock(return_value=_schema(["orders"], 1))
    prepared = Barrier(2, timeout=3)

    def examples(ctx, identity):
        prepared.wait()
        return ""

    generator._prompt_examples = examples

    def generate(dialect):
        generator.generate_sql(
            f"查询 {dialect} 库的订单", target_dialect=dialect,
            target_database_id=dialect, auto_save_history=False,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(generate, ["mysql", "oracle"]))
    assert model.invoke.call_count == 2
    for call in model.invoke.call_args_list:
        system, human = call.args[0]
        dialect = "mysql" if "mysql" in human.content else "oracle"
        assert f"符合 {dialect} 方言" in system.content
    assert chain.dialect == chain.prompt_templates.dialect == "sqlite"
