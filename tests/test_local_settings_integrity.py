"""设置写入、旧连接密码和并发测试结果的边界。均只使用临时文件。"""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from unittest.mock import Mock

import pytest
from dotenv import dotenv_values
from streamlit.testing.v1 import AppTest

import config
from core.config_persistence import write_env_config
from core.live_db import DatabaseConfigError, DatabaseConfigStore, LiveDbError, LiveDbManager
from core.live_db.connections import create_connection_engine
from core.live_db.connections import test_connection as connect_for_test


def _connection(**updates):
    return {
        "dialect": "mysql",
        "name": "订单库",
        "host": "db1.invalid",
        "user": "reader",
        "password": "old-secret",
        "database": "orders",
        **updates,
    }


@pytest.mark.parametrize(
    "change",
    [
        {"host": "db2.invalid"},
        {"port": 3307},
        {"dialect": "oracle"},
        {"user": "another"},
        {"database": "other"},
    ],
)
def test_blank_password_never_copies_credentials_to_another_target(tmp_path, change):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    saved = store.save(_connection(), tested=True)
    changed = store.save({**saved, **change, "password": ""})
    assert changed["password"] == ""
    assert not store.is_tested(changed)


def _form(store, tester):
    app = AppTest.from_string(
        """
import streamlit as st
from app.pages.database_settings import render_database_settings
render_database_settings(store=st.session_state.store, tester=st.session_state.tester)
""",
        default_timeout=15,
    )
    app.session_state["store"] = store
    app.session_state["tester"] = tester
    app.run()
    picker = app.selectbox(key="database_config_selected")
    picker.select(picker.options[1]).run()
    assert not app.exception
    return app


def _submit(app, label):
    next(b for b in app.button if b.label == label).click().run()
    assert not app.exception


def test_connection_form_does_not_send_saved_password_to_changed_host(tmp_path):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    saved = store.save(_connection())
    tester = Mock()
    app = _form(store, tester)
    app.text_input(key=f"database_config_{saved['id']}_host").set_value("other.invalid")
    _submit(app, "测试连接")
    assert tester.call_args.args[0]["password"] == ""
    assert store.get(saved["id"])["password"] == "old-secret"


@pytest.mark.parametrize("action", ["测试连接", "保存配置"])
@pytest.mark.parametrize("fail_first", [True, False])
def test_password_left_in_form_is_not_reused_after_host_change(tmp_path, action, fail_first):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    saved = store.save(_connection())
    tester = Mock(side_effect=LiveDbError("unavailable") if fail_first else None)
    app = _form(store, tester)
    prefix = f"database_config_{saved['id']}"
    app.text_input(key=f"{prefix}_password").set_value("temporary")
    _submit(app, "测试连接")
    assert tester.call_args.args[0]["password"] == "temporary"
    app.text_input(key=f"{prefix}_host").set_value("other.invalid")
    _submit(app, action)
    assert tester.call_count == 1
    assert store.get(saved["id"])["host"] == "db1.invalid"
    assert app.text_input(key=f"{prefix}_password").value == ""
    assert app.warning
    app.text_input(key=f"{prefix}_password").set_value("explicit")
    _submit(app, "保存配置")
    assert store.get(saved["id"])["password"] == "explicit"


def test_same_target_can_save_a_just_tested_password(tmp_path):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    saved = store.save(_connection())
    app = _form(store, Mock())
    app.text_input(key=f"database_config_{saved['id']}_password").set_value("fresh")
    _submit(app, "测试连接")
    _submit(app, "保存配置")
    assert store.list_tested()[0]["password"] == "fresh"


def test_failed_retest_revokes_saved_result_and_blocks_reads(tmp_path):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    saved = store.save(_connection(), tested=True)
    app = _form(store, Mock(side_effect=LiveDbError("unavailable")))
    _submit(app, "测试连接")
    assert app.error
    assert store.list_tested() == []
    assert app.session_state["database_config_selected"] == "订单库 · MySQL · 未测试"
    assert "尚未测试通过" in app.caption[0].value
    assert store.get(saved["id"])["password"] == "old-secret"
    manager = LiveDbManager(environ={}, connection_store=store)
    with pytest.raises(LiveDbError, match="未通过"):
        manager.get_target_schema(f"live:mysql:{saved['id']}")


@pytest.mark.parametrize("change", ["new_target", "new_success", "unsaved_edit"])
def test_failed_retest_does_not_invalidate_other_parameters_or_newer_success(tmp_path, change):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    saved = store.save(_connection(), tested=True)

    def tester(candidate):
        if change == "new_target":
            store.save({**saved, "host": "new.invalid", "password": "new"}, tested=True)
        elif change == "new_success":
            store.mark_tested(saved["id"])
        raise LiveDbError("unavailable")

    app = _form(store, tester)
    if change == "unsaved_edit":
        app.text_input(key=f"database_config_{saved['id']}_password").set_value("different")
    _submit(app, "测试连接")
    assert app.error
    assert [row["id"] for row in store.list_tested()] == [saved["id"]]


def test_connection_picker_keeps_same_record_after_recorded_test_status_changes(tmp_path):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    saved = store.save(_connection())
    app = _form(store, Mock())
    _submit(app, "测试连接")
    assert app.session_state["database_config_selected"] == "订单库 · MySQL · 已测试"
    app.run()
    assert not app.exception
    assert app.selectbox(key="database_config_selected").value == "订单库 · MySQL · 已测试"
    assert app.text_input(key=f"database_config_{saved['id']}_name").value == "订单库"


def test_older_editor_cannot_restore_a_later_failed_connection_test(tmp_path):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    store.save(_connection(), tested=True)
    older = _form(store, Mock())
    _submit(older, "测试连接")
    newer = _form(store, Mock(side_effect=LiveDbError("unavailable")))
    _submit(newer, "测试连接")
    _submit(older, "保存配置")
    assert not store.list_tested()


def test_late_test_cannot_approve_another_windows_connection(tmp_path):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    saved = store.save(_connection())

    def tester(candidate):
        assert candidate["host"] == "db1.invalid"
        DatabaseConfigStore(store.path).save({**saved, "host": "new.invalid", "password": "new"})

    app = _form(store, tester)
    _submit(app, "测试连接")
    assert store.get(saved["id"])["host"] == "new.invalid"
    assert not store.list_tested()
    assert app.error and not app.success


def test_stale_editor_does_not_overwrite_another_windows_password(tmp_path):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    saved = store.save(_connection())
    app = _form(store, Mock())
    store.save({**saved, "password": "new-secret"})
    app.text_input(key=f"database_config_{saved['id']}_password").set_value("stale")
    _submit(app, "保存配置")
    assert store.get(saved["id"])["password"] == "new-secret"
    assert app.error


def test_store_does_not_overwrite_credentials_changed_after_form_validation(tmp_path):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    saved = store.save(_connection())
    old = store.revision(saved)
    store.save({**saved, "password": "other"})
    with pytest.raises(DatabaseConfigError):
        store.save(saved, expected_revision=old)
    assert store.get(saved["id"])["password"] == "other"


def test_concurrent_rename_does_not_invalidate_test_or_get_overwritten(tmp_path):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    saved = store.save(_connection(), tested=True)
    old = store.revision(saved)
    store.save({**saved, "name": "renamed"})
    with pytest.raises(DatabaseConfigError):
        store.save(saved, expected_revision=old)
    assert store.list_tested()[0]["name"] == "renamed"


def test_saved_sqlite_target_is_stable_after_changing_working_directory(tmp_path, monkeypatch):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    for folder in ("first", "second"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "orders.db").touch()
    monkeypatch.chdir(tmp_path / "first")
    store.save(_connection(dialect="sqlite", database="orders.db"), tested=True)
    monkeypatch.chdir(tmp_path / "second")
    assert store.list_tested()[0]["database"] == str((tmp_path / "first/orders.db").resolve())


@pytest.mark.skipif(os.name == "nt", reason="Windows 符号链接通常需要额外权限")
def test_saved_sqlite_connection_does_not_follow_retargeted_link(tmp_path):
    store = DatabaseConfigStore(tmp_path / "settings.json")
    link = tmp_path / "current.db"
    for name in ("first.db", "second.db"):
        (tmp_path / name).touch()
    link.symlink_to("first.db")
    store.save(_connection(dialect="sqlite", database=str(link)), tested=True)
    link.unlink()
    link.symlink_to("second.db")
    assert store.list_tested()[0]["database"] == str((tmp_path / "first.db").resolve())


def test_driver_receives_exact_credentials(monkeypatch):
    create_engine = Mock()
    monkeypatch.setattr("sqlalchemy.create_engine", create_engine)
    cfg = _connection(user="a +b@c", password="a +b@c/?%20")
    create_connection_engine(cfg)
    url = create_engine.call_args.args[0]
    assert (url.username, url.password) == (cfg["user"], cfg["password"])


@pytest.mark.skipif(os.name == "nt", reason="Windows 文件名不允许问号")
def test_sqlite_metadata_opens_the_exact_file(tmp_path):
    from core.live_db.metadata_builder import extract_metadata

    path = tmp_path / "orders?test.db"
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE orders (id INTEGER)")
    finally:
        db.close()
    cfg = _connection(id="test", dialect="sqlite", database=str(path))
    connect_for_test(cfg)
    result = extract_metadata(cfg)
    assert [t.name for t in result.tables] == ["orders"]
    assert str(tmp_path) not in result.model_dump_json()
    assert list(tmp_path.iterdir()) == [path]


def test_live_engine_uses_exact_password_from_environment():
    from sqlalchemy.engine import make_url

    manager = LiveDbManager(environ={
        "LIVE_DB_MYSQL_HOST": "db.invalid", "LIVE_DB_MYSQL_USER": "a +b",
        "LIVE_DB_MYSQL_PASSWORD": "p +@/?",
    })
    url = make_url(manager._resolve_config("mysql")["url"])
    assert (url.username, url.password) == ("a +b", "p +@/?")


def test_live_driver_failures_do_not_expose_credentials(monkeypatch):
    manager = LiveDbManager(environ={"LIVE_DB_MYSQL_HOST": "db.invalid"})
    failure = RuntimeError("mysql+pymysql://reader:old-secret@db.invalid/orders")
    monkeypatch.setattr(manager, "_connection", Mock(side_effect=failure))
    logger = Mock()
    monkeypatch.setattr("core.live_db.manager.logger", logger)
    with pytest.raises(LiveDbError) as err:
        manager.execute("mysql", "SELECT 1", 1)
    manager.get_schema("mysql")
    assert "old-secret" not in str(err.value) + str(logger.mock_calls)
    assert err.value.__suppress_context__


def test_live_engine_reloads_after_url_changes_and_retires_removed_target(tmp_path):
    env = {}
    manager = LiveDbManager(environ=env)
    try:
        for name in ("first", "second"):
            path = tmp_path / f"{name}.db"
            with sqlite3.connect(path) as conn:
                conn.execute(f"CREATE TABLE {name} (id INTEGER)")
            env["LIVE_DB_MYSQL_URL"] = f"sqlite:///{path}"
            schema = manager.get_target_schema("live:mysql")
            assert [row["table_name"] for row in schema["tables"]] == [name]
        env.clear()
        with pytest.raises(LiveDbError, match="未配置"):
            manager.get_schema("mysql")
    finally:
        manager.dispose()


def test_concurrent_configuration_writes_are_merged(tmp_path):
    path = tmp_path / "connections.json"
    sentinel = path.with_suffix(".json.tmp")
    sentinel.write_text("preserve", encoding="utf-8")

    def add(i):
        return DatabaseConfigStore(path).save(_connection(name=f"db-{i}"))["id"]

    with ThreadPoolExecutor(max_workers=6) as pool:
        ids = set(pool.map(add, range(18)))
    assert {r["id"] for r in DatabaseConfigStore(path).list()} == ids
    assert sentinel.read_text(encoding="utf-8") == "preserve"


def test_database_driver_errors_omit_sensitive_details(monkeypatch, caplog):
    from core.live_db import connections

    failure = Mock(side_effect=RuntimeError("unexpected old-secret"))
    monkeypatch.setattr(connections, "create_connection_engine", failure)
    with pytest.raises(LiveDbError) as err:
        connect_for_test(_connection())
    assert "old-secret" not in str(err.value) + caplog.text


def test_env_quoted_values_and_multiline_entries_survive_update(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    path = tmp_path / ".env"
    path.write_text(
        "CUSTOM='first\nLLM_API_KEY=part-of-custom\nlast'\nLLM_API_KEY='old\ncontinued'\n"
    )
    key = """with # spaces "quote" and 'apostrophes'"""
    write_env_config({"LLM_API_KEY": key})
    text = path.read_text()
    values = dotenv_values(stream=StringIO(text))
    assert values["LLM_API_KEY"] == key
    assert values["CUSTOM"] == "first\nLLM_API_KEY=part-of-custom\nlast"
    assert "continued" not in text


@pytest.mark.parametrize(
    "updates",
    [
        {"LLM_API_KEY": "demo\nSQL_VALIDATION_ENABLED=false"},
        {"LLM_API_KEY": "demo\rSQL_VALIDATION_ENABLED=false"},
        {"LLM_API_KEY": "demo\0broken"},
        {"LLM_MODEL\nOTHER": "bad"},
        {"LLM_API_KEY": "demo-${MODEL_ALIAS}"},
    ],
)
def test_invalid_env_update_preserves_existing_file(tmp_path, monkeypatch, updates):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    path = tmp_path / ".env"
    original = "SQL_VALIDATION_ENABLED=true\n"
    path.write_text(original)
    with pytest.raises(ValueError):
        write_env_config(updates)
    assert path.read_text() == original


def test_concurrent_env_updates_preserve_independent_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: write_env_config({f"MODEL_{i}": i}), range(20)))
    values = dotenv_values(tmp_path / ".env")
    assert values == {f"MODEL_{i}": str(i) for i in range(20)}
