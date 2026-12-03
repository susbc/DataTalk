"""命名数据库连接的校验、URL 构建与连接测试。

与按方言读取环境变量的 :class:`LiveDbManager` 不同，这里面向设置页中的
多份命名连接。密码只用于建立连接和计算变更指纹，不写入日志或图谱元数据。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict
from urllib.parse import quote_plus

from .manager import LiveDbError
from .registry import LIVE_DB_DIALECTS

SQLITE_DIALECT = "sqlite"
CONFIG_DIALECTS = (SQLITE_DIALECT, *LIVE_DB_DIALECTS.keys())
_CONNECTION_KEYS = (
    "dialect", "host", "port", "user", "password", "database", "schema",
)


def dialect_label(dialect: str) -> str:
    if dialect == SQLITE_DIALECT:
        return "SQLite"
    spec = LIVE_DB_DIALECTS.get(dialect)
    return spec.label if spec else dialect


def default_port(dialect: str) -> int | None:
    spec = LIVE_DB_DIALECTS.get(dialect)
    return spec.default_port if spec else None


def normalize_connection(config: Dict[str, Any]) -> Dict[str, Any]:
    """校验并规范化一份连接配置，返回副本，不修改调用方数据。"""
    name = str(config.get("name") or "").strip()
    dialect = str(config.get("dialect") or "").strip().lower()
    if not name:
        raise ValueError("请填写配置名称")
    if dialect not in CONFIG_DIALECTS:
        raise ValueError(f"不支持的数据库类型：{dialect or '未选择'}")

    database = str(config.get("database") or "").strip()
    if not database:
        raise ValueError("请填写 SQLite 文件路径" if dialect == SQLITE_DIALECT
                         else "请填写数据库名")

    normalized = dict(config)
    normalized.update({
        "name": name,
        "dialect": dialect,
        "host": str(config.get("host") or "").strip(),
        "user": str(config.get("user") or "").strip(),
        "password": str(config.get("password") or ""),
        "database": database,
        "schema": str(config.get("schema") or "").strip(),
    })
    if dialect == SQLITE_DIALECT:
        normalized.update({"host": "", "port": None, "user": "", "password": "",
                           "schema": ""})
        return normalized

    if not normalized["host"]:
        raise ValueError("请填写主机地址")
    raw_port = config.get("port")
    if raw_port is None or raw_port == "":
        raw_port = default_port(dialect)
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise ValueError("端口必须是整数") from exc
    if not 1 <= port <= 65535:
        raise ValueError("端口必须在 1 到 65535 之间")
    normalized["port"] = port
    return normalized


def connection_fingerprint(config: Dict[str, Any]) -> str:
    """连接参数指纹；名称、显示 ID 和测试时间不参与，连接变更会自动失效。"""
    normalized = normalize_connection(config)
    payload = {key: normalized.get(key) for key in _CONNECTION_KEYS}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_connection_url(config: Dict[str, Any]) -> str:
    """构建 SQLAlchemy URL；返回值含凭据，调用方禁止记录或展示。"""
    cfg = normalize_connection(config)
    dialect = cfg["dialect"]
    if dialect == SQLITE_DIALECT:
        path = Path(cfg["database"]).expanduser().resolve()
        if not path.is_file():
            raise LiveDbError(f"SQLite 数据库文件不存在：{path}")
        return f"sqlite:///{path.as_posix()}"

    spec = LIVE_DB_DIALECTS[dialect]
    auth = ""
    if cfg["user"] or cfg["password"]:
        auth = f"{quote_plus(cfg['user'])}:{quote_plus(cfg['password'])}@"
    return (
        f"{spec.sa_dialect}://{auth}{cfg['host']}:{cfg['port']}/{cfg['database']}"
    )


def create_connection_engine(config: Dict[str, Any], *, sqlite_read_only: bool = False):
    """创建短生命周期引擎；调用方负责 dispose。"""
    from sqlalchemy import create_engine
    from sqlalchemy.engine import URL
    from sqlalchemy.pool import NullPool

    url = build_connection_url(config)
    if sqlite_read_only and str(config.get("dialect") or "").strip().lower() == SQLITE_DIALECT:
        path = Path(str(config.get("database") or "").strip()).expanduser().resolve()
        url = URL.create("sqlite", database=path.as_uri(), query={"mode": "ro", "uri": "true"})
    return create_engine(
        url, pool_pre_ping=True, poolclass=NullPool, hide_parameters=True,
    )


def test_connection(config: Dict[str, Any]) -> None:
    """真实建立连接并执行最小只读查询；失败统一转成用户可读异常。"""
    cfg = normalize_connection(config)
    engine = None
    try:
        from sqlalchemy import text

        engine = create_connection_engine(cfg)
        statement = "SELECT 1 FROM DUAL" if cfg["dialect"] == "oracle" else "SELECT 1"
        with engine.connect() as connection:
            connection.execute(text(statement)).fetchone()
    except LiveDbError:
        raise
    except Exception as exc:
        raise LiveDbError(
            f"{dialect_label(cfg['dialect'])} 连接测试失败：{exc}"
        ) from exc
    finally:
        if engine is not None:
            engine.dispose()
