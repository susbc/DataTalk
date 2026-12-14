"""增量请求的路由、提示词与表引用。"""

from html import escape
from unittest.mock import Mock

import numpy as np
import pytest

from core.agents.base import AgentContext
from core.agents.service import build_default_agent_service
from core.chain.sql_chain import SQLGenerationChain
from core.conversation.context_manager import ConversationContextManager
from core.embedding_factory import EmbeddingFactory
from core.history.sqlite_client import SQLiteClient
from core.live_db import LiveDbManager
from core.retrieval.bm25_tfidf import KnowledgeRetriever
from core.sql.generator import SQLGenerator


@pytest.fixture
def db(tmp_path):
    client = SQLiteClient(str(tmp_path / "review2.db"))
    assert client.connect()
    try:
        yield client
    finally:
        client.close()


def fake_embeddings():
    factory = EmbeddingFactory(provider="offline", dimensions=4)
    factory.get_embedding = Mock(return_value=np.ones(4, dtype=np.float32))
    factory.get_embeddings_batch = Mock(
        side_effect=lambda texts: np.ones((len(texts), 4), dtype=np.float32)
    )
    return factory


@pytest.mark.parametrize(
    "question,expected",
    [
        ("请生成 SQL，关联 orders 表和 customers 表，按客户统计订单金额", "sql_generate"),
        ("生成 SQL，按 user_id 分组，列出 orders 表内总金额最高的 3 位用户", "sql_generate"),
        ("列出当前库的所有表", "metadata_qa"),
    ],
)
def test_explicit_generation_and_metadata_are_distinct(question, expected):
    from core.agents.router import RouterAgent

    routed = RouterAgent().route(
        question, context_snapshot={"target_database_id": "live:sqlite:demo"}
    )
    assert routed.intent == expected


def test_follow_up_refers_to_the_queried_table(tmp_path):
    import sqlite3
    from core.live_db import DatabaseConfigStore
    from core.metadata.service import MetadataService

    path = tmp_path / "schema.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE orders (id INTEGER, amount INTEGER)")
        conn.execute("CREATE TABLE customers (id INTEGER, name TEXT)")
        conn.execute("CREATE TABLE invoices (id INTEGER, code TEXT)")
    configs = DatabaseConfigStore(tmp_path / "connections.json")
    saved = configs.save(
        {"name": "订单库", "dialect": "sqlite", "database": str(path)}, tested=True
    )
    manager = LiveDbManager(environ={}, connection_store=configs)
    try:
        model = Mock()
        model.invoke.return_value.content = "SELECT id, amount FROM orders"
        generator = SQLGenerator(model, None, SQLGenerationChain(model), live_manager=manager)
        service = build_default_agent_service(
            AgentContext(
                sql_generator=generator,
                live_manager=manager,
                metadata_service=MetadataService(live_manager=manager),
                context_manager=ConversationContextManager(str(tmp_path / "task.db")),
            )
        )

        def ask(q):
            return service.handle_message(
                user_query=q,
                conversation_id="conv",
                target_database_id=f"live:sqlite:{saved['id']}",
            )

        first = ask("查询 orders 表中的所有订单金额")
        assert first.data["sql"] == "SELECT id, amount FROM orders"
        result = ask("这个表有哪些字段？")
        assert [col["name"] for col in result.data["columns"]] == ["id", "amount"]
    finally:
        manager.dispose()


@pytest.mark.parametrize("thresholds", [2, 32])
def test_follow_up_prompt_includes_the_current_requirement(db, tmp_path, thresholds):
    expr = [
        f"SUM(CASE WHEN trans_amount >= {i} THEN 1 ELSE 0 END) AS n_{i}" for i in range(thresholds)
    ]
    old = "SELECT " + ", ".join(expr) + " FROM transaction_record"
    assert len(old) <= 2000
    assert db.execute_query(old, raise_on_error=True)
    model = Mock()
    model.invoke.return_value.content = old
    generator = SQLGenerator(
        model,
        KnowledgeRetriever(embedding_factory=fake_embeddings()),
        SQLGenerationChain(model),
        db_client=db,
        config={"few_shot_enabled": False},
    )
    service = build_default_agent_service(
        AgentContext(
            sql_generator=generator,
            context_manager=ConversationContextManager(str(tmp_path / "prompts.db")),
        )
    )
    common = dict(conversation_id="question", target_database_id="demo", target_dialect="sqlite")
    first = service.handle_message(user_query="统计各个交易金额阈值对应的笔数", **common)
    assert first.data["sql"] == old
    requirement = "再过滤掉金额小于500的订单"
    second = service.handle_message(user_query=requirement, **common)
    assert model.invoke.call_count == 2
    assert second.status.value == "completed"
    prompt = "".join(m.content for m in model.invoke.call_args.args[0])
    assert requirement in prompt and escape(old, quote=False) in prompt
    assert len(prompt) <= 4000


def test_table_reference_ignores_cte_and_asks_about_multiple_tables():
    from core.agents.router import RouterAgent
    from core.agents.sql_generation import SQLGenerationAgent

    tables = SQLGenerationAgent._extract_tables_from_result(
        {
            "sql": "WITH src AS (SELECT * FROM Orders) SELECT * FROM src JOIN users ON users.id=src.uid",
            "allowed_tables": ["unused", "Orders", "users"],
        },
        "sqlite",
    )
    assert sorted(tables) == ["Orders", "users"]
    route = RouterAgent().route(
        "这个表有哪些字段？", context_snapshot={"current_task": {"tables": tables}}
    )
    assert route.need_clarification


def test_incremental_literal_case_and_oversize_input():
    from core.agents.router import RouterAgent
    from core.chain.prompts import (
        IncrementalSQLQuery,
        SQLPromptTemplates,
        SemanticPromptBudgetError,
    )

    query = "再过滤 code = 'AbC'"
    result = RouterAgent().route(
        query, context_snapshot={"current_task": {"sql": "SELECT code FROM orders"}}
    )
    assert result.parameters["query_requirement"] == query
    templates = SQLPromptTemplates(max_length=4000)
    with pytest.raises(SemanticPromptBudgetError, match="修改要求"):
        templates.create_sql_generation_messages(
            user_query=IncrementalSQLQuery(query + " > " * 1000), schema_info="", knowledge_info=""
        )
