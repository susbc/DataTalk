"""Legacy live targets use the currently tested connection and reflect only metadata."""
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.exc import OperationalError

from core.chain.sql_chain import SQLGenerationChain
from core.history.sqlite_client import SQLiteClient
from core.live_db import DatabaseConfigStore, LiveDbError, LiveDbManager, parse_live_target
from core.live_db.connections import create_connection_engine
from core.sql.generator import SQLGenerator


@pytest.fixture
def connection_store(tmp_path):
    return DatabaseConfigStore(tmp_path / "connections.json")


def _save_sqlite(store, path, connection_id, table_name):
    with sqlite3.connect(path) as connection:
        connection.executescript(f"""
            CREATE TABLE {table_name} (id INTEGER PRIMARY KEY AUTOINCREMENT, note TEXT);
            CREATE TABLE sql_generation_history (id INTEGER PRIMARY KEY);
            CREATE TABLE conversation_contexts (id INTEGER PRIMARY KEY);
        """)
    return store.save({"id": connection_id, "name": connection_id, "database": str(path),
                       "dialect": "sqlite"}, tested=True)


def _remote_config(dialect, connection_id):
    return {"id": connection_id, "name": connection_id, "dialect": dialect,
            "host": "private.internal", "database": "private_database", "password": "secret"}


@pytest.mark.parametrize(("value", "expected"), [
    ("live:mysql", ("mysql", None)),
    ("live:sqlite:orders-1", ("sqlite", "orders-1")),
    ("live:postgresql", ("postgresql", None)),
    ("live:sqlite", None),
    ("live:mysql:", None),
    ("live:unregistered:orders", None),
    ("live:mysql:orders:archive", None),
    ("livedb:orders", None),
])
def test_parse_live_target(value, expected):
    assert parse_live_target(value) == expected


def test_list_legacy_targets_returns_only_safe_descriptors(connection_store):
    connection_store.save(_remote_config("mysql", "tested-orders"), tested=True)
    connection_store.save(_remote_config("mysql", "untested-orders"), tested=False)
    connection_store.save(_remote_config("postgresql", "tenant-orders"), tested=True)
    manager = LiveDbManager(connection_store=connection_store, environ={
        "LIVE_DB_MYSQL_URL": "mysql+pymysql://user:secret@private.internal/legacy",
        "LIVE_DB_POSTGRESQL_CONFIG_FILE": "/not/read/by/legacy.json",
    })

    assert manager.list_legacy_targets() == [
        {"id": "live:mysql", "name": "MySQL", "dialect": "mysql", "can_execute": True},
        {"id": "live:mysql:tested-orders", "name": "tested-orders", "dialect": "mysql", "can_execute": False},
    ]
    assert not manager.is_legacy_target_configured("live:postgresql")
    assert not manager.is_legacy_target_configured("live:postgresql:tenant-orders")
    with pytest.raises(LiveDbError, match="无法访问"):
        manager.get_target_schema("live:postgresql")


def test_named_reflection_isolated_by_connection_id(tmp_path, connection_store):
    _save_sqlite(connection_store, tmp_path / "target #1.db", "first", "orders")
    _save_sqlite(connection_store, tmp_path / "target 2.db", "second", "returns")
    manager = LiveDbManager(connection_store=connection_store, environ={})

    orders = manager.get_target_schema("live:sqlite:first")
    assert orders["schema"] == "main"
    assert [table["table_name"] for table in orders["tables"]] == ["orders"]
    assert orders["columns"][0]["is_primary_key"]
    assert not orders["columns"][0]["is_nullable"]
    returns = manager.get_target_schema("live:sqlite:second", table_name="returns", include_columns=False)
    assert returns["tables"] == [{"table_name": "returns", "table_comment": ""}]
    assert returns["columns"] == []
    assert manager.get_target_schema("live:sqlite:second", table_name="orders")["tables"] == []


def test_named_target_ignores_changed_or_wrong_dialect_config(connection_store):
    saved = connection_store.save(_remote_config("mysql", "orders"), tested=True)
    manager = LiveDbManager(connection_store=connection_store, environ={})
    assert manager.is_legacy_target_configured("live:mysql:orders")
    assert not manager.is_legacy_target_configured("live:hive:orders")

    connection_store.save({**saved, "password": "new-password"})
    assert manager.list_legacy_targets() == []
    with pytest.raises(LiveDbError, match="未通过"):
        manager.get_target_schema("live:mysql:orders")


def test_named_sqlite_metadata_engine_is_read_only(tmp_path, connection_store):
    record = _save_sqlite(connection_store, tmp_path / "target.db", "orders", "orders")
    engine = create_connection_engine(record, sqlite_read_only=True)
    try:
        with engine.connect() as connection:
            with pytest.raises(OperationalError, match="readonly"):
                connection.exec_driver_sql("CREATE TABLE rejected (id INTEGER)")
    finally:
        engine.dispose()


def test_named_schema_errors_do_not_expose_driver_details(connection_store, monkeypatch):
    connection_store.save(_remote_config("mysql", "orders"), tested=True)
    manager = LiveDbManager(connection_store=connection_store, environ={})

    def fail(*_args, **_kwargs):
        raise RuntimeError("mysql+pymysql://user:secret@private.internal/orders")

    monkeypatch.setattr("core.live_db.connections.create_connection_engine", fail)
    with pytest.raises(LiveDbError) as error:
        manager.get_target_schema("live:mysql:orders")
    assert str(error.value) == "活体数据库元数据读取失败，请检查连接和读取权限"
    assert error.value.__suppress_context__


@pytest.fixture
def large_target(tmp_path, connection_store):
    path = tmp_path / "large.db"
    client = SQLiteClient(str(path))
    assert client.connect()
    client.close()
    with sqlite3.connect(path) as connection:
        for i in range(30):
            connection.execute(f"CREATE TABLE demo_{i:02} (id INTEGER PRIMARY KEY)")
    connection_store.save(
        {"id": "large", "name": "large", "database": str(path), "dialect": "sqlite"},
        tested=True,
    )
    return LiveDbManager(connection_store=connection_store, environ={})


def test_explicit_table_after_first_30_gets_columns_in_generation_prompt(large_target, monkeypatch):
    from sqlalchemy.engine.reflection import Inspector

    reflected = []
    original = Inspector.get_columns

    def track_columns(inspector, name, **kwargs):
        reflected.append(name)
        return original(inspector, name, **kwargs)

    monkeypatch.setattr(Inspector, "get_columns", track_columns)
    llm = Mock()
    llm.invoke.return_value.content = (
        "SELECT target_id, risk_level, create_time FROM risk_blacklist WHERE is_deleted = 0"
    )
    generator = SQLGenerator(llm, None, SQLGenerationChain(llm), live_manager=large_target)
    result = generator.generate_sql(
        "为 SQLite 生成查询 SQL，从 risk_blacklist 读取 target_id、risk_level 和 create_time，"
        "只保留 is_deleted = 0 的记录。",
        target_database_id="live:sqlite:large", auto_save_history=False,
    )

    prompt = llm.invoke.call_args.args[0][0].content
    assert "表 [risk_blacklist]" in prompt and "risk_level:" in prompt
    assert reflected[0] == "risk_blacklist"
    assert len(reflected) == 5
    assert result["validation"]["valid"]
    assert result["allowed_tables"] == ["risk_blacklist"]


@pytest.mark.asyncio
async def test_live_scope_checks_unprompted_joins_against_the_same_catalog(large_target):
    sql = "SELECT a.user_id FROM user_account a JOIN main.users u ON a.user_id = u.user_id"
    generate = AsyncMock(return_value={"sql": sql, "status": "success"})
    chain = SimpleNamespace(dialect="sqlite", retrieval_top_k=2, generate_async=generate)
    generator = SQLGenerator(None, None, chain, live_manager=large_target)
    result = await generator.generate_sql_async(
        "查询USER_ACCOUNT表的账户及用户信息", target_database_id="live:sqlite:large",
        auto_save_history=False,
    )

    schema = generate.call_args.kwargs["schema_info"]
    assert [table["table_name"] for table in schema["tables"]] == [
        "user_account", "account_freeze_log",
    ]
    assert "visible_table_names" not in schema
    assert result["validation"]["valid"]
    assert result["allowed_tables"] == ["user_account", "users"]


@pytest.mark.parametrize("table", ["unknown_table", "sql_generation_history", "other.users"])
def test_user_mentions_do_not_authorize_unavailable_live_tables(large_target, table):
    generate = Mock(return_value={"sql": f"SELECT id FROM {table}", "status": "success"})
    chain = SimpleNamespace(dialect="sqlite", generate=generate)
    generator = SQLGenerator(None, None, chain, live_manager=large_target)
    result = generator.generate_sql(
        f"从 {table} 查询 id", target_database_id="live:sqlite:large", auto_save_history=False,
    )
    assert not result["validation"]["valid"]
    assert table not in result["allowed_tables"]


def test_execution_uses_message_target_after_a_dialect_switch():
    local_db = Mock()
    live_manager = Mock()
    live_manager.execute.return_value = ([], False)
    chain = SQLGenerationChain(Mock(), dialect="mysql")
    generator = SQLGenerator(
        None, None, chain, db_client=local_db, live_manager=live_manager,
        config={"sql_scope_enforcement": False},
    )

    local = generator.execute_sql("SELECT id FROM chat_messages")
    assert local["status"] == "error" and "禁止访问内部表" in local["error"]
    local_db.execute_query_limited.assert_not_called()

    generator._switch_dialect_if_needed("sqlite")
    live = generator.execute_sql("SELECT id FROM chat_messages", execution_target="live:mysql")
    assert live["status"] == "success"
    live_manager.execute.assert_called_once()
