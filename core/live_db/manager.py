"""活体数据库连接管理器。

按方言惰性构建 SQLAlchemy 引擎。受管 PostgreSQL 在借出连接时检查
服务端配置和 Secret 版本，统一提供：

- ``is_configured`` / ``configured_dialects``：连接配置状态查询；
- ``execute``：只读查询，行数截断与 SQLite 路径一致的 (rows, truncated)；
- ``get_schema``：SQLAlchemy 反射表/列结构，供生成提示词使用。

配置约定见包 docstring。所有失败都抛 ``LiveDbError``（带可操作的配置提示），
由上层转成对用户友好的错误消息，绝不抛出裸驱动异常。
"""
from __future__ import annotations

import hmac
import importlib.util
import json
import os
import secrets
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from threading import Event, RLock
from time import monotonic
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Tuple

from loguru import logger

from core.sqlite_tables import SQLITE_APP_TABLES
from core.utils.deadline import DeadlineCapacityError, DeadlineRunner, remaining_seconds
from core.utils.result_columns import unique_column_names

from .execution_binding import ConnectionVersionBinding, ExecutionBindingError
from .registry import LIVE_DB_DIALECTS, parse_live_target
from .schema_recall import query_tables as _query_tables

if TYPE_CHECKING:
    from .config_store import DatabaseConfigStore

_MISSING_DRIVER_HINT = "请运行：pip install {modules}"
_LEGACY_TARGET_UNAVAILABLE = "活体数据库连接未配置或未通过当前配置的连接测试"
_TARGET_CHANGED = "数据库连接目标已变更，请重新选择并生成 SQL"
_pinned_target: ContextVar[tuple[str, str] | None] = ContextVar("live_target", default=None)
POSTGRESQL_CONFIG_FILE_ENV = "LIVE_DB_POSTGRESQL_CONFIG_FILE"
_query_calls = DeadlineRunner("datatalk-live-query", 8)
_probe_calls = DeadlineRunner("datatalk-live-probe", 4)
PROBE_TIMEOUT_SECONDS = 5


class LiveDbError(RuntimeError):
    """活体数据库配置/执行失败的统一异常（消息面向用户）。"""


class LiveDbProbeTimeout(LiveDbError):
    """时限内没有取得检测结果。"""


class LiveDbProbeBusy(LiveDbError):
    """检测名额已满，未实际尝试连接。"""


@dataclass(frozen=True)
class ProbeRequest:
    """一个窗口当前关注的检测。排队、连接和查询共用一次截止时间。"""

    deadline: float
    expected_key: str = field(repr=False)
    cancelled: Event = field(default_factory=Event)
    waiting: Event = field(default_factory=Event)

    @contextmanager
    def activate(self):
        # 管理器可被多个窗口共享，取消信号仅属于本次调用及它派生的线程。
        token = _current_probe.set(self)
        try:
            yield
        finally:
            _current_probe.reset(token)


_current_probe: ContextVar[ProbeRequest | None] = ContextVar("live_probe", default=None)


def _probe_timed_out(error: Exception) -> bool:
    from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeout

    # SQLAlchemy 包装 DBAPI 异常。PyMySQL 的套接字超时还会再包装一层。
    driver = getattr(error, "orig", error)
    return any(isinstance(cause, (TimeoutError, SQLAlchemyTimeout)) for cause in (
        error, driver, getattr(driver, "original_exception", None),
        getattr(driver, "__cause__", None), getattr(driver, "__context__", None),
    ))


@dataclass
class LegacyTargetCatalog:
    """携带本次读取状态的目标目录，避免把读取失败解释为连接已删除。"""

    targets: list[dict[str, Any]] = field(default_factory=list)
    named_catalog_available: bool = True
    unverified_ids: set[str] = field(default_factory=set)
    probe_keys: dict[str, str] = field(default_factory=dict, repr=False)


def _check_revision(database_id: str, actual: str, expected: str | None = None) -> None:
    pinned = _pinned_target.get()
    if (expected is not None and expected != actual) or (
        pinned is not None and pinned != (database_id, actual)
    ):
        raise LiveDbError(_TARGET_CHANGED)


@contextmanager
def _driver_timeout(conn, dialect: str, timeout_ms: int | None):
    """补充驱动侧超时，不能放宽已有的时限或改变归还连接的设置。"""
    if timeout_ms is not None and dialect in ("postgresql", "opengauss"):
        from sqlalchemy import text

        # pg_settings 的时间单位是毫秒。事务结束时自动恢复，0 表示无限制。
        conn.execute(text("""
            SELECT set_config('statement_timeout',
                CAST(LEAST(NULLIF(CAST(setting AS bigint), 0), :ms) AS text), true)
            FROM pg_settings WHERE name = 'statement_timeout'
        """), {"ms": timeout_ms})
    if timeout_ms is None or dialect != "oracle":
        yield
        return
    driver = conn.connection.driver_connection
    previous = driver.call_timeout
    driver.call_timeout = min(previous, timeout_ms) if previous else timeout_ms
    try:
        yield
    finally:
        try:
            driver.call_timeout = previous
        except Exception:
            conn.invalidate()
            raise


def _jsonable(value: Any) -> Any:
    """把驱动返回的标量转成 JSON 安全类型（历史存档/前端展示都要经 JSON）。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        # JSON 数字经浏览器解析会舍入，保留驱动提供的十进制精度和小数位。
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.hex()
    return str(value)


class LiveDbManager:
    """活体数据库引擎注册表：方言 → SQLAlchemy Engine（惰性构建）。"""

    def __init__(self, configs: Optional[Mapping[str, Mapping[str, Any]]] = None,
                 environ: Optional[Mapping[str, str]] = None, *,
                 connection_store: DatabaseConfigStore | None = None):
        """
        Args:
            configs: 方言 → 连接配置（url 或 host/port/user/password/database），
                仅接受注册表内的方言键；显式传入优先于环境变量。
            environ: 环境变量来源，缺省 os.environ（测试可注入）。
            connection_store: 保存并测试过的命名连接配置来源。
        """
        if connection_store is None:
            from .config_store import DatabaseConfigStore

            connection_store = DatabaseConfigStore()
        self._connection_store = connection_store
        self._probe_secret = secrets.token_bytes(32)
        self._environ: Mapping[str, str] = environ if environ is not None else os.environ
        self._configs: Dict[str, Dict[str, Any]] = {
            key: dict(cfg)
            for key, cfg in (configs or {}).items()
            if key in LIVE_DB_DIALECTS
        }
        self._engines: Dict[str, Any] = {}
        self._engine_revisions: Dict[str, str] = {}
        self._engine_lock = RLock()
        self._missing_drivers: Dict[str, str] = {}
        self._postgres_lock = RLock()
        self._postgres_pool = None
        self._last_postgres_config = None

    # ---------- 配置解析 ----------

    def _spec(self, dialect: str):
        spec = LIVE_DB_DIALECTS.get(dialect)
        if spec is None:
            raise LiveDbError(f"未注册的活体数据库方言：{dialect}")
        return spec

    def _resolve_config(self, dialect: str) -> Optional[Dict[str, Any]]:
        """合并显式配置与环境变量；未配置（连 HOST 都没有）返回 None。"""
        spec = self._spec(dialect)
        cfg = dict(self._configs.get(dialect) or {})
        prefix = f"LIVE_DB_{dialect.upper()}_"
        env = self._environ

        url = cfg.get("url") or env.get(prefix + "URL")
        if not url:
            host = cfg.get("host") or env.get(prefix + "HOST")
            if not host:
                return None
            port = int(cfg.get("port") or env.get(prefix + "PORT") or spec.default_port)
            user = str(cfg.get("user") or env.get(prefix + "USER") or "")
            password = str(cfg.get("password") or env.get(prefix + "PASSWORD") or "")
            database = str(cfg.get("database") or env.get(prefix + "DATABASE") or "")
            from urllib.parse import quote
            auth = (
                f"{quote(user, safe='')}:{quote(password, safe='')}@"
                if user or password else ""
            )
            url = f"{spec.sa_dialect}://{auth}{host}:{port}/{database}"
        cfg["url"] = url
        return cfg

    def is_configured(self, dialect: str) -> bool:
        if dialect == "postgresql":
            with self._postgres_lock:
                if self._environ.get(POSTGRESQL_CONFIG_FILE_ENV):
                    return True
                self._retire_postgres_pool()
        return self._server_config(dialect) is not None

    def _server_config(self, dialect: str) -> Dict[str, Any] | None:
        with self._engine_lock:
            config = self._resolve_config(dialect)
            if config is None:
                # 列表刷新可能是唯一一次见到配置被删除，不能等到同名目标恢复后再判断。
                self._retire_engine(dialect)
            return config

    def configured_dialects(self) -> List[str]:
        return [k for k in LIVE_DB_DIALECTS if self.is_configured(k)]

    def list_legacy_targets(self) -> List[Dict[str, Any]]:
        """列出本地会话可选的标识和显示名称，不读取业务数据。"""
        return self._read_legacy_targets(include_revisions=False).targets

    def legacy_target_catalog(self) -> LegacyTargetCatalog:
        """批量展示用的版本从同一份本地记录计算，执行前仍须重新核对。"""
        return self._read_legacy_targets(include_revisions=True)

    def _probe_key(self, revision: str, config: Mapping[str, Any], *, named: bool) -> str:
        """只供当前进程缓存检测结果，换口令或重测会失效，不能写进会话或目录行。"""
        if named:
            source = (config.get("tested_at"), config.get("tested_fingerprint"))
        else:
            from sqlalchemy.engine import make_url

            source = make_url(config["url"]).render_as_string(hide_password=False)
        payload = json.dumps([revision, source]).encode("utf-8")
        return hmac.digest(self._probe_secret, payload, "sha256").hex()

    def _read_legacy_targets(self, *, include_revisions: bool) -> LegacyTargetCatalog:
        catalog = LegacyTargetCatalog()

        def add(dialect: str, name: str, record: Dict[str, Any] | None = None) -> None:
            named = record is not None
            database_id = f"live:{dialect}:{record['id']}" if named else f"live:{dialect}"
            if dialect == "postgresql" or not parse_live_target(database_id):
                return
            item = {"id": database_id, "name": name, "dialect": dialect, "can_execute": not named}
            try:
                config = record if named else self._server_config(dialect)
                if config is None:
                    return
                if include_revisions:
                    item["target_revision"] = self._revision(database_id, config, named=named)
                    # 读取清单后文件可能已被替换。只对比原记录，不再打开配置文件。
                    if named and dialect == "sqlite" and not self._connection_store.is_tested(config):
                        catalog.unverified_ids.add(database_id)
                        return
                    catalog.probe_keys[database_id] = self._probe_key(
                        item["target_revision"], config, named=named,
                    )
            except (LiveDbError, TypeError, ValueError, OSError):
                catalog.unverified_ids.add(database_id)
                return
            catalog.targets.append(item)

        for dialect, spec in LIVE_DB_DIALECTS.items():
            add(dialect, spec.label)
        try:
            records = self._connection_store.list_tested()
        except (ValueError, OSError):
            logger.warning("已保存的活体数据库配置无法读取")
            catalog.named_catalog_available = False
        else:
            for record in records:
                add(record["dialect"], record["name"], record)
        return catalog

    def is_legacy_target_configured(self, database_id: str) -> bool:
        try:
            self._legacy_target_config(database_id)
        except LiveDbError:
            return False
        return True

    def _legacy_target_config(self, database_id: str) -> tuple[str, Dict[str, Any] | None]:
        target = parse_live_target(database_id)
        if not target or target[0] == "postgresql":
            raise LiveDbError("当前会话无法访问该活体数据库")
        dialect, connection_id = target
        try:
            if connection_id is None:
                if self.is_configured(dialect):
                    return dialect, None
            else:
                record = self._connection_store.get(connection_id)
                if record and record["dialect"] == dialect and self._connection_store.is_tested(record):
                    return dialect, record
        except (TypeError, ValueError):
            raise LiveDbError(_LEGACY_TARGET_UNAVAILABLE) from None
        raise LiveDbError(_LEGACY_TARGET_UNAVAILABLE)

    @staticmethod
    def _revision(database_id: str, config: Mapping[str, Any], *, named: bool = False) -> str:
        from sqlalchemy.engine import make_url

        from .connections import named_target_revision, target_fingerprint

        try:
            if named:
                return named_target_revision(config)
            return target_fingerprint(database_id, make_url(config["url"]), config.get("schema"))
        except Exception:
            # 驱动或 URL 解析异常可能含完整连接字符串。
            raise LiveDbError(_LEGACY_TARGET_UNAVAILABLE) from None

    def target_revision(self, database_id: str) -> str:
        """聊天使用的活体目标版本。只读取本地配置及文件身份，不连接数据库。"""
        dialect, record = self._legacy_target_config(database_id)
        if record is not None:
            return self._revision(database_id, record, named=True)
        with self._engine_lock:
            config = self._resolve_config(dialect)
            if not config:
                raise LiveDbError(_LEGACY_TARGET_UNAVAILABLE)
            return self._revision(database_id, config)

    def check_target_connection(self, database_id: str, *, expected_revision: str) -> None:
        """只探测当前绑定的一个连接，不复用业务连接池、不更新已测试状态。"""
        from .probe import run_isolated_probe

        if not expected_revision:
            raise LiveDbError(_TARGET_CHANGED)
        request = _current_probe.get()
        end = monotonic() + PROBE_TIMEOUT_SECONDS
        if request:
            end = min(end, request.deadline)

        def snapshot(previous_key: str | None = None) -> tuple[str, bool, dict, str]:
            dialect, record = self._legacy_target_config(database_id)
            named = record is not None
            config = record if named else self._server_config(dialect)
            if config is None:
                raise LiveDbError(_LEGACY_TARGET_UNAVAILABLE)
            revision = self._revision(database_id, config, named=named)
            _check_revision(database_id, revision, expected_revision)
            key = self._probe_key(revision, config, named=named)
            if previous_key is not None and key != previous_key:
                raise LiveDbError(_TARGET_CHANGED)
            return dialect, named, config, key

        def probe(cancelled: Event) -> None:
            if request:
                request.waiting.clear()

            def check_time() -> None:
                if cancelled.is_set() or (request and request.cancelled.is_set()) or monotonic() >= end:
                    raise TimeoutError

            check_time()
            # 等待期间凭据可能变化，即使目标版本未改，也不能用新口令代旧任务登录。
            dialect, named, config, key = snapshot(request.expected_key if request else None)

            if named:
                fields = ("id", "name", "dialect", "host", "port", "user", "password", "database", "schema")
                connection = {field: config.get(field) for field in fields}
            else:
                self._check_driver(dialect)
                url = config["url"]
                if not isinstance(url, str):
                    url = url.render_as_string(hide_password=False)
                connection = {"url": url, "schema": config.get("schema")}

            def revalidate() -> None:
                check_time()
                snapshot(key)
                check_time()

            run_isolated_probe(
                {"id": database_id, "revision": expected_revision, "config": connection, "deadline": end},
                check_time=check_time, revalidate=revalidate,
            )
            revalidate()

        try:
            if request:
                request.waiting.set()
            _probe_calls.run(probe, end - monotonic(), wait_cancel=request.cancelled if request else None,
                             cleanup_timeout=0.25)
        except DeadlineCapacityError:
            raise LiveDbProbeBusy("连接检测繁忙，请稍后重试") from None
        except Exception as exc:
            if monotonic() >= end or _probe_timed_out(exc):
                raise LiveDbProbeTimeout("连接检测超时，请稍后重试") from None
            # 即使驱动抛出 LiveDbError，原始消息也可能包含地址、凭据或本地文件路径。
            raise LiveDbError("活体数据库连接检测失败，请检查连接配置后重试") from None

    @contextmanager
    def pin_target(self, database_id: str, expected_revision: str):
        """整个请求绑定同一目标。嵌套调用和工作线程只能使用该版本。"""
        if not expected_revision:
            raise LiveDbError(_TARGET_CHANGED)
        _check_revision(database_id, self.target_revision(database_id), expected_revision)
        token = _pinned_target.set((database_id, expected_revision))
        try:
            yield
            _check_revision(database_id, self.target_revision(database_id))
        finally:
            _pinned_target.reset(token)

    # ---------- 引擎 ----------

    def _check_driver(self, dialect: str) -> None:
        spec = self._spec(dialect)
        missing = [
            m for m in spec.driver_modules
            if importlib.util.find_spec(m) is None
        ]
        if missing:
            hint = _MISSING_DRIVER_HINT.format(modules=" ".join(missing))
            raise LiveDbError(
                f"{spec.label} 缺少 Python 驱动（{', '.join(missing)}），{hint}"
            )

    def _engine(self, dialect: str):
        """只复用与当前目标和凭据完全一致的连接池。"""
        return self._engine_and_config(dialect)[0]

    def _engine_and_config(self, dialect: str):
        """将连接池与本次解析的 Schema 绑定，借出后不再从新配置取 Schema。"""
        from sqlalchemy import create_engine
        from sqlalchemy.engine import make_url

        with self._engine_lock:
            cfg = self._resolve_config(dialect)
            if cfg is None:
                self._retire_engine(dialect)
                raise LiveDbError(f"{self._spec(dialect).label} 连接未配置")
            try:
                url = make_url(cfg["url"])
                database_id = f"live:{dialect}"
                revision = self._revision(database_id, cfg)
                _check_revision(database_id, revision)
                cached = self._engines.get(dialect)
                if (cached is not None and cached.url == url
                        and self._engine_revisions.get(dialect) == revision):
                    return cached, cfg
                self._retire_engine(dialect)
                self._check_driver(dialect)
                engine = create_engine(url, pool_pre_ping=True, hide_parameters=True)
            except LiveDbError:
                raise
            except Exception:
                raise LiveDbError(f"无法创建 {self._spec(dialect).label} 连接") from None
            self._engines[dialect] = engine
            self._engine_revisions[dialect] = revision
            return engine, cfg

    def _require_current_engine(self, dialect, engine, config) -> None:
        with self._engine_lock:
            if self._engines.get(dialect) is engine:
                if (self._resolve_config(dialect) == config
                        and self._engine_revisions[dialect] == self._revision(f"live:{dialect}", config)
                        and not (dialect == "postgresql" and self._environ.get(POSTGRESQL_CONFIG_FILE_ENV))):
                    return
                self._retire_engine(dialect)
            raise LiveDbError("连接配置已切换，请重新发起请求")

    def _retire_engine(self, dialect: str) -> None:
        engine = self._engines.pop(dialect, None)
        self._engine_revisions.pop(dialect, None)
        if engine is not None:
            try:
                engine.dispose()
            except Exception as exc:
                logger.warning("活体库引擎释放失败 ({})", type(exc).__name__)

    def _retire_postgres_pool(self) -> None:
        previous = self._postgres_pool
        if previous is not None:
            self._postgres_pool = None
            previous[1].dispose()
            logger.info("受管 PostgreSQL 连接池进入 drain")

    def _postgres_config(self):
        from .deployment import PostgreSQLDeployment

        try:
            current = PostgreSQLDeployment.load(self._environ[POSTGRESQL_CONFIG_FILE_ENV])
            previous = self._last_postgres_config
            if previous is not None and (
                current.connection_config_version < previous.connection_config_version
                or current.permission_policy_version < previous.permission_policy_version
                or (
                    current.connection_config_version == previous.connection_config_version
                    and any(getattr(current, key) != getattr(previous, key) for key in (
                        "tenant_id", "data_source_id", "database_connection_id", "schema",
                        "statement_timeout_ms", "secret_ref",
                    ))
                )
            ):
                raise ValueError("PostgreSQL 服务端配置版本未推进")
        except (KeyError, ValueError):
            self._retire_postgres_pool()
            raise LiveDbError("受管 PostgreSQL 连接配置无效或版本未推进") from None
        self._last_postgres_config = current
        if self._postgres_pool is not None and self._postgres_pool[0] != current:
            self._retire_postgres_pool()
        return current

    def require_postgres_scope(self, *, tenant_id: str, database_id: str) -> bool:
        """Check server-side ownership before an authenticated remote tool reads the target."""
        if database_id != "live:postgresql":
            return True
        with self._postgres_lock:
            if not self._environ.get(POSTGRESQL_CONFIG_FILE_ENV):
                self._retire_postgres_pool()
                return False
            config = self._postgres_config()
            return config.tenant_id == tenant_id and config.database_connection_id == database_id

    def resolve_execution_binding(
        self, tenant_id: str, database_connection_id: str,
    ) -> ConnectionVersionBinding:
        """Read current server versions without opening a database connection or reading the Secret."""
        with self._postgres_lock:
            if not self._environ.get(POSTGRESQL_CONFIG_FILE_ENV):
                self._retire_postgres_pool()
                raise ExecutionBindingError("CONNECTION_BINDING_UNAVAILABLE")
            try:
                config = self._postgres_config()
            except LiveDbError:
                raise ExecutionBindingError("CONNECTION_BINDING_UNAVAILABLE") from None
            if (config.tenant_id, config.database_connection_id) != (tenant_id, database_connection_id):
                raise ExecutionBindingError("CONNECTION_BINDING_SCOPE_DENIED")
            return ConnectionVersionBinding(
                tenant_id=config.tenant_id,
                data_source_id=config.data_source_id,
                database_connection_id=config.database_connection_id,
                connection_config_version=config.connection_config_version,
                secret_version=config.secret_version,
                permission_policy_version=config.permission_policy_version,
            )

    def _validated_postgres_engine(self, config):
        from sqlalchemy import create_engine, text

        self._check_driver("postgresql")
        engine = None
        try:
            engine = create_engine(
                config.connection_url(), pool_pre_ping=True, hide_parameters=True,
                connect_args={"connect_timeout": 5},
            )
            with engine.connect() as connection:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                connection.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
                allowed = connection.execute(text("""
                    SELECT NOT (r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolcreatedb)
                       AND has_schema_privilege(n.oid, 'USAGE')
                       AND NOT has_schema_privilege(n.oid, 'CREATE')
                       AND NOT pg_has_role(n.nspowner, 'MEMBER')
                       AND NOT EXISTS (
                           SELECT 1 FROM pg_class c WHERE c.relnamespace = n.oid
                           AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
                           AND (pg_has_role(c.relowner, 'MEMBER') OR has_table_privilege(
                               c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER'))
                       )
                    FROM pg_roles r CROSS JOIN pg_namespace n
                    WHERE r.rolname = current_user AND n.nspname = :schema
                """), {"schema": config.schema}).scalar_one_or_none()
                if not allowed:
                    raise LiveDbError("PostgreSQL 运行角色未通过只读权限预检")
            return engine
        except LiveDbError:
            if engine is not None:
                engine.dispose()
            raise
        except Exception:
            if engine is not None:
                engine.dispose()
            raise LiveDbError("PostgreSQL 连接或权限预检失败") from None

    @contextmanager
    def _connection(
        self, dialect: str, *, tenant_id: str | None = None, require_current: bool = False,
    ):
        # 经过租户授权的读取只能使用受管配置，配置移除时禁止回退到本地 URL。
        if dialect != "postgresql" or (
            tenant_id is None and not self._environ.get(POSTGRESQL_CONFIG_FILE_ENV)
        ):
            engine, config = self._engine_and_config(dialect)
            with engine.connect() as connection:
                self._require_current_engine(dialect, engine, config)
                yield connection, config.get("schema")
            self._require_current_engine(dialect, engine, config)
            return

        from sqlalchemy import text

        with self._postgres_lock:
            config = self._postgres_config()
            if tenant_id != config.tenant_id:
                raise LiveDbError("PostgreSQL 数据源不在授权租户内")
            if self._postgres_pool is None:
                self._postgres_pool = (config, self._validated_postgres_engine(config))
            engine = self._postgres_pool[1]
        connection = engine.connect()
        try:
            with self._postgres_lock:
                if self._postgres_config() != config or self._postgres_pool != (config, engine):
                    raise LiveDbError("PostgreSQL 连接版本已切换，请重新发起请求")
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.execute(
                text("SELECT set_config('statement_timeout', :timeout, true)"),
                {"timeout": f"{config.statement_timeout_ms}ms"},
            )
            yield connection, config.schema
        finally:
            with self._postgres_lock:
                try:
                    self._postgres_config()
                except LiveDbError:
                    pass
                try:
                    changed = self._postgres_pool != (config, engine)
                    if changed and not connection.invalidated:
                        connection.invalidate()
                finally:
                    connection.close()
        if require_current and changed:
            raise LiveDbError("PostgreSQL 连接版本已切换，请重新发起请求")

    # ---------- 查询与 Schema ----------

    def execute(self, dialect: str, sql: str, max_rows: int, *,
                timeout_ms: int | None = None,
                expected_revision: str | None = None) -> Tuple[List[Dict], bool]:
        """执行只读查询，返回 (行字典列表, 是否截断)。最多 max_rows 行。"""
        if max_rows <= 0:
            raise ValueError("max_rows 必须大于 0")
        if timeout_ms is not None and (type(timeout_ms) is not int or timeout_ms <= 0):
            raise ValueError("timeout_ms 必须大于 0")
        if dialect == "postgresql" and self._environ.get(POSTGRESQL_CONFIG_FILE_ENV):
            raise LiveDbError("受管 PostgreSQL 的业务 SQL 需要统一执行授权入口")
        spec = self._spec(dialect)
        if not self.is_configured(dialect):
            prefix = f"LIVE_DB_{dialect.upper()}_"
            raise LiveDbError(
                f"{spec.label} 连接未配置：请在 .env 中设置 {prefix}URL"
                f"（或 {prefix}HOST / _PORT / _USER / _PASSWORD / _DATABASE）"
            )
        end = monotonic() + timeout_ms / 1000 if timeout_ms is not None else None

        def query(cancelled: Event) -> Tuple[List[Dict], bool]:
            # 连接从借出到归还始终由同一线程持有。调用者超时后绝不再发起 SQL。
            guard = (self.pin_target(f"live:{dialect}", expected_revision)
                     if expected_revision is not None else nullcontext())
            with guard, self._connection(dialect) as (conn, _schema):
                def remaining_ms() -> int | None:
                    if end is None:
                        return None
                    left = end - monotonic()
                    if cancelled.is_set() or left <= 0:
                        raise TimeoutError
                    return max(1, int(left * 1000))

                try:
                    with _driver_timeout(conn, dialect, remaining_ms()):
                        remaining_ms()
                        # 使用原始 SQL，保留字符串中的冒号、百分号及驱动占位符。
                        result = conn.exec_driver_sql(sql, execution_options={"no_parameters": True})
                        remaining_ms()
                        columns = unique_column_names(result.keys())
                        raw = result.fetchmany(max_rows + 1)
                        remaining_ms()
                        rows = [
                            {col: _jsonable(value) for col, value in zip(columns, row)}
                            for row in raw[:max_rows]
                        ]
                        return rows, len(raw) > max_rows
                finally:
                    if cancelled.is_set() or (end is not None and monotonic() >= end):
                        conn.invalidate()

        try:
            if timeout_ms is None:
                return query(Event())
            return _query_calls.run(query, timeout_ms / 1000)
        except DeadlineCapacityError:
            raise LiveDbError("活体查询仍在运行，请稍后再试") from None
        except TimeoutError:
            raise LiveDbError(f"{spec.label} 查询超时，请缩小查询范围后重试") from None
        except LiveDbError:
            raise
        except Exception as exc:
            original = getattr(exc, "orig", exc)
            if (getattr(original, "pgcode", None) == "57014" or
                    (dialect == "mysql" and getattr(original, "args", ())[:1] == (3024,))):
                raise LiveDbError(f"{spec.label} 查询超时或已取消") from None
            logger.warning("{} 执行失败 ({})", spec.label, type(exc).__name__)
            raise LiveDbError(f"{spec.label} 执行失败") from None

    def get_schema(
        self, dialect: str, max_tables: int | None = 30,
        *, table_name: str | None = None, include_columns: bool = True,
        tenant_id: str | None = None,
    ) -> Dict[str, Any]:
        """反射库表结构（表名 + 列名/类型），供生成提示词拼装 schema 上下文。"""
        try:
            with self._connection(dialect, tenant_id=tenant_id, require_current=True) as (connection, schema):
                managed_postgres = dialect == "postgresql" and tenant_id is not None
                result = self._reflect_schema(
                    connection, dialect, schema, max_tables=max_tables,
                    table_name=table_name, include_columns=include_columns,
                    read_primary_keys=dialect == "postgresql", managed_postgres=managed_postgres,
                )
                result.pop("schema")
                return result
        except LiveDbError:
            raise
        except Exception as exc:
            logger.warning("活体库 Schema 反射失败 dialect={} ({})", dialect, type(exc).__name__)
            if dialect == "postgresql":
                raise LiveDbError("PostgreSQL Schema 反射失败") from None
            return {"tables": [], "columns": [], "relationships": []}

    def get_target_schema(
        self, database_id: str, max_tables: int | None = 30, *,
        table_name: str | None = None, include_columns: bool = True,
        user_query: str | None = None, retrieval_top_k: int = 5,
        expected_revision: str | None = None,
        table_names: list[str] | None = None,
    ) -> Dict[str, Any]:
        """按会话已选目标读取元数据。table_names 仅批量补取当前仍可见的同名表。"""
        dialect, record = self._legacy_target_config(database_id)
        if record is not None and (expected_revision is not None or _pinned_target.get() is not None):
            _check_revision(database_id, self._revision(database_id, record, named=True), expected_revision)
        options = {"max_tables": max_tables, "table_name": table_name, "table_names": table_names,
                   "user_query": user_query, "retrieval_top_k": retrieval_top_k,
                   "include_columns": include_columns, "read_primary_keys": True}
        try:
            if record is None:
                guard = (self.pin_target(database_id, expected_revision)
                         if expected_revision is not None else nullcontext())
                with guard, self._connection(dialect) as (connection, schema):
                    return self._reflect_schema(connection, dialect, schema, **options)

            from .connections import create_connection_engine

            schema = record["schema"] or (record["database"] if dialect == "hive" else None)
            engine = create_connection_engine(record, sqlite_read_only=True)
            try:
                with engine.connect() as connection:
                    self._connection_store.require_tested_snapshot(record)
                    result = self._reflect_schema(connection, dialect, schema, **options)
            finally:
                engine.dispose()
            self._connection_store.require_tested_snapshot(record)
            return result
        except Exception as exc:
            logger.warning("活体数据库元数据读取失败 dialect={} error={}", dialect, type(exc).__name__)
            raise LiveDbError("活体数据库元数据读取失败，请检查连接和读取权限") from None

    @staticmethod
    def _reflect_schema(
        connection, dialect: str, schema: str | None, *, max_tables: int | None,
        table_name: str | None, include_columns: bool, read_primary_keys: bool,
        managed_postgres: bool = False,
        user_query: str | None = None, retrieval_top_k: int = 5,
        table_names: list[str] | None = None,
    ) -> Dict[str, Any]:
        from sqlalchemy import inspect, text

        remaining_seconds()
        inspector = inspect(connection)
        names = inspector.get_table_names(schema=schema)
        if managed_postgres:
            readable = set(connection.execute(text("""
                SELECT c.relname FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = :schema AND c.relkind IN ('r', 'p')
                  AND has_table_privilege(c.oid, 'SELECT')
            """), {"schema": schema}).scalars())
            names = [name for name in names if name in readable]
        if dialect == "sqlite":
            names = [name for name in names
                     if name.lower() not in SQLITE_APP_TABLES and not name.lower().startswith("sqlite_")]
        if table_name is not None:
            names = [name for name in names if name == table_name]
        if table_names is not None:
            requested = set(table_names)
            names = [name for name in names if name in requested]

        # 同一次反射得到校验范围和提示词候选，仅为候选表读取主键、字段。
        physical_schema = schema or getattr(inspector, "default_schema_name", None)
        comments = {}
        candidates = names
        if user_query and table_names is None and table_name is None:
            candidates = _query_tables(
                names, user_query, retrieval_top_k,
                connection=connection if include_columns and not managed_postgres else None,
                schema=physical_schema, comments=comments,
            )
        tables: List[Dict] = []
        columns: List[Dict] = []
        for name in candidates[:max_tables]:
            remaining_seconds()
            tables.append({"table_name": name, "table_comment": comments.get(name, "")})
            if not include_columns:
                continue
            primary_keys = set()
            if read_primary_keys:
                try:
                    constraint = inspector.get_pk_constraint(name, schema=schema)
                    primary_keys.update(constraint.get("constrained_columns") or ())
                except NotImplementedError:
                    pass
            for col in inspector.get_columns(name, schema=schema):
                is_primary = bool(col.get("primary_key")) or col.get("name") in primary_keys
                columns.append({
                    "table_name": name,
                    "column_name": col.get("name"),
                    "column_type": str(col.get("type") or ""),
                    "column_comment": col.get("comment") or "",
                    "is_primary_key": is_primary,
                    "is_nullable": not (dialect == "sqlite" and is_primary)
                    and bool(col.get("nullable", True)),
                })
        result = {"tables": tables, "columns": columns, "relationships": [],
                  "schema": physical_schema}
        if dialect == "sqlite" and physical_schema == "main" and columns:
            from .schema_recall import annotate_sqlite_keys

            annotate_sqlite_keys(connection, columns)
        if user_query and len(names) > len(tables):
            result["visible_table_names"] = names
        return result

    def dispose(self) -> None:
        """释放全部缓存引擎（应用关闭时调用）。"""
        with self._postgres_lock:
            self._retire_postgres_pool()
        with self._engine_lock:
            for dialect in list(self._engines):
                self._retire_engine(dialect)
