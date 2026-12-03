"""Legacy live targets use the currently tested connection and reflect only metadata."""
import sqlite3

import pytest
from sqlalchemy.exc import OperationalError

from core.live_db import DatabaseConfigStore, LiveDbError, LiveDbManager, parse_live_target
from core.live_db.connections import create_connection_engine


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
