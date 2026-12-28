"""实时库只读元数据召回及后续精确补列，全程不调用模型或外部数据库。"""

import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine.reflection import Inspector
from sqlalchemy.exc import OperationalError

from core.live_db import DatabaseConfigStore, LiveDbError, LiveDbManager
from core.live_db.schema_recall import query_tables
from core.utils.deadline import deadline_after


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / "large.db"
    with sqlite3.connect(path) as conn:
        for i in range(30):
            conn.execute(f"CREATE TABLE a{i:02d} (id INTEGER)")
        conn.executescript("""
            CREATE TABLE orders (order_id INTEGER PRIMARY KEY, total_amount INTEGER);
            CREATE TABLE zz01 (ticket_id INTEGER PRIMARY KEY, 净赔付额 INTEGER);
            CREATE TABLE zz02 (dispatch_region TEXT, ticket_id INTEGER);
            CREATE TABLE sql_generation_history (dispatch_region TEXT);
        """)
    store = DatabaseConfigStore(tmp_path / "connections.json")
    record = store.save(
        {"id": "biz", "name": "biz", "database": str(path), "dialect": "sqlite"},
        tested=True,
    )
    return LiveDbManager(environ={}, connection_store=store), store, record


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("统计上月订单销售额", "orders"),
        ("查询上月净赔付额", "zz01"),
        ("按 dispatch_region 分组", "zz02"),
        ("查 ZZ01 表里的订单信息", "zz01"),
    ],
)
def test_chinese_and_field_matches_promote_late_tables_with_bounded_reflection(
    catalog,
    monkeypatch,
    query,
    expected,
):
    manager, _, _ = catalog
    reflected = []
    original = Inspector.get_columns

    def track(inspector, name, **kwargs):
        reflected.append(name)
        return original(inspector, name, **kwargs)

    monkeypatch.setattr(Inspector, "get_columns", track)
    schema = manager.get_target_schema("live:sqlite:biz", user_query=query, retrieval_top_k=2)
    assert reflected[0] == expected and len(reflected) == 2
    assert [row["table_name"] for row in schema["tables"]] == reflected
    assert {col["table_name"] for col in schema["columns"]} == set(reflected)
    assert len(schema["visible_table_names"]) == 33
    assert "sql_generation_history" not in schema["visible_table_names"]


def test_exact_batch_rechecks_visibility_without_falling_back_to_the_first_tables(catalog):
    manager, _, _ = catalog
    target = "live:sqlite:biz"
    requested = ["zz02", "orders", "sql_generation_history", "missing", "ZZ01", "orders"]
    schema = manager.get_target_schema(
        target,
        table_names=requested,
        expected_revision=manager.target_revision(target),
    )
    assert [row["table_name"] for row in schema["tables"]] == ["orders", "zz02"]
    assert {c["column_name"] for c in schema["columns"]} == {
        "order_id",
        "total_amount",
        "dispatch_region",
        "ticket_id",
    }
    assert manager.get_target_schema(target, table_names=[])["tables"] == []


def test_retarget_cannot_supply_columns_to_a_previous_generation(catalog, tmp_path):
    manager, store, record = catalog
    target = "live:sqlite:biz"
    revision = manager.target_revision(target)
    other = tmp_path / "other.db"
    with sqlite3.connect(other) as conn:
        conn.execute("CREATE TABLE orders (different_column INTEGER)")
    store.save({**record, "database": str(other)}, tested=True)
    with pytest.raises(LiveDbError):
        manager.get_target_schema(target, table_names=["orders"], expected_revision=revision)
    schema = manager.get_target_schema(target, user_query="订单")
    assert [c["column_name"] for c in schema["columns"]] == ["different_column"]


def test_catalog_comment_search_respects_schema_and_visible_names():
    # 本地模拟 MySQL 目录，执行实际的参数化目录查询，含同名的其他 Schema 和不可见表。
    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        conn.connection.driver_connection.create_function(
            "concat_ws",
            -1,
            lambda sep, *args: sep.join(args),
        )
        conn.exec_driver_sql("ATTACH DATABASE ':memory:' AS information_schema")
        conn.exec_driver_sql(
            "CREATE TABLE information_schema.tables "
            "(table_schema TEXT, table_name TEXT, table_comment TEXT)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE information_schema.columns "
            "(table_schema TEXT, table_name TEXT, column_name TEXT, column_comment TEXT)"
        )
        for schema, name, comment, detail in [
            ("shop", "x", "维修工单", "开单时间"),
            ("shop", "y", "客户欠款", "质保金"),
            ("shop", "private", "维修工单", "质保金"),
            ("other", "x", "不应读取", "质保金"),
        ]:
            conn.exec_driver_sql(
                "INSERT INTO information_schema.tables VALUES (?,?,?)", (schema, name, comment)
            )
            conn.exec_driver_sql(
                "INSERT INTO information_schema.columns VALUES (?,?,?,?)",
                (schema, name, "c", detail),
            )
        proxy = SimpleNamespace(dialect=SimpleNamespace(name="mysql"), execute=conn.execute)
        for query, expected in [("查维修工单", "x"), ("统计质保金", "y")]:
            comments = {}
            assert query_tables(
                ["a", "x", "y"],
                query,
                1,
                connection=proxy,
                schema="shop",
                comments=comments,
            ) == [expected]
            assert list(comments) == [expected]
            assert comments[expected] in {"维修工单", "客户欠款"}
    engine.dispose()


def test_catalog_failure_falls_back_to_visible_names_and_respects_deadlines():
    execute = Mock(side_effect=OperationalError("unavailable", {}, Exception()))
    proxy = SimpleNamespace(dialect=SimpleNamespace(name="mysql"), execute=execute)
    options = dict(connection=proxy, schema="shop")
    assert query_tables(["a", "orders"], "订单", 1, **options) == ["orders"]
    assert query_tables(["a", "b"], "未知业务词", 1, **options) == ["a", "b"]
    with deadline_after(0), pytest.raises(TimeoutError):
        query_tables(["a", "b"], "订单", 1, **options)
    assert execute.call_count == 2


@pytest.mark.parametrize(("field", "valid"), [("ticket_id", True), ("missing_amount", False)])
def test_generation_checks_columns_of_a_visible_table_outside_the_prompt(catalog, field, valid):
    from core.sql.generator import SQLGenerator

    manager, _, _ = catalog
    candidate = f"SELECT z.{field} FROM orders o JOIN zz02 z ON o.order_id = z.ticket_id"
    generate = Mock(return_value={"sql": candidate, "status": "success"})
    chain = SimpleNamespace(dialect="sqlite", retrieval_top_k=1, generate=generate)
    generator = SQLGenerator(None, None, chain, live_manager=manager)
    result = generator.generate_sql(
        "统计上月订单销售额",
        target_database_id="live:sqlite:biz",
        auto_save_history=False,
    )
    prompt = generate.call_args.kwargs["schema_info"]
    assert {t["table_name"] for t in prompt["tables"]} == {"orders"}
    assert {c["table_name"] for c in prompt["columns"]} == {"orders"}
    assert result["validation"]["valid"] is valid
    if valid:
        assert result["allowed_tables"] == ["orders", "zz02"]
    else:
        assert "z.missing_amount" in result["error"]


def test_live_sqlite_declared_key_is_verified_before_rejecting_a_join(tmp_path):
    from core.sql.generator import SQLGenerator

    path = tmp_path / "typed.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE accounts (user_id INTEGER PRIMARY KEY);
            CREATE TABLE marks (target_id INTEGER, target_type INTEGER, UNIQUE(target_type,target_id));
        """)
    store = DatabaseConfigStore(tmp_path / "connections.json")
    store.save({"id": "typed", "name": "typed", "database": str(path), "dialect": "sqlite"}, tested=True)
    manager = LiveDbManager(environ={}, connection_store=store)
    query = "SELECT a.user_id FROM accounts a JOIN marks m ON m.target_id = a.user_id"
    generate = Mock(side_effect=[
        {"status": "success", "sql": query},
        {"status": "success", "sql": query + " AND m.target_type = 1"},
    ])
    chain = SimpleNamespace(dialect="sqlite", retrieval_top_k=1, generate=generate)
    generator = SQLGenerator(None, None, chain, live_manager=manager)
    options = dict(target_database_id="live:sqlite:typed", auto_save_history=False)
    bad = generator.generate_sql("查询 accounts 的用户", **options)
    assert bad["status"] == "error" and "m.target_type" in bad["error"]
    good = generator.generate_sql("查询 accounts 的用户", **options)
    assert good["validation"]["valid"] is True


def test_sql_literal_is_not_sent_to_catalog_or_matched_as_a_table():
    proxy = SimpleNamespace(
        dialect=SimpleNamespace(name="mysql"),
        execute=Mock(side_effect=OperationalError("unavailable", {}, Exception())),
    )
    matched = query_tables(
        ["archive", "orders"], "订单 SELECT * FROM orders WHERE note='archive confidentialvalue'",
        1, connection=proxy, schema="shop",
    )
    assert matched == ["orders"]
    query_tables(
        ["archive", "orders"], "订单 WHERE note='archive confidentialvalue'",
        1, connection=proxy, schema="shop",
    )
    assert "confidentialvalue" not in str(proxy.execute.call_args)


@pytest.mark.parametrize("visible", [None, ["Books", "books", "users"]])
def test_case_ambiguous_visible_tables_are_not_merged(visible):
    from core.sql.generator import SQLGenerator

    live = Mock()
    generator = SQLGenerator(None, None, SimpleNamespace(dialect="postgresql"), live_manager=live)
    tables = ["Books", "books"]
    result = generator._validate_generation_result(
        dict(status="success", sql="SELECT id FROM books", target_database_id="live:postgresql:p"),
        "postgresql", tables, [], visible, live_revision="initial",
        schema_info={"columns": [{"table_name": table, "column_name": "id"} for table in tables]},
    )
    assert "大小写" in result["error"]
    live.get_target_schema.assert_not_called()
