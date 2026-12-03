"""活体数据库（live_db）单元测试。

用文件型 SQLite URL 冒充活体库目标，验证 LiveDbManager 的执行/截断/
Schema 反射/错误提示路径；方言映射与 execute_sql 路由走 SQLGenerator
的真实方法但 stub 掉 LLM/检索依赖。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.live_db import (
    LIVE_DB_DIALECTS,
    LiveDbError,
    LiveDbManager,
    LiveDbSpec,
    is_live_dialect,
)


@pytest.fixture()
def seeded_sqlite(tmp_path: Path) -> str:
    """建一个带数据的文件型 SQLite，返回 URL。"""
    db_file = tmp_path / "live_stub.db"
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany(
        "INSERT INTO users (id, name) VALUES (?, ?)",
        [(i, f"用户{i}") for i in range(1, 6)],
    )
    conn.commit()
    conn.close()
    return f"sqlite:///{db_file}"


# ==================== 注册表 ====================

def test_registry_covers_live_dialects():
    assert set(LIVE_DB_DIALECTS) == {
        "mysql", "hive", "oracle", "postgresql", "oceanbase", "opengauss", "goldendb",
    }


def test_registry_parse_dialect_mapping():
    """品牌方言映射到协议母方言（解析器只认母方言）。"""
    assert LIVE_DB_DIALECTS["oceanbase"].parse_dialect == "mysql"
    assert LIVE_DB_DIALECTS["goldendb"].parse_dialect == "mysql"
    assert LIVE_DB_DIALECTS["opengauss"].parse_dialect == "postgres"
    assert LIVE_DB_DIALECTS["postgresql"].parse_dialect == "postgres"
    assert LIVE_DB_DIALECTS["oracle"].parse_dialect == "oracle"
    assert LIVE_DB_DIALECTS["hive"].parse_dialect == "hive"


def test_is_live_dialect():
    assert is_live_dialect("mysql")
    assert is_live_dialect("goldendb")
    assert not is_live_dialect("sqlite")
    assert not is_live_dialect(None)
    assert not is_live_dialect(123)


# ==================== 配置解析 ====================

def test_unconfigured_dialect_resolves_none():
    manager = LiveDbManager(environ={})
    assert manager.is_configured("mysql") is False
    assert manager.configured_dialects() == []


def test_explicit_config_beats_environ(seeded_sqlite):
    manager = LiveDbManager(
        configs={"mysql": {"url": seeded_sqlite}},
        environ={"LIVE_DB_MYSQL_URL": "mysql+pymysql://bad/bad"},
    )
    assert manager.is_configured("mysql") is True
    assert manager.configured_dialects() == ["mysql"]


def test_env_pieces_build_url():
    env = {
        "LIVE_DB_MYSQL_HOST": "10.0.0.8",
        "LIVE_DB_MYSQL_USER": "app",
        "LIVE_DB_MYSQL_PASSWORD": "p@ss/word",
        "LIVE_DB_MYSQL_DATABASE": "biz",
    }
    manager = LiveDbManager(environ=env)
    cfg = manager._resolve_config("mysql")
    assert cfg["url"] == (
        "mysql+pymysql://app:p%40ss%2Fword@10.0.0.8:3306/biz"
    )


# ==================== 执行与 Schema ====================

def test_execute_rows_and_truncation(seeded_sqlite):
    manager = LiveDbManager(configs={"mysql": {"url": seeded_sqlite}}, environ={})
    rows, truncated = manager.execute("mysql", "SELECT id, name FROM users", 2)
    assert truncated is True
    assert len(rows) == 2
    assert rows[0] == {"id": 1, "name": "用户1"}


def test_execute_no_truncation_when_under_limit(seeded_sqlite):
    manager = LiveDbManager(configs={"mysql": {"url": seeded_sqlite}}, environ={})
    rows, truncated = manager.execute("mysql", "SELECT id FROM users", 10)
    assert truncated is False
    assert len(rows) == 5


def test_execute_unconfigured_raises_actionable_error():
    manager = LiveDbManager(environ={})
    with pytest.raises(LiveDbError, match="LIVE_DB_MYSQL_URL"):
        manager.execute("mysql", "SELECT 1", 10)


def test_execute_missing_driver_message(monkeypatch):
    """驱动缺失时提示 pip 安装目标，而不是抛裸 ImportError。"""
    monkeypatch.setitem(
        LIVE_DB_DIALECTS, "mysql",
        LiveDbSpec("mysql", "MySQL", "mysql+pymysql", "mysql", 3306,
                   ("definitely_missing_driver_xyz",)),
    )
    try:
        manager = LiveDbManager(
            configs={"mysql": {"url": "mysql+pymysql://u@h:3306/db"}}, environ={}
        )
        with pytest.raises(LiveDbError, match="definitely_missing_driver_xyz"):
            manager._engine("mysql")
    finally:
        monkeypatch.undo()


def test_get_schema_reflects_tables_and_columns(seeded_sqlite):
    manager = LiveDbManager(configs={"mysql": {"url": seeded_sqlite}}, environ={})
    schema = manager.get_schema("mysql")
    assert [t["table_name"] for t in schema["tables"]] == ["users"]
    cols = {c["column_name"] for c in schema["columns"]}
    assert cols == {"id", "name"}


# ==================== SQLGenerator 路由 ====================

def _make_generator(live_manager):
    from core.sql.generator import SQLGenerator
    return SQLGenerator(
        llm=None,
        knowledge_retriever=None,
        sql_chain=SimpleNamespace(dialect="mysql"),
        db_client=None,
        config={},
        live_manager=live_manager,
    )


def test_parse_dialect_maps_brand_to_base():
    gen = _make_generator(LiveDbManager(environ={}))
    assert gen._parse_dialect("oceanbase") == "mysql"
    assert gen._parse_dialect("opengauss") == "postgres"
    assert gen._parse_dialect("sqlite") == "sqlite"


def test_execute_sql_live_target_unconfigured_is_user_friendly():
    gen = _make_generator(LiveDbManager(environ={}))
    result = gen.execute_sql(
        "SELECT id FROM users", execution_target="live:mysql",
        allowed_tables=["users"],
    )
    assert result["status"] == "error"
    assert "LIVE_DB_MYSQL_URL" in result["error"]


def test_execute_sql_live_target_routes_to_manager(seeded_sqlite):
    manager = LiveDbManager(configs={"mysql": {"url": seeded_sqlite}}, environ={})
    gen = _make_generator(manager)
    result = gen.execute_sql(
        "SELECT id, name FROM users", execution_target="live:mysql",
        allowed_tables=["users"],
    )
    assert result["status"] == "success"
    assert result["row_count"] == 5
    assert result["data"][0]["name"] == "用户1"


def test_execute_sql_default_path_unchanged_without_target():
    gen = _make_generator(LiveDbManager(environ={}))
    result = gen.execute_sql("SELECT id FROM users")
    assert result["status"] == "error"
    assert "SQLite" in result["error"]


def test_get_schema_info_live_prefix(seeded_sqlite):
    manager = LiveDbManager(configs={"mysql": {"url": seeded_sqlite}}, environ={})
    gen = _make_generator(manager)
    schema = gen._get_schema_info(database_id="live:mysql")
    assert [t["table_name"] for t in schema["tables"]] == ["users"]
    # 未配置的活体库降级为空 schema，不抛异常
    schema = gen._get_schema_info(database_id="live:hive")
    assert schema["tables"] == []


# ==================== 对话页选项 ====================

def test_db_choices_only_include_actual_graph_databases(monkeypatch):
    from app.pages import chat

    monkeypatch.setattr(chat, "NEO4J_ENABLED", True)
    monkeypatch.setattr(
        "core.lineage.list_knowledge_bases",
        lambda _client: [
            {"id": "kb:hive_1", "name": "hive_1", "db_type": "hive"},
            {"id": "kb:mysql", "name": "订单库", "db_type": "mysql"},
            {"id": "kb:hive_1", "name": "hive_1", "db_type": "hive"},
            {"id": None, "name": "无效节点", "db_type": "oracle"},
        ],
    )
    ctx = SimpleNamespace(neo4j_client=SimpleNamespace(driver=object()))

    choices = chat._db_choices(ctx)

    assert choices == [
        {"id": "kb:hive_1", "label": "hive_1 (hive)",
         "dialect": "hive", "name": "hive_1"},
        {"id": "kb:mysql", "label": "订单库 (mysql)",
         "dialect": "mysql", "name": "订单库"},
    ]
    assert all(not str(choice["id"]).startswith("live:") for choice in choices)


def test_db_choices_empty_without_graph_or_graph_databases(monkeypatch):
    from app.pages import chat

    assert chat._db_choices(None) == []

    monkeypatch.setattr(chat, "NEO4J_ENABLED", True)
    monkeypatch.setattr("core.lineage.list_knowledge_bases", lambda _client: [])
    ctx = SimpleNamespace(neo4j_client=SimpleNamespace(driver=object()))
    assert chat._db_choices(ctx) == []


def test_empty_knowledge_base_guide_switches_to_graph_builder():
    from streamlit.testing.v1 import AppTest

    script = """
import streamlit as st
from types import SimpleNamespace
from app.pages.chat import show_chat

st.session_state.app_context = SimpleNamespace(
    conversation_store=object(), neo4j_client=None,
)
st.session_state.initialized = True
show_chat()
"""
    at = AppTest.from_string(script).run()

    assert not at.exception
    assert at.selectbox[0].options == []
    guide = next(
        button for button in at.button if button.label == "前往知识图谱构建"
    )
    guide.click().run()

    assert not at.exception
    assert at.session_state["active_nav"] == "知识图谱构建"
