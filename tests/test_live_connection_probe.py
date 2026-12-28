"""打开会话时只检查已绑定目标，不改变已保存的连接测试状态。"""
import sqlite3
from contextlib import closing
from threading import Event
from time import monotonic
from unittest.mock import MagicMock, Mock

import pytest
import sqlalchemy
from sqlalchemy.pool import NullPool

from core.live_db import DatabaseConfigStore, LiveDbError, LiveDbManager
from core.live_db.connections import create_server_probe_engine
from core.live_db.manager import LiveDbProbeBusy, LiveDbProbeTimeout, ProbeRequest
from core.live_db.probe_worker import run_driver
from core.utils.deadline import DeadlineRunner


@pytest.fixture
def live(tmp_path):
    store = DatabaseConfigStore(tmp_path / "connections.json")
    store.save({
        "id": "orders", "name": "订单", "dialect": "oracle", "host": "private.example",
        "database": "private_db", "user": "reader", "password": "private-password",
    }, tested=True)
    env = {"LIVE_DB_MYSQL_URL": "mysql+pymysql://reader:private-password@private.example/orders"}
    manager = LiveDbManager(environ=env, connection_store=store)
    yield manager, store, env
    manager.dispose()


@pytest.fixture
def local_driver(monkeypatch):
    """仅用于检查驱动内部调用，子进程和超时回收另做集成测试。"""
    monkeypatch.setattr("core.live_db.probe.run_isolated_probe", run_driver)


@pytest.fixture
def driver(monkeypatch, local_driver):
    engine = MagicMock()
    create = Mock(return_value=engine)
    monkeypatch.setattr(sqlalchemy, "create_engine", create)
    monkeypatch.setattr(LiveDbManager, "_check_driver", lambda *_: None)
    return create, engine, engine.connect.return_value.__enter__.return_value


@pytest.mark.parametrize("target, statement", [
    ("live:mysql", "SELECT 1"),
    ("live:oracle:orders", "SELECT 1 FROM DUAL"),
])
def test_only_probes_bound_connection_and_disposes_it(live, driver, target, statement, monkeypatch):
    manager, store, _ = live
    create, engine, conn = driver
    before = store.path.read_bytes()
    revision = manager.target_revision(target)
    listing = Mock(side_effect=AssertionError("不应扫描连接目录"))
    monkeypatch.setattr(store, "list_tested", listing)
    assert manager.check_target_connection(target, expected_revision=revision) is None
    listing.assert_not_called()
    create.assert_called_once()
    options = create.call_args.kwargs
    assert options["poolclass"] is NullPool and options["hide_parameters"]
    assert options["connect_args"]
    conn.execute.assert_called_once()
    assert str(conn.execute.call_args.args[0]) == statement
    engine.connect.return_value.__exit__.assert_called_once()
    engine.dispose.assert_called_once()
    assert not manager._engines
    assert store.path.read_bytes() == before


@pytest.mark.parametrize("kind", ["named", "server", "uri", "oracle_alias"])
def test_sqlite_probe_opens_only_the_original_file_read_only(live, tmp_path, monkeypatch, kind, local_driver):
    manager, store, env = live
    path = tmp_path / "订单 #1.db"
    with closing(sqlite3.connect(path)) as database:
        database.execute("CREATE TABLE orders(id INTEGER)")
    if kind == "named":
        target = "live:sqlite:local"
        store.save({"id": "local", "name": "本地", "dialect": "sqlite", "database": str(path)}, tested=True)
    elif kind == "oracle_alias":
        target = "live:oracle"
        env["LIVE_DB_ORACLE_URL"] = f"sqlite:///{path}"
    else:
        target = "live:mysql"
        env["LIVE_DB_MYSQL_URL"] = (f"sqlite:///{path.as_uri()}?uri=True&mode=rw" if kind == "uri"
                                    else f"sqlite:///{path}")
    revision = manager.target_revision(target)
    original = sqlalchemy.create_engine
    opened = []

    def create(url, **options):
        opened.append(url)
        return original(url, **options)

    monkeypatch.setattr(sqlalchemy, "create_engine", create)
    manager.check_target_connection(target, expected_revision=revision)
    assert len(opened) == 1 and opened[0].database == path.as_uri()
    assert opened[0].query["mode"] == "ro" and opened[0].query["uri"] == "true"
    path.unlink()
    with pytest.raises(LiveDbError) as error:
        manager.check_target_connection(target, expected_revision=revision)
    assert str(path) not in str(error.value)
    if kind != "named":
        # 即使调用方刚取得缺失文件的配置版本，也不允许驱动自动创建文件。
        with pytest.raises(LiveDbError):
            manager.check_target_connection(target, expected_revision=manager.target_revision(target))
    assert not path.exists()


def test_invalid_untested_or_stale_binding_never_opens_a_connection(live, driver):
    manager, store, env = live
    create, _, _ = driver
    old = manager.target_revision("live:mysql")
    env["LIVE_DB_MYSQL_URL"] += "_archive"
    store.invalidate_test(store.get("orders"))
    for target in ("live:mysql", "live:oracle:orders", "live:postgresql", "live:sqlite", "invalid"):
        with pytest.raises(LiveDbError):
            manager.check_target_connection(target, expected_revision=old)
    with pytest.raises(LiveDbError):
        manager.check_target_connection("live:mysql", expected_revision="")
    create.assert_not_called()


def test_background_probe_cannot_switch_a_pinned_target(live, driver):
    manager, _, _ = live
    create, _, _ = driver
    other = "live:oracle:orders"
    with manager.pin_target("live:mysql", manager.target_revision("live:mysql")):
        with pytest.raises(LiveDbError):
            manager.check_target_connection(other, expected_revision=manager.target_revision(other))
    create.assert_not_called()


@pytest.mark.parametrize("when", ["connect", "dispose"])
@pytest.mark.parametrize("change", ["retarget", "credentials", "retest"])
def test_probe_discards_a_changed_snapshot(live, driver, when, change):
    manager, store, env = live
    _, engine, conn = driver
    target = "live:oracle:orders" if change == "retest" else "live:mysql"
    revision = manager.target_revision(target)

    def update(*args):
        if change == "retest":
            store.mark_tested("orders")
        elif change == "credentials":
            env["LIVE_DB_MYSQL_URL"] = env["LIVE_DB_MYSQL_URL"].replace("private-password", "rotated")
        else:
            env["LIVE_DB_MYSQL_URL"] += "_archive"
        return conn

    if when == "connect":
        engine.connect.return_value.__enter__.side_effect = update
    else:
        engine.dispose.side_effect = update
    with pytest.raises(LiveDbError):
        manager.check_target_connection(target, expected_revision=revision)
    assert conn.execute.call_count == (0 if when == "connect" else 1)
    engine.dispose.assert_called_once()
    assert (manager.target_revision(target) == revision) == (change != "retarget")


@pytest.mark.parametrize("stage", ["create", "connect", "query", "dispose"])
def test_probe_sanitizes_all_failures_and_does_not_revoke_the_test(live, driver, stage, caplog):
    manager, store, _ = live
    create, engine, conn = driver
    target = "live:oracle:orders"
    before = store.path.read_bytes()
    actions = {"create": create, "connect": engine.connect, "query": conn.execute, "dispose": engine.dispose}
    actions[stage].side_effect = LiveDbError("private-password@private.example/private_db")
    with pytest.raises(LiveDbError) as error:
        manager.check_target_connection(target, expected_revision=manager.target_revision(target))
    assert type(error.value) is LiveDbError
    assert "private" not in str(error.value) + caplog.text
    assert error.value.__suppress_context__
    assert engine.dispose.call_count == (0 if stage == "create" else 1)
    assert store.path.read_bytes() == before


@pytest.mark.parametrize("stage", ["connect", "execute"])
def test_switch_during_driver_call_cancels_next_step_and_cleans_up(live, driver, stage):
    manager, _, _ = live
    _, engine, conn = driver
    target = "live:mysql"
    request = ProbeRequest(monotonic() + 2, manager.legacy_target_catalog().probe_keys[target])
    result = conn.execute.return_value

    def switch(*args):
        request.cancelled.set()
        return conn if stage == "connect" else result

    action = engine.connect.return_value.__enter__ if stage == "connect" else conn.execute
    action.side_effect = switch
    with request.activate(), pytest.raises(LiveDbProbeTimeout):
        manager.check_target_connection(target, expected_revision=manager.target_revision(target))
    assert conn.execute.call_count == (0 if stage == "connect" else 1)
    result.__enter__.return_value.fetchone.assert_not_called()
    conn.invalidate.assert_called_once()
    engine.dispose.assert_called_once()


@pytest.mark.parametrize("stage", ["connect", "execute", "fetch"])
def test_timed_out_probe_stops_the_next_operation_and_releases_resources(live, driver, monkeypatch, stage):
    manager, _, _ = live
    create, engine, conn = driver
    started, release, disposed = Event(), Event(), Event()
    result = conn.execute.return_value
    rows = result.__enter__.return_value

    def delay(*args):
        started.set()
        release.wait(3)
        return {"connect": conn, "execute": result, "fetch": (1,)}[stage]

    actions = {"connect": engine.connect.return_value.__enter__, "execute": conn.execute, "fetch": rows.fetchone}
    actions[stage].side_effect = delay
    engine.dispose.side_effect = disposed.set
    monkeypatch.setattr("core.live_db.manager._probe_calls", DeadlineRunner("test-probe", 1))
    monkeypatch.setattr("core.live_db.manager.PROBE_TIMEOUT_SECONDS", 0.15)
    revision = manager.target_revision("live:mysql")
    try:
        with pytest.raises(LiveDbProbeTimeout, match="超时"):
            manager.check_target_connection("live:mysql", expected_revision=revision)
        assert started.is_set()
        with pytest.raises(LiveDbProbeBusy, match="繁忙"):
            manager.check_target_connection("live:mysql", expected_revision=revision)
        create.assert_called_once()
    finally:
        release.set()
    assert disposed.wait(2)
    assert conn.execute.call_count == (0 if stage == "connect" else 1)
    assert rows.fetchone.call_count == (1 if stage == "fetch" else 0)
    assert result.__exit__.call_count == (0 if stage == "connect" else 1)
    conn.invalidate.assert_called_once()
    engine.connect.return_value.__exit__.assert_called_once()
    engine.dispose.assert_called_once()


@pytest.mark.parametrize("source", ["socket", "sqlalchemy", "dbapi", "pymysql"])
def test_driver_timeout_type_is_preserved_without_sensitive_details(live, driver, source, caplog):
    manager, _, _ = live
    _, engine, _ = driver
    error = TimeoutError("private-password")
    if source == "sqlalchemy":
        error = sqlalchemy.exc.TimeoutError("private-password")
    elif source == "dbapi":
        error = sqlalchemy.exc.OperationalError(None, None, error)
    elif source == "pymysql":
        from pymysql.err import OperationalError

        wrapped = OperationalError(2013, "private-password")
        wrapped.__context__ = error
        error = sqlalchemy.exc.OperationalError(None, None, wrapped)
    engine.connect.side_effect = error
    with pytest.raises(LiveDbProbeTimeout) as caught:
        manager.check_target_connection("live:mysql", expected_revision=manager.target_revision("live:mysql"))
    assert "private" not in str(caught.value) + caplog.text
    assert caught.value.__suppress_context__
    engine.dispose.assert_called_once()


def test_probe_caps_long_driver_timeouts_and_preserves_shorter_limits(live, driver):
    manager, _, env = live
    create, _, _ = driver
    env["LIVE_DB_MYSQL_URL"] += "?connect_timeout=120&read_timeout=1"
    manager.check_target_connection("live:mysql", expected_revision=manager.target_revision("live:mysql"))
    assert create.call_args.kwargs["connect_args"] == {"connect_timeout": 5, "write_timeout": 5}
    assert create.call_args.args[0].query["read_timeout"] == "1"


@pytest.mark.parametrize("configured, expected_ms", [(0, 0), (0.25, 250), (120, 2000)])
def test_sqlite_probe_caps_lock_wait_without_extending_it(tmp_path, configured, expected_ms):
    path = tmp_path / "locked.db"
    path.touch()
    engine = create_server_probe_engine(f"sqlite:///{path}?timeout={configured}", 2)
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == expected_ms
    finally:
        engine.dispose()


def test_sqlalchemy_pool_close_error_does_not_log_private_values(live, tmp_path, monkeypatch, caplog, local_driver):
    manager, _, env = live
    path = tmp_path / "private.db"
    path.touch()
    env["LIVE_DB_MYSQL_URL"] = f"sqlite:///{path}"
    create = sqlalchemy.create_engine

    def fail_close(connection):
        connection.close()
        raise RuntimeError("private-password")

    def engine_with_close_error(*args, **kwargs):
        engine = create(*args, **kwargs)
        engine.dialect.do_close = fail_close
        return engine

    monkeypatch.setattr(sqlalchemy, "create_engine", engine_with_close_error)
    manager.check_target_connection("live:mysql", expected_revision=manager.target_revision("live:mysql"))
    assert "连接池异常" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.parametrize("option", ["init_command", "newpassword"])
def test_opening_chat_cannot_trigger_login_side_effects(live, driver, option):
    manager, _, env = live
    create, _, _ = driver
    env["LIVE_DB_MYSQL_URL"] += f"?{option}=private-value"
    with pytest.raises(LiveDbError) as error:
        manager.check_target_connection("live:mysql", expected_revision=manager.target_revision("live:mysql"))
    assert "private" not in str(error.value)
    create.assert_not_called()


def test_catalog_probe_keys_are_private_per_manager_and_rotate_independently(live, driver, monkeypatch):
    manager, store, env = live
    create, _, _ = driver
    server, named = "live:mysql", "live:oracle:orders"
    make_key = Mock(wraps=manager._probe_key)
    monkeypatch.setattr(manager, "_probe_key", make_key)
    manager.list_legacy_targets()
    make_key.assert_not_called()
    initial = manager.legacy_target_catalog()
    keys = initial.probe_keys
    assert set(keys) == {server, named}
    assert manager.legacy_target_catalog().probe_keys == keys
    other = LiveDbManager(environ=env, connection_store=store).legacy_target_catalog()
    assert all(other.probe_keys[target] != keys[target] for target in keys)
    assert all(key not in repr(initial) for key in keys.values())
    assert all("probe_key" not in row for row in initial.targets)
    assert "private" not in repr(keys)
    assert store.get("orders")["tested_fingerprint"] not in repr(keys)
    env["LIVE_DB_MYSQL_URL"] = env["LIVE_DB_MYSQL_URL"].replace("private-password", "rotated")
    changed = manager.legacy_target_catalog()
    assert changed.targets == initial.targets
    assert changed.probe_keys[named] == keys[named] and changed.probe_keys[server] != keys[server]
    store.mark_tested("orders")
    retested = manager.legacy_target_catalog()
    assert retested.targets == initial.targets
    assert retested.probe_keys[named] != keys[named]
    assert retested.probe_keys[server] == changed.probe_keys[server]
    store.save({**store.get("orders"), "name": "新名称"})
    assert manager.legacy_target_catalog().probe_keys == retested.probe_keys
    create.assert_not_called()
