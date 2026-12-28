"""命名数据库连接的校验、URL 构建与连接测试。

与按方言读取环境变量的 :class:`LiveDbManager` 不同，这里面向设置页中的
多份命名连接。密码只用于建立连接和计算变更指纹，不写入日志或图谱元数据。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import sys
from collections.abc import Callable
from configparser import Error as ConfigParserError
from pathlib import Path
from typing import Any, Dict
from urllib.parse import urlsplit
from urllib.request import url2pathname

from core.utils.log_sanitizer import log_safe_exception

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


def normalize_connection(
    config: Dict[str, Any], *, existing: Dict[str, Any] | None = None,
    resolve_sqlite_path: bool = True,
) -> Dict[str, Any]:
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
        if resolve_sqlite_path:
            normalized["database"] = str(Path(database).expanduser().resolve())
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
    # 仅修改显示名称时可以沿用密码。新端点、账号、数据库必须用本次显式输入。
    if existing and not normalized["password"] and all(
        normalized[field] == existing.get(field) for field in _CONNECTION_KEYS if field != "password"
    ):
        normalized["password"] = existing.get("password", "")
    return normalized


def _sqlite_file_identity(path: Path):
    # 原路径可被另一份库替换。正常读写会改变大小和修改时间，不能用来识别文件。
    try:
        info = path.stat()
        return info.st_dev, info.st_ino, getattr(info, "st_birthtime", None)
    except OSError:
        return None


def connection_fingerprint(config: Dict[str, Any]) -> str:
    """连接参数指纹；名称、显示 ID 和测试时间不参与，连接变更会自动失效。"""
    normalized = normalize_connection(config)
    payload = {key: normalized.get(key) for key in _CONNECTION_KEYS}
    if normalized["dialect"] == SQLITE_DIALECT:
        payload["sqlite_file"] = _sqlite_file_identity(Path(normalized["database"]))
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


_ROUTING_KEYS = frozenset({
    "host", "hostaddr", "port", "user", "username", "role", "database", "db", "dbname",
    "schema", "current_schema", "currentschema", "search_path", "service", "service_name",
    "sid", "server", "instance", "unix_socket", "socket", "warehouse", "catalog", "tenant",
    "read_default_file", "read_default_group",
})


def _pymysql_profile_routes(url) -> dict:
    """只提取 PyMySQL 实际从指定配置组补齐的寻址字段，不保存配置原文或口令。"""
    query = url.query
    filename = query.get("read_default_file")
    group = query.get("read_default_group")
    if url.drivername not in ("mysql+pymysql", "mariadb+pymysql") or not (filename or group):
        return {}

    from pymysql.connections import Parser

    # 与 PyMySQL 的默认文件、配置组、引号处理和显式参数优先级一致。
    filename = filename or (r"c:\my.ini" if sys.platform.startswith("win") else "/etc/my.cnf")
    group = group or "client"
    parser = Parser()
    try:
        parser.read(os.path.expanduser(filename))
    except (ConfigParserError, UnicodeError):
        raise LiveDbError("无法解析 MySQL 连接配置") from None
    selected = {}
    for key, explicit in (
        ("host", query.get("host", url.host)), ("port", query.get("port", url.port)),
        ("user", query.get("user", url.username)), ("socket", query.get("unix_socket")),
        ("database", query.get("database", url.database) or query.get("db")),
    ):
        if not explicit:
            try:
                selected[key] = parser.get(group, key)
            except (ConfigParserError, TypeError):
                # 缺失或无值的配置项由驱动使用默认值。
                continue
    return selected


def _sqlite_path(url) -> Path | None:
    """按 SQLAlchemy 实际交给 sqlite3 的文件名和 URI 布尔值识别文件。"""
    from sqlalchemy.dialects.sqlite import dialect

    (filename,), options = dialect().create_connect_args(url)
    if options.get("uri") and filename.startswith("file:"):
        uri = urlsplit(filename)
        if uri.netloc not in ("", "localhost"):
            raise LiveDbError("SQLite 文件地址无效")
        filename = url2pathname(uri.path)
        if filename == ":memory:" or url.query.get("mode") == "memory":
            return None
    return Path(filename).resolve()


def target_fingerprint(database_id: str, url, schema: str | None) -> str:
    """可持久化的目标身份。仅选取寻址信息，不散列密码、完整 URL 或测试凭据指纹。"""
    routes = {}
    for key, values in url.normalized_query.items():
        if key.lower() in _ROUTING_KEYS:
            routes[key] = values
        elif key.lower() == "options":
            # PostgreSQL 兼容驱动也能用 options=-c search_path=... 选择命名空间。
            for value in values:
                for arg in shlex.split(value):
                    option, sep, setting = arg.removeprefix("-c").removeprefix("--").partition("=")
                    if sep and option.lower().replace("-", "_") in _ROUTING_KEYS:
                        routes.setdefault(key, []).append((option, setting))
    payload = {
        "id": database_id, "driver": url.drivername, "host": url.host, "port": url.port,
        "user": url.username, "database": url.database, "schema": schema or "", "routes": routes,
    }
    profile = _pymysql_profile_routes(url)
    if profile:
        payload["profile"] = profile
    if url.get_backend_name() == SQLITE_DIALECT and url.database not in (None, "", ":memory:"):
        path = _sqlite_path(url)
        if path is None:
            payload["sqlite_memory"] = True
        else:
            payload.update(database=str(path), sqlite_file=_sqlite_file_identity(path))
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def named_target_revision(config: Dict[str, Any]) -> str:
    """聊天和从同一命名连接构建的知识库共用目标版本。"""
    target = f"live:{config['dialect']}:{config['id']}"
    return target_fingerprint(target, _connection_url(config), config.get("schema"))


def graph_database_id(cfg: dict) -> str:
    connection_id = str(cfg.get("id") or "").strip()
    if not connection_id:
        raise ValueError("数据库配置缺少 ID，请先保存")
    # 连接改指后必须使用新的知识库；旧版无版本图谱保留原 ID。
    return f"livedb:{connection_id}:{named_target_revision(cfg)}"


def _connection_url(config: Dict[str, Any], *, sqlite_read_only: bool = False):
    """分字段构造 URL，避免重新解析时改变账号、密码或文件名。"""
    from sqlalchemy.engine import URL

    cfg = normalize_connection(config)
    dialect = cfg["dialect"]
    if dialect == SQLITE_DIALECT:
        path = Path(cfg["database"])
        if not path.is_file():
            raise LiveDbError(f"SQLite 数据库文件不存在：{path}")
        if sqlite_read_only:
            return URL.create("sqlite", database=path.as_uri(), query={"mode": "ro", "uri": "true"})
        return URL.create("sqlite", database=str(path))

    spec = LIVE_DB_DIALECTS[dialect]
    return URL.create(
        spec.sa_dialect, username=cfg["user"] or None, password=cfg["password"] or None,
        host=cfg["host"], port=cfg["port"], database=cfg["database"],
    )


def build_connection_url(config: Dict[str, Any]) -> str:
    """返回含凭据的连接 URL，调用方禁止记录或展示。"""
    return _connection_url(config).render_as_string(hide_password=False)


class _ProbePoolLogger(logging.LoggerAdapter):
    """SQLAlchemy 自行记录底层 close 异常，hide_parameters 不会过滤该异常原文。"""

    def log(self, level, msg, *args, **kwargs):
        if level >= logging.WARNING:
            self.logger.log(level, "数据库连接检测期间发生连接池异常")


def _probe_connect_args(url, seconds: int) -> dict:
    """限制驱动自身的阻塞时长，保留 URL 上更短的时限。"""
    if url.drivername in ("mysql+pymysql", "mariadb+pymysql"):
        fields = ("connect_timeout", "read_timeout", "write_timeout")
    elif url.drivername in ("postgresql", "postgresql+psycopg2"):
        fields = ("connect_timeout",)
    elif url.drivername == "oracle+oracledb":
        fields = ("tcp_connect_timeout",)
    elif url.drivername in ("sqlite", "sqlite+pysqlite"):
        # SQLite 的 0 表示不等待锁，和 PostgreSQL 的无限等待相反。
        return {"timeout": min(seconds, float(url.query.get("timeout", seconds)))}
    else:
        return {}
    args = {}
    for key in fields:
        value = url.query.get(key)
        if value is None or float(value) > seconds or (
            url.get_backend_name() == "postgresql" and float(value) == 0
        ):
            args[key] = seconds
    return args


def _short_lived_engine(url, probe_timeout: int | None = None):
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    engine = create_engine(
        url, pool_pre_ping=True, poolclass=NullPool, hide_parameters=True,
        connect_args=_probe_connect_args(url, probe_timeout) if probe_timeout else {},
    )
    if probe_timeout:
        # 仅替换本次短连接池的日志适配器，不改变进程或业务池的日志设置。
        engine.pool.logger = _ProbePoolLogger(logging.getLogger(__name__), {})
    return engine


def create_connection_engine(
    config: Dict[str, Any], *, sqlite_read_only: bool = False, probe_timeout: int | None = None,
):
    """创建短生命周期引擎；调用方负责 dispose。"""
    url = _connection_url(config, sqlite_read_only=sqlite_read_only)
    return _short_lived_engine(url, probe_timeout)


def create_server_probe_engine(raw_url, probe_timeout: int):
    """服务端探测使用独立连接。SQLite 必须打开已有文件，不能探测临时新建的库。"""
    from sqlalchemy.engine import make_url

    url = make_url(raw_url)
    # 驱动登录即可执行自定义 SQL 或改密，不能由打开聊天页面触发。
    if any(key.lower() in ("init_command", "newpassword") for key in url.query):
        raise LiveDbError("该连接包含不适合自动检测的登录选项")
    if url.get_backend_name() == SQLITE_DIALECT:
        path = _sqlite_path(url) if url.database not in (None, "", ":memory:") else None
        if path is None or not path.is_file():
            raise LiveDbError("SQLite 数据库文件不可用")
        url = url.set(database=path.as_uri(), query={**url.query, "mode": "ro", "uri": "true"})
    return _short_lived_engine(url, probe_timeout)


def check_connection_query(
    connection, dialect: str, *, check_time: Callable[[], None] | None = None,
) -> None:
    """设置页测试和会话连接检测共用同一条常量查询。"""
    from sqlalchemy import text

    # 服务端 URL 可覆盖登记的协议，探测语句要匹配实际驱动。
    backend = getattr(connection.dialect, "name", None)
    if isinstance(backend, str):
        dialect = backend
    statement = "SELECT 1 FROM DUAL" if dialect == "oracle" else "SELECT 1"
    if check_time:
        check_time()
    with connection.execute(text(statement)) as result:
        if check_time:
            check_time()
        row = result.fetchone()
        if check_time:
            check_time()
        if row is None:
            raise LiveDbError("连接测试没有返回结果")


def test_connection(config: Dict[str, Any]) -> None:
    """真实建立连接并执行最小只读查询；失败统一转成用户可读异常。"""
    cfg = normalize_connection(config)
    engine = None
    try:
        engine = create_connection_engine(cfg, sqlite_read_only=True)
        with engine.connect() as connection:
            check_connection_query(connection, cfg["dialect"])
    except LiveDbError:
        raise
    except Exception as exc:
        error_id = log_safe_exception("database_connection_test", exc)
        raise LiveDbError(
            f"{dialect_label(cfg['dialect'])} 连接测试失败，请检查地址和账号。错误编号 {error_id}"
        ) from None
    finally:
        if engine is not None:
            engine.dispose()
