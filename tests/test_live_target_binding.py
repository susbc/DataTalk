"""同一活体连接标识改指后，旧上下文不能读取新库或执行旧 SQL。"""
import sqlite3
from contextlib import closing
from urllib.parse import urlencode
from unittest.mock import Mock

import pytest

from core.chain.sql_chain import SQLGenerationChain
from core.live_db import DatabaseConfigStore, LiveDbError, LiveDbManager
from core.sql.generator import SQLGenerator


def _database(path, name):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY)")
    return path


@pytest.fixture
def live(tmp_path):
    store = DatabaseConfigStore(tmp_path / "connections.json")
    old = _database(tmp_path / "orders.db", "orders")
    new = _database(tmp_path / "sales.db", "sales")
    env = {"LIVE_DB_MYSQL_URL": f"sqlite:///{old}"}
    manager = LiveDbManager(environ=env, connection_store=store)
    try:
        yield manager, store, old, new, env
    finally:
        manager.dispose()


def test_named_revision_is_stable_across_retest_rename_and_password_rotation(live):
    manager, store, _, _, _ = live
    target = "live:mysql:billing"
    row = store.save({
        "id": "billing", "name": "账单", "dialect": "mysql", "host": "host.test",
        "user": "reporter", "database": "sales", "password": "first",
    }, tested=True)
    revision = manager.target_revision(target)
    assert revision != row["tested_fingerprint"]
    store.mark_tested("billing")
    assert manager.target_revision(target) == revision
    store.save({**row, "name": "月度账单", "password": "second"}, tested=True)
    assert LiveDbManager(environ={}, connection_store=store).target_revision(target) == revision
    for key, value in (("host", "other.test"), ("port", 3307), ("user", "other"),
                       ("database", "other"), ("schema", "other")):
        store.save({**row, key: value}, tested=True)
        assert manager.target_revision(target) != revision


def test_server_revision_tracks_routes_without_storing_credentials(live):
    manager, _, _, _, env = live
    target = "live:opengauss"
    url = "postgresql://reader:first@host.test:5432/db?options=-c+search_path%3Dorders&token=secret"
    env["LIVE_DB_OPENGAUSS_URL"] = url
    revision = manager.target_revision(target)
    env["LIVE_DB_OPENGAUSS_URL"] = url.replace("first", "second").replace("secret", "changed")
    assert manager.target_revision(target) == revision
    for before, after in (("orders", "sales"), ("db?", "archive?"), ("reader", "other"),
                          ("host.test", "other.test"), ("5432", "5433"), ("token=", "service_name=")):
        env["LIVE_DB_OPENGAUSS_URL"] = url.replace(before, after)
        assert manager.target_revision(target) != revision


def test_pymysql_profile_uses_only_effective_route_and_rejects_changed_database(live, tmp_path, monkeypatch):
    from pymysql.connections import Connection
    from sqlalchemy.engine import make_url

    manager, _, _, _, env = live
    target = "live:mysql"
    profile = tmp_path / "mysql profile.cnf"
    url = "mysql+pymysql://reader@host.test?" + urlencode({"read_default_file": str(profile)})
    env["LIVE_DB_MYSQL_URL"] = url
    profile.write_text("[client]\ndatabase='orders'\npassword=first\n[other]\ndatabase=sales\n")
    revision = manager.target_revision(target)
    # URL 覆盖的字段、密码、其他组的内容均不应参与当前连接的寻址。
    profile.write_text('[client]\ndatabase="orders"\npassword=second\nuser=other\nhost=other.test\n'
                       '[other]\ndatabase=archive\n')
    assert manager.target_revision(target) == revision
    env["LIVE_DB_MYSQL_URL"] = url + "&read_default_group=other"
    assert manager.target_revision(target) != revision
    env["LIVE_DB_MYSQL_URL"] = url
    profile.write_text("[client]\ndatabase=sales\npassword=second\n")
    # 使用真实驱动的延迟连接模式，仅核对它从本地文件解析出的数据库名。
    parsed = make_url(url)
    args, kwargs = parsed.get_dialect()().create_connect_args(parsed)
    assert Connection(*args, **kwargs, defer_connect=True).db == "sales"
    current = manager.target_revision(target)
    assert current != revision
    assert manager.legacy_target_catalog().targets[0]["target_revision"] == current
    checkout = Mock()
    monkeypatch.setattr(manager, "_engine_and_config", checkout)
    with pytest.raises(LiveDbError):
        manager.execute("mysql", "SELECT 1", 1, expected_revision=revision)
    checkout.assert_not_called()


def test_pymysql_profile_selection_is_part_of_the_target(live, tmp_path):
    manager, _, _, _, env = live
    first, second = tmp_path / "one.cnf", tmp_path / "two.cnf"
    for profile in (first, second):
        profile.write_text("[one]\ndatabase=orders\n[two]\ndatabase=orders\n")
    versions = set()
    for path, group in ((first, "one"), (first, "two"), (second, "one")):
        env["LIVE_DB_MYSQL_URL"] = "mysql+pymysql://reader@host.test?" + urlencode({
            "read_default_file": str(path), "read_default_group": group,
        })
        versions.add(manager.target_revision("live:mysql"))
    assert len(versions) == 3


def test_unreadable_mysql_profile_does_not_expose_file_contents(live, tmp_path):
    manager, _, _, _, env = live
    profile = tmp_path / "broken.cnf"
    profile.write_text("password=private-credential\n")
    env["LIVE_DB_MYSQL_URL"] = "mysql+pymysql://reader@host.test?" + urlencode({
        "read_default_file": str(profile),
    })
    with pytest.raises(LiveDbError) as error:
        manager.target_revision("live:mysql")
    assert "private-credential" not in str(error.value)
    assert error.value.__suppress_context__
    catalog = manager.legacy_target_catalog()
    assert catalog.unverified_ids == {"live:mysql"} and not catalog.targets


def test_named_read_rejects_retargeting_and_pins_do_not_leak(live):
    manager, store, old, new, _ = live
    row = store.save({
        "id": "local", "name": "本地", "dialect": "sqlite", "database": str(old),
    }, tested=True)
    target = "live:sqlite:local"
    revision = manager.target_revision(target)
    with pytest.raises(LiveDbError):
        with manager.pin_target(target, revision):
            assert manager.get_target_schema(target)["tables"][0]["table_name"] == "orders"
            with pytest.raises(LiveDbError):
                manager.get_target_schema("live:mysql")
            store.save({**row, "database": str(new)}, tested=True)
            with pytest.raises(LiveDbError):
                manager.get_target_schema(target)
            # 即使下层处理了异常，请求结束前仍会拒绝返回旧结果。
    with pytest.raises(LiveDbError):
        manager.get_target_schema(target, expected_revision=revision)
    assert manager.get_target_schema(target)["tables"][0]["table_name"] == "sales"


def test_retesting_another_sqlite_file_does_not_restore_the_old_binding(live):
    manager, store, old, new, _ = live
    target = "live:sqlite:local"
    store.save({"id": "local", "name": "本地", "dialect": "sqlite", "database": str(old)}, tested=True)
    revision = manager.target_revision(target)
    new.replace(old)
    with pytest.raises(LiveDbError):
        manager.target_revision(target)
    store.mark_tested("local")
    assert manager.target_revision(target) != revision
    with pytest.raises(LiveDbError):
        manager.get_target_schema(target, expected_revision=revision)


def test_server_pool_tracks_file_replacement_even_at_the_same_url(live):
    manager, _, old, new, _ = live
    revision = manager.target_revision("live:mysql")
    original = manager.get_target_schema("live:mysql", expected_revision=revision)
    assert original["tables"][0]["table_name"] == "orders"
    with closing(sqlite3.connect(old)) as conn:
        conn.execute("INSERT INTO orders VALUES (1)")
        conn.commit()
    assert manager.target_revision("live:mysql") == revision
    new.replace(old)
    with pytest.raises(LiveDbError):
        manager.execute("mysql", "SELECT 1", 1, expected_revision=revision)
    current = manager.target_revision("live:mysql")
    assert current != revision
    replacement = manager.get_target_schema("live:mysql", expected_revision=current)
    assert replacement["tables"][0]["table_name"] == "sales"


@pytest.mark.parametrize("flag", ["true", "True", "1", "YES", "on"])
def test_sqlite_uri_uses_the_drivers_file_identity_and_blocks_stale_execution(live, flag):
    manager, _, old, new, env = live
    path = old.rename(old.with_name("测试 #1.db"))
    env["LIVE_DB_MYSQL_URL"] = f"sqlite:///{path.as_uri()}?mode=ro&uri={flag}"
    revision = manager.target_revision("live:mysql")
    new.replace(path)
    with pytest.raises(LiveDbError):
        manager.execute("mysql", "SELECT 1", 1, expected_revision=revision)
    assert not manager._engines
    current = manager.target_revision("live:mysql")
    assert current != revision
    assert manager.legacy_target_catalog().targets[0]["target_revision"] == current
    rows, _ = manager.execute("mysql", "SELECT COUNT(*) AS n FROM sales", 1, expected_revision=current)
    assert rows == [{"n": 0}]


def test_sqlite_memory_uri_does_not_reuse_a_disk_database_revision(live):
    manager, _, old, new, env = live
    url = f"sqlite:///{old.as_uri()}?uri=true&mode="
    env["LIVE_DB_MYSQL_URL"] = url + "ro"
    disk = manager.target_revision("live:mysql")
    env["LIVE_DB_MYSQL_URL"] = url + "memory"
    memory = manager.target_revision("live:mysql")
    assert memory != disk
    new.replace(old)
    assert manager.target_revision("live:mysql") == memory
    with pytest.raises(LiveDbError):
        manager.execute("mysql", "SELECT 1", 1, expected_revision=disk)


@pytest.mark.parametrize("change", ["before", "after", "unchanged"])
def test_generator_rechecks_live_target_at_checkout(live, monkeypatch, change):
    manager, _, _, new, env = live
    target = "live:mysql"
    revision = manager.target_revision(target)
    generator = SQLGenerator(None, None, SQLGenerationChain(None), live_manager=manager)
    connect = Mock(wraps=manager._engine_and_config)
    monkeypatch.setattr(manager, "_engine_and_config", connect)

    def reserve():
        if change == "after":
            env["LIVE_DB_MYSQL_URL"] = f"sqlite:///{new}"
        return True

    if change == "before":
        env["LIVE_DB_MYSQL_URL"] = f"sqlite:///{new}"
    before = Mock(side_effect=reserve)
    result = generator.execute_sql(
        "SELECT 1", execution_target=target, expected_database_id=target,
        expected_target_revision=revision, before_execute=before,
    )
    assert before.call_count == int(change != "before")
    assert result["status"] == ("success" if change == "unchanged" else "error")
    assert connect.call_count == int(change == "unchanged")


def test_pinned_target_applies_to_deadline_worker_and_rejects_another_dialect(live):
    manager, _, _, new, env = live
    env["LIVE_DB_HIVE_URL"] = f"sqlite:///{new}"
    with manager.pin_target("live:mysql", manager.target_revision("live:mysql")):
        with pytest.raises(LiveDbError):
            manager.execute("hive", "SELECT 1", 1, timeout_ms=1000)
        assert manager.execute("mysql", "SELECT 1 AS ok", 1, timeout_ms=1000) == ([{"ok": 1}], False)


def test_retarget_between_pin_and_checkout_does_not_open_the_new_database(live, monkeypatch):
    manager, _, _, new, env = live
    revision = manager.target_revision("live:mysql")
    checkout = manager._engine_and_config

    def change_then_checkout(dialect):
        env["LIVE_DB_MYSQL_URL"] = f"sqlite:///{new}"
        return checkout(dialect)

    create = Mock()
    monkeypatch.setattr(manager, "_engine_and_config", change_then_checkout)
    monkeypatch.setattr("sqlalchemy.create_engine", create)
    with pytest.raises(LiveDbError):
        manager.execute("mysql", "SELECT 1", 1, timeout_ms=1000, expected_revision=revision)
    create.assert_not_called()
