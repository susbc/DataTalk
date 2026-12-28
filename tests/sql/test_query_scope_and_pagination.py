"""跨查询层级的表引用和按方言收紧的行数限制。"""
import sqlite3
from unittest.mock import Mock

import pytest

from core.agents.base import AgentContext, AgentInput
from core.agents.response import Artifact
from core.agents.sql_generation import SQLGenerationAgent
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.live_db import LiveDbManager
from core.metadata.service import MetadataService
from core.sql.generator import SQLGenerator
from core.sql.validator import constrain_read_query, validate_query_scope, validate_sql


def test_nested_cte_and_outer_business_table_are_distinct_through_execution(tmp_path):
    path = tmp_path / "orders.db"
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE Orders (id INTEGER, amount INTEGER);
            CREATE TABLE Refunds (amount INTEGER);
            INSERT INTO Orders VALUES (1, 50), (2, 75), (3, 25);
            INSERT INTO Refunds VALUES (10), (20);
        """)
    sql = (
        "SELECT id, amount, (WITH orders AS (SELECT amount FROM Refunds) "
        "SELECT SUM(amount) FROM orders) AS refunded FROM Orders ORDER BY id"
    )
    scope = validate_query_scope(sql, allowed_tables=["Refunds"], dialect="sqlite")
    assert scope["tables"] == ["orders", "refunds"]
    assert not scope["valid"]
    result = {"sql": sql, "allowed_tables": ["Refunds", "Orders"]}
    assert SQLGenerationAgent._extract_tables_from_result(result, "sqlite") == ["Orders", "Refunds"]

    live = LiveDbManager(configs={"mysql": {"url": f"sqlite:///{path}"}}, environ={})
    try:
        agent = SQLOptimizationAgent(AgentContext(metadata_service=MetadataService(live_manager=live)))
        agent._llm_optimize = Mock(return_value={"optimized_sql": sql.replace("FROM Orders", "\nFROM Orders")})
        response = agent.execute(AgentInput(
            user_query="优化 SQL", conversation_id="one", message_id="m1", intent="sql_optimize",
            parameters={"sql": sql, "database_connection": "live:mysql"},
        ))
        card = next(a.data for a in response.artifacts if a.type == Artifact.SQL)
        assert card["allowed_tables"] == ["Orders", "Refunds"]
        generator = SQLGenerator(None, None, Mock(), live_manager=live, config={"sql_query_max_rows": 2})
        result = generator.execute_sql(
            card["sql"], execution_target=card["database_id"],
            allowed_tables=card["allowed_tables"], allowed_schemas=card["allowed_schemas"],
        )
        assert result["truncated"]
        assert result["data"] == [
            {"id": 1, "amount": 50, "refunded": 30}, {"id": 2, "amount": 75, "refunded": 30},
        ]
    finally:
        live.dispose()


@pytest.mark.parametrize(("dialect", "sql", "expected"), [
    ("sqlite", "WITH recent AS (SELECT id FROM orders) SELECT id FROM RECENT", ["orders"]),
    ("sqlite", "WITH recent AS (SELECT id FROM orders) SELECT id FROM main.recent", ["main.recent", "orders"]),
    ("sqlite", "WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<3) "
               "SELECT * FROM seq", []),
    ("sqlite", "WITH seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<3) "
               "SELECT * FROM seq", []),
    ("sqlite", "WITH recent AS (SELECT * FROM base), base AS (SELECT id FROM orders) "
               "SELECT * FROM recent", ["orders"]),
    ("postgresql", 'WITH "Recent" AS (SELECT id FROM orders) SELECT id FROM recent', ["recent", "orders"]),
    ("postgresql", "WITH orders AS (SELECT id FROM orders) SELECT * FROM orders", ["orders"]),
])
def test_cte_visibility_follows_each_scope(dialect, sql, expected):
    scope = validate_query_scope(sql, dialect=dialect)
    assert scope["valid"]
    assert scope["tables"] == expected


@pytest.mark.parametrize("dialect", ["spark", "sqlserver", "postgresql"])
def test_database_qualifier_cannot_be_silently_discarded(dialect):
    sql = "SELECT id FROM warehouse.sales.orders"
    scoped = dict(allowed_tables=["orders"], dialect=dialect)
    rejected = validate_query_scope(sql, allowed_schemas=["sales"], **scoped)
    assert not rejected["valid"]
    assert rejected["tables"] == ["warehouse.sales.orders"]
    assert validate_query_scope(sql, allowed_schemas=["warehouse.sales"], **scoped)["valid"]
    assert not validate_query_scope(sql, allowed_schemas=["archive.sales"], **scoped)["valid"]


@pytest.mark.parametrize("dialect", ["sparksql", "spark", "postgresql", "sqlserver", "oceanbase"])
def test_product_dialects_are_understood_by_both_parsers(dialect):
    sql = "SELECT id FROM orders ORDER BY id"
    assert validate_sql(sql, dialect=dialect)["valid"]
    assert validate_query_scope(sql, dialect=dialect)["tables"] == ["orders"]


@pytest.mark.parametrize(("requested", "expected"), [(0, 0), (1, 1), (5, 5), (500, 6)])
def test_oracle_fetch_bound_on_the_actual_execution_path(requested, expected):
    sql = f"SELECT id FROM orders ORDER BY id FETCH FIRST {requested} ROWS ONLY"
    assert validate_sql(sql, dialect="oracle")["valid"]
    live = Mock()
    live.execute.return_value = ([], False)
    generator = SQLGenerator(None, None, Mock(), live_manager=live, config={"sql_query_max_rows": 5})
    result = generator.execute_sql(sql, allowed_tables=["orders"], execution_target="live:oracle")
    assert result["status"] == "success"
    live.execute.assert_called_once_with(
        "oracle", f"SELECT id FROM orders ORDER BY id FETCH FIRST {expected} ROWS ONLY", max_rows=5,
        timeout_ms=10_000,
    )


def test_oracle_fetch_preserves_offset_and_rejects_non_row_bounds():
    query = "SELECT id FROM orders ORDER BY id "
    page = query + "OFFSET 3 ROWS FETCH NEXT 100 ROWS ONLY"
    assert constrain_read_query(page, 5, dialect="oracle") == (
        query + "OFFSET 3 ROWS FETCH NEXT 6 ROWS ONLY"
    )
    for clause in ("FETCH FIRST 10 PERCENT ROWS ONLY", "FETCH FIRST 3 ROWS WITH TIES"):
        with pytest.raises(ValueError):
            constrain_read_query(query + clause, 5, dialect="oracle")
