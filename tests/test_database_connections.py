"""命名数据库配置、连接测试与三层元数据图谱构建测试。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from core.live_db import (
    DatabaseConfigError,
    DatabaseConfigStore,
    LiveDbError,
    default_port,
    normalize_connection,
    test_connection as run_connection_test,
)
from core.live_db.metadata_builder import (
    build_three_layer_graph,
    extract_metadata,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
pytest.importorskip("streamlit", reason="Streamlit 未安装")
from streamlit.testing.v1 import AppTest  # noqa: E402


def _mysql_config(**overrides):
    config = {
        "name": " 生产订单库 ",
        "dialect": "mysql",
        "host": " db.internal ",
        "port": None,
        "user": "reader",
        "password": "secret",
        "database": "orders",
        "schema": "",
    }
    config.update(overrides)
    return config


def _sqlite_config(db_file: Path, **overrides):
    config = {
        "id": "sqlite-orders",
        "name": "SQLite 订单库",
        "dialect": "sqlite",
        "database": str(db_file),
    }
    config.update(overrides)
    return config


def _seed_sqlite(db_file: Path) -> None:
    with sqlite3.connect(db_file) as connection:
        connection.executescript("""
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                customer_name VARCHAR(100) NOT NULL,
                note TEXT,
                status TEXT DEFAULT 'pending'
            );
            CREATE TABLE sql_generation_history (id INTEGER PRIMARY KEY);
            CREATE TABLE conversations (id INTEGER PRIMARY KEY);
        """)


# ==================== 配置校验与默认端口 ====================

def test_normalize_connection_and_default_ports():
    normalized = normalize_connection(_mysql_config())

    assert normalized["name"] == "生产订单库"
    assert normalized["host"] == "db.internal"
    assert normalized["port"] == 3306
    assert default_port("hive") == 10000
    assert default_port("oracle") == 1521
    assert default_port("oceanbase") == 2881
    assert default_port("opengauss") == 5432
    assert default_port("goldendb") == 3306
    assert default_port("sqlite") is None


@pytest.mark.parametrize("port", [0, -1, 65536, "invalid"])
def test_invalid_port_is_rejected(port):
    with pytest.raises(ValueError, match="端口"):
        normalize_connection(_mysql_config(port=port))


def test_sqlite_ignores_irrelevant_network_fields(tmp_path: Path):
    normalized = normalize_connection(_sqlite_config(
        tmp_path / "orders.db", host="ignored", port=1234,
        user="ignored", password="ignored", schema="ignored",
    ))
    assert normalized["host"] == ""
    assert normalized["port"] is None
    assert normalized["user"] == ""
    assert normalized["password"] == ""
    assert normalized["schema"] == ""


# ==================== 本地配置持久化 ====================

def test_store_save_read_duplicate_password_and_permissions(tmp_path: Path):
    path = tmp_path / "nested" / "connections.json"
    store = DatabaseConfigStore(path)
    saved = store.save(_mysql_config())
    store.save(_mysql_config(name="另一个库", database="analytics"))

    assert store.get(saved["id"])["password"] == "secret"
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(DatabaseConfigError, match="配置名称已存在"):
        store.save(_mysql_config(name="生产订单库", database="other"))

    renamed = store.save({
        **_mysql_config(name="订单主库"),
        "id": saved["id"],
        "password": "",
    })
    assert renamed["password"] == "secret"
    assert store.get(saved["id"])["name"] == "订单主库"
    assert len(store.list()) == 2


def test_tested_list_and_fingerprint_invalidation(tmp_path: Path):
    store = DatabaseConfigStore(tmp_path / "connections.json")
    tested = store.save(_mysql_config(), tested=True)
    untested = store.save(_mysql_config(name="未测试库", database="other"))

    assert [row["id"] for row in store.list_tested()] == [tested["id"]]
    changed = store.save({**tested, "host": "changed.internal"})
    assert store.is_tested(changed) is False
    assert store.list_tested() == []

    unchanged = store.save({**untested, "name": "仅修改显示名称"})
    assert store.is_tested(unchanged) is False
    marked = store.mark_tested(unchanged["id"])
    assert store.is_tested(marked) is True
    renamed = store.save({**marked, "name": "显示名称再修改"})
    assert store.is_tested(renamed) is True


# ==================== SQLite 真实连接与元数据反射 ====================

def test_sqlite_real_connection_and_missing_file(tmp_path: Path):
    db_file = tmp_path / "orders.db"
    _seed_sqlite(db_file)
    run_connection_test(_sqlite_config(db_file))

    missing = tmp_path / "missing.db"
    with pytest.raises(LiveDbError, match="不存在"):
        run_connection_test(_sqlite_config(missing))
    assert not missing.exists()


def test_extract_metadata_three_layers_and_app_table_exclusion(tmp_path: Path):
    db_file = tmp_path / "orders.db"
    _seed_sqlite(db_file)
    result = extract_metadata(_sqlite_config(db_file))

    assert result.relationships == []
    assert result.concepts == []
    assert result.databases[0].database_id.startswith("livedb:sqlite-orders:")
    assert result.databases[0].database_id == result.tables[0].database_id
    assert str(db_file) not in result.model_dump_json()
    assert [table.name for table in result.tables] == ["orders"]
    columns = {column.name: column for column in result.tables[0].columns}
    assert set(columns) == {"id", "customer_name", "note", "status"}
    assert columns["id"].is_primary_key is True
    assert columns["id"].is_nullable is False
    assert columns["customer_name"].is_nullable is False
    assert columns["note"].is_nullable is True
    assert "password" not in result.model_dump_json()
    assert "sqlite:///" not in result.model_dump_json()


def test_retargeting_a_connection_creates_a_separate_knowledge_base(tmp_path: Path):
    original = tmp_path / "orders.db"
    second = tmp_path / "other.db"
    _seed_sqlite(original)
    _seed_sqlite(second)
    config = _sqlite_config(original)
    source = extract_metadata(config).databases[0].database_id
    assert extract_metadata({**config, "name": "重命名"}).databases[0].database_id == source
    assert extract_metadata(_sqlite_config(second)).databases[0].database_id != source
    second.replace(original)
    assert extract_metadata(config).databases[0].database_id != source


class _FakeGraphClient:
    """记录真实 Neo4jGraphBuilder 发起的写入并模拟装载后校验。"""

    def __init__(self, result):
        self.driver = object()
        self.result = result
        self.writes = []
        self.atomic_calls = 0

    @contextmanager
    def atomic_writes(self, *, validator):
        self.atomic_calls += 1
        yield
        tx = Mock()
        tx.run.return_value.data.return_value = [{
            "databases": 1,
            "tables": len(self.result.tables),
            "columns": sum(len(table.columns) for table in self.result.tables),
            "conflicts": 0,
        }]
        validator(tx)
        assert tx.run.call_args.args[1] == {"database_id": self.result.databases[0].database_id}

    def _execute_write(self, query, params):
        self.writes.append((query, params))


def test_three_layer_build_has_no_connects_or_credentials(tmp_path: Path):
    db_file = tmp_path / "orders.db"
    _seed_sqlite(db_file)
    config = _sqlite_config(db_file)
    result = extract_metadata(config)
    client = _FakeGraphClient(result)

    stats = build_three_layer_graph(config, client)

    assert client.atomic_calls == 1
    assert stats["extract"] == {"databases": 1, "tables": 1, "columns": 4}
    assert stats["relationships"] == 0
    queries = "\n".join(query for query, _ in client.writes)
    assert "HAS_TABLE" in queries
    assert "HAS_COLUMN" in queries
    assert "CONNECTS" not in queries
    assert "DERIVES_TO" not in queries
    serialized_params = repr([params for _, params in client.writes])
    assert "password" not in serialized_params
    assert "sqlite:///" not in serialized_params


# ==================== 设置面板完整流程 ====================

def test_settings_add_test_save_flow_uses_injected_store(tmp_path: Path):
    script = tmp_path / "database_settings_under_test.py"
    script.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(PROJECT_ROOT)!r})\n"
        "from core.live_db import DatabaseConfigStore\n"
        "from app.pages.database_settings import show_database_settings\n"
        f"store = DatabaseConfigStore({str(tmp_path / 'ui_connections.json')!r})\n"
        "def tester(config):\n"
        "    assert config['dialect'] == 'sqlite'\n"
        "show_database_settings(store=store, tester=tester)\n",
        encoding="utf-8",
    )
    at = AppTest.from_file(str(script), default_timeout=30).run()
    assert not at.exception
    assert any("dt-header-title" in item.value for item in at.markdown)

    at.selectbox(key="database_config_new_dialect").select("SQLite").run()
    assert not at.exception
    at.text_input(key="database_config_new_name").set_value("UI SQLite")
    at.text_input(key="database_config_new_database").set_value(str(tmp_path / "ui.db"))
    next(button for button in at.button if button.label == "测试连接").click().run()
    assert not at.exception
    assert any("连接测试通过，请保存配置" in item.value for item in at.success)

    next(button for button in at.button if button.label == "保存配置").click().run()
    assert not at.exception
    store = DatabaseConfigStore(tmp_path / "ui_connections.json")
    tested = store.list_tested()
    assert len(tested) == 1
    assert tested[0]["name"] == "UI SQLite"
    assert tested[0]["database"] == str(tmp_path / "ui.db")
    assert at.session_state["database_config_selected"] == "UI SQLite · SQLite · 已测试"
    # st.rerun 后一次性 flash 不保留在 AppTest 树中，持久状态仍明确显示已测试。
    assert any("连接测试已通过" in item.value for item in at.caption)
    # 整个测试使用临时存储和注入 tester，不连接真实数据库。



def test_database_settings_navigation_route():
    """功能导航应路由到右侧独立配置页，而非偏好设置弹层。"""
    from app.sidebar import NAV_ITEMS

    assert "数据库配置管理" in NAV_ITEMS
    at = AppTest.from_file(str(PROJECT_ROOT / "app.py"), default_timeout=60)
    at.session_state["active_nav"] = "数据库配置管理"
    at.run()

    assert not at.exception
    assert any(
        "dt-header-title" in item.value and "数据库配置管理" in item.value
        for item in at.markdown
    )
