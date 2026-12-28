"""活体连接目录只读本地配置，版本用于批量核对会话的绑定状态。"""
import json
from unittest.mock import Mock

import pytest

from core.live_db import DatabaseConfigStore, LiveDbManager


def _config(key, dialect="mysql"):
    return {
        "id": key, "name": key, "dialect": dialect, "host": "private-host",
        "database": "private-db", "user": "private-user", "password": "private-password",
    }


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    store = DatabaseConfigStore(tmp_path / "connections.json")
    env = {"LIVE_DB_MYSQL_URL": "mysql+pymysql://private-user:private-password@private-host/private-db"}
    manager = LiveDbManager(environ=env, connection_store=store)
    create = Mock(side_effect=AssertionError("目录不应创建引擎"))
    monkeypatch.setattr("sqlalchemy.create_engine", create)
    yield manager, store, env
    create.assert_not_called()


def test_revision_catalog_reads_the_file_once_and_only_returns_safe_fields(catalog, tmp_path, monkeypatch):
    manager, store, env = catalog
    for i in range(6):
        store.save(_config(f"sales-{i}"), tested=True)
    path = tmp_path / "local.db"
    path.touch()
    store.save({"id": "local", "name": "local", "dialect": "sqlite", "database": str(path)}, tested=True)
    store.save(_config("untested"))
    store.save(_config("managed", "postgresql"), tested=True)
    env["LIVE_DB_POSTGRESQL_CONFIG_FILE"] = "/private/managed.json"
    legacy = manager.list_legacy_targets()
    assert type(legacy) is list
    assert len(legacy) == 8
    expected = [{**item, "target_revision": manager.target_revision(item["id"])} for item in legacy]
    read = Mock(wraps=store.list)
    monkeypatch.setattr(store, "list", read)
    result = manager.legacy_target_catalog()
    read.assert_called_once_with()
    targets = result.targets
    assert targets == expected
    assert result.named_catalog_available and not result.unverified_ids
    assert all(set(row) == {"id", "name", "dialect", "can_execute", "target_revision"} for row in targets)
    assert "private-" not in json.dumps(targets)
    assert str(path) not in json.dumps(targets)


def test_unreadable_named_catalog_keeps_the_server_and_recovers_next_render(catalog):
    manager, store, _ = catalog
    store.path.write_text("bad private-password")
    failed = manager.legacy_target_catalog()
    assert not failed.named_catalog_available
    assert [row["id"] for row in failed.targets] == ["live:mysql"]
    assert failed.targets[0]["target_revision"] == manager.target_revision("live:mysql")
    assert "private-" not in repr(failed)
    store.path.unlink()
    store.save(_config("sales"), tested=True)
    recovered = manager.legacy_target_catalog()
    assert recovered.named_catalog_available
    assert [row["id"] for row in recovered.targets] == ["live:mysql", "live:mysql:sales"]


@pytest.mark.parametrize("action", ["replace", "delete"])
def test_unreadable_version_only_affects_that_target(catalog, tmp_path, monkeypatch, action):
    manager, store, env = catalog
    env["LIVE_DB_HIVE_URL"] = "invalid private-password"
    env.update(LIVE_DB_ORACLE_HOST="private-host", LIVE_DB_ORACLE_PORT="invalid")
    path = tmp_path / "local.db"
    path.touch()
    store.save({"id": "local", "name": "local", "dialect": "sqlite", "database": str(path)}, tested=True)
    store.save(_config("sales"), tested=True)
    store.save(_config("untested"))
    # 刚读取通过测试的记录，SQLite 文件就被替换或移除。新文件未经测试。
    rows = store.list_tested()
    monkeypatch.setattr(store, "list_tested", lambda: rows)
    if action == "replace":
        new = tmp_path / "new.db"
        new.touch()
        new.replace(path)
    else:
        path.unlink()
    result = manager.legacy_target_catalog()
    assert result.named_catalog_available
    assert result.unverified_ids == {"live:sqlite:local", "live:hive", "live:oracle"}
    assert [row["id"] for row in result.targets] == ["live:mysql", "live:mysql:sales"]
    assert "private-" not in repr(result)
