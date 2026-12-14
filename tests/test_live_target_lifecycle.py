"""连接复测、替换或撤销时，不发布旧目标的结构或测试状态。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from unittest.mock import MagicMock, Mock

import pytest

from core.live_db import (
    DatabaseConfigError,
    DatabaseConfigStore,
    LiveDbError,
    LiveDbManager,
    connection_fingerprint,
    test_connection as run_connection_test,
)
from core.live_db import metadata_builder
from core.live_db.manager import POSTGRESQL_CONFIG_FILE_ENV
from core.metadata.service import MetadataService


def _database(path, name):
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY)")
    return path


@pytest.fixture
def named(tmp_path):
    path = _database(tmp_path / "orders.db", "orders")
    store = DatabaseConfigStore(tmp_path / "connections.json")
    record = store.save({
        "id": "orders", "name": "订单", "dialect": "sqlite", "database": str(path),
    }, tested=True)
    return path, store, record


def test_sqlite_file_replacement_requires_retest_but_normal_writes_do_not(named, tmp_path):
    path, store, record = named
    manager = LiveDbManager(environ={}, connection_store=store)
    with closing(sqlite3.connect(path)) as db:
        db.execute("INSERT INTO orders VALUES (1)")
        db.commit()
    assert store.is_tested(record)
    _database(tmp_path / "other.db", "other").replace(path)
    assert not store.list_tested()
    with pytest.raises(LiveDbError):
        manager.get_target_schema("live:sqlite:orders")
    with pytest.raises(DatabaseConfigError):
        store.mark_tested("orders", expected_fingerprint=record["tested_fingerprint"])
    run_connection_test(record)
    store.mark_tested("orders", expected_fingerprint=connection_fingerprint(record))
    assert manager.get_target_schema("live:sqlite:orders")["tables"][0]["table_name"] == "other"


def test_sqlite_path_only_fingerprint_requires_one_retest(named):
    _, store, record = named
    payload = {k: record[k] for k in ("dialect", "host", "port", "user", "password", "database", "schema")}
    record["tested_fingerprint"] = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    store.path.write_text(json.dumps({"version": 1, "connections": [record]}))
    assert store.get("orders") == record
    assert not store.list_tested()
    store.mark_tested("orders")
    assert store.list_tested()[0]["name"] == "订单"


def test_tested_sqlite_save_rechecks_file_under_config_lock(named, tmp_path):
    path, store, record = named
    pending = {**record, "id": "pending", "name": "待保存"}
    fingerprint = connection_fingerprint(pending)
    _database(tmp_path / "other.db", "other").replace(path)
    with pytest.raises(DatabaseConfigError):
        store.save(pending, tested=True, expected_fingerprint=fingerprint)
    assert store.get("pending") is None


@pytest.mark.parametrize("key", ["id", "name"])
def test_ambiguous_saved_targets_do_not_select_or_overwrite_a_record(named, tmp_path, key):
    _, store, record = named
    second = store.save({
        **record, "id": "second", "name": "另一库",
        "database": str(_database(tmp_path / "second.db", "other")),
    }, tested=True)
    second[key] = record[key]
    raw = json.dumps({"version": 1, "connections": [record, second]})
    store.path.write_text(raw)
    manager = LiveDbManager(environ={}, connection_store=store)
    assert manager.list_legacy_targets() == []
    with pytest.raises(LiveDbError):
        manager.get_target_schema("live:sqlite:orders")
    with pytest.raises(DatabaseConfigError):
        store.save({**record, "name": "新名称"})
    assert store.path.read_text() == raw


def test_late_success_does_not_restore_a_revoked_test(named):
    from streamlit.testing.v1 import AppTest

    _, store, record = named
    app = AppTest.from_string("""
import streamlit as st
from app.pages.database_settings import render_database_settings
render_database_settings(store=st.session_state.store, tester=st.session_state.tester)
""", default_timeout=15)
    app.session_state["store"] = store
    app.session_state["tester"] = lambda _: store.invalidate_test(record)
    app.run()
    picker = app.selectbox(key="database_config_selected")
    picker.select(picker.options[1]).run()
    next(b for b in app.button if b.label == "测试连接").click().run()
    assert not app.exception
    assert not store.list_tested()
    assert app.error and not app.success


@pytest.mark.parametrize("change", ["revoke", "delete", "retest", "replace", "file"])
def test_named_reflection_cannot_publish_a_stale_result(named, tmp_path, monkeypatch, change):
    path, store, record = named
    manager = LiveDbManager(environ={}, connection_store=store)
    reflect = manager._reflect_schema

    def change_during_read(*args, **kwargs):
        result = reflect(*args, **kwargs)
        assert result["tables"][0]["table_name"] == "orders"
        if change == "revoke":
            store.invalidate_test(record)
        elif change == "delete":
            store.path.unlink()
        elif change == "retest":
            store.mark_tested("orders")
        elif change == "replace":
            store.save({**record, "database": str(_database(tmp_path / "new.db", "other"))}, tested=True)
        else:
            _database(tmp_path / "new.db", "other").replace(path)
        return result

    reader = Mock(side_effect=change_during_read)
    monkeypatch.setattr(manager, "_reflect_schema", reader)
    result = MetadataService(live_manager=manager).list_tables("live:sqlite:orders")
    reader.assert_called_once()
    assert result.data is None and not result.source_info.is_complete


def test_server_config_removed_during_reflection_discards_tables(tmp_path, monkeypatch):
    path = _database(tmp_path / "server.db", "orders")
    env = {"LIVE_DB_MYSQL_URL": f"sqlite:///{path}"}
    manager = LiveDbManager(environ=env)
    reflect = manager._reflect_schema

    def revoke(*args, **kwargs):
        result = reflect(*args, **kwargs)
        env.clear()
        return result

    monkeypatch.setattr(manager, "_reflect_schema", revoke)
    try:
        with pytest.raises(LiveDbError):
            manager.get_target_schema("live:mysql")
        assert "mysql" not in manager._engines
    finally:
        manager.dispose()


def test_server_target_removed_then_readded_does_not_reuse_old_pool(tmp_path):
    path = _database(tmp_path / "server.db", "orders")
    env = {"LIVE_DB_MYSQL_URL": f"sqlite:///{path}"}
    manager = LiveDbManager(environ=env)
    try:
        assert manager.get_target_schema("live:mysql")["tables"][0]["table_name"] == "orders"
        url = env.pop("LIVE_DB_MYSQL_URL")
        assert not manager.is_legacy_target_configured("live:mysql")
        assert "mysql" not in manager._engines
        _database(tmp_path / "other.db", "other").replace(path)
        env["LIVE_DB_MYSQL_URL"] = url
        assert manager.get_target_schema("live:mysql")["tables"][0]["table_name"] == "other"
    finally:
        manager.dispose()


def _postgres(tmp_path):
    config = {
        "dialect": "postgresql", "tenant_id": "tenant", "data_source_id": "source",
        "database_connection_id": "live:postgresql", "schema": "public",
        "connection_config_version": 1, "secret_version": "v1", "permission_policy_version": 1,
        "statement_timeout_ms": 5000, "secret_ref": str(tmp_path),
    }
    path = tmp_path / "deployment.json"
    path.write_text(json.dumps(config))
    return path, config


def test_managed_postgres_cannot_fall_back_to_local_url_after_scope_check(tmp_path, monkeypatch):
    path, _ = _postgres(tmp_path)
    other = _database(tmp_path / "other.db", "other")
    env = {POSTGRESQL_CONFIG_FILE_ENV: str(path), "LIVE_DB_POSTGRESQL_URL": f"sqlite:///{other}"}
    manager = LiveDbManager(environ=env)
    authorize = manager.require_postgres_scope

    def remove_managed(**kwargs):
        allowed = authorize(**kwargs)
        env.pop(POSTGRESQL_CONFIG_FILE_ENV)
        return allowed

    monkeypatch.setattr(manager, "require_postgres_scope", remove_managed)
    try:
        result = MetadataService(live_manager=manager).list_tables("live:postgresql", tenant_id="tenant")
        assert result.data is None and not result.source_info.is_complete
        assert not manager._engines
    finally:
        manager.dispose()


@pytest.mark.parametrize("change", ["revoke", "rotate"])
def test_managed_postgres_discards_results_after_policy_change(tmp_path, monkeypatch, change):
    path, config = _postgres(tmp_path)
    manager = LiveDbManager(environ={POSTGRESQL_CONFIG_FILE_ENV: str(path)})
    engine = MagicMock()
    monkeypatch.setattr(manager, "_validated_postgres_engine", Mock(return_value=engine))

    def change_policy(*args, **kwargs):
        if change == "rotate":
            path.write_text(json.dumps({**config, "permission_policy_version": 2}))
        else:
            path.unlink()
        return {"schema": "public", "tables": [{"table_name": "old"}]}

    reader = Mock(side_effect=change_policy)
    monkeypatch.setattr(manager, "_reflect_schema", reader)
    result = MetadataService(live_manager=manager).list_tables("live:postgresql", tenant_id="tenant")
    reader.assert_called_once()
    engine.dispose.assert_called_once()
    assert result.data is None and not result.source_info.is_complete


@pytest.mark.parametrize("when", ["extract", "commit"])
def test_named_build_rechecks_before_write_and_before_commit(named, monkeypatch, when):
    _, store, record = named
    client = Mock()
    extract = metadata_builder.extract_metadata
    committed = []

    def read(config):
        result = extract(config)
        if when == "extract":
            store.invalidate_test(record)
        return result

    @contextmanager
    def transaction(*, validator, **kwargs):
        yield
        store.invalidate_test(record)
        tx = Mock()
        tx.run.return_value.data.return_value = [{"databases": 1, "tables": 1, "columns": 1}]
        validator(tx)
        committed.append(True)

    monkeypatch.setattr(metadata_builder, "extract_metadata", read)
    client.atomic_writes.side_effect = transaction
    with pytest.raises(DatabaseConfigError):
        metadata_builder.build_three_layer_graph(record, client, connection_store=store)
    assert not committed
    assert client.atomic_writes.called == (when == "commit")


@pytest.mark.parametrize("conflicts,columns", [(1, 1), (0, 0)])
def test_build_without_store_checks_ownership_and_counts_before_commit(named, conflicts, columns):
    _, _, record = named
    client, tx = Mock(), Mock()
    committed = []
    tx.run.return_value.data.return_value = [
        {"databases": 1, "tables": 1, "columns": columns, "conflicts": conflicts}
    ]

    @contextmanager
    def transaction(*, validator):
        yield
        validator(tx)
        committed.append(True)

    client.atomic_writes.side_effect = transaction
    with pytest.raises(LiveDbError):
        metadata_builder.build_three_layer_graph(record, client)
    assert not committed
    client.execute_query.assert_not_called()
