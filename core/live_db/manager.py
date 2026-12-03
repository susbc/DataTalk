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

import importlib.util
import os
from contextlib import contextmanager
from datetime import date, datetime, time
from decimal import Decimal
from threading import RLock
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Tuple

from loguru import logger

from .execution_binding import ConnectionVersionBinding, ExecutionBindingError
from .registry import LIVE_DB_DIALECTS, parse_live_target

if TYPE_CHECKING:
    from .config_store import DatabaseConfigStore

_MISSING_DRIVER_HINT = "请运行：pip install {modules}"
_LEGACY_TARGET_UNAVAILABLE = "活体数据库连接未配置或未通过当前配置的连接测试"
POSTGRESQL_CONFIG_FILE_ENV = "LIVE_DB_POSTGRESQL_CONFIG_FILE"


class LiveDbError(RuntimeError):
    """活体数据库配置/执行失败的统一异常（消息面向用户）。"""


def _jsonable(value: Any) -> Any:
    """把驱动返回的标量转成 JSON 安全类型（历史存档/前端展示都要经 JSON）。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8", errors="replace")
        except Exception:
            return bytes(value).hex()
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
        self._environ: Mapping[str, str] = environ if environ is not None else os.environ
        self._configs: Dict[str, Dict[str, Any]] = {
            key: dict(cfg)
            for key, cfg in (configs or {}).items()
            if key in LIVE_DB_DIALECTS
        }
        self._engines: Dict[str, Any] = {}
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
            from urllib.parse import quote_plus
            auth = (
                f"{quote_plus(user)}:{quote_plus(password)}@"
                if user or password else ""
            )
            url = f"{spec.sa_dialect}://{auth}{host}:{port}/{database}"
        cfg["url"] = url
        return cfg

    def is_configured(self, dialect: str) -> bool:
        if dialect == "postgresql" and self._environ.get(POSTGRESQL_CONFIG_FILE_ENV):
            return True
        return self._resolve_config(dialect) is not None

    def configured_dialects(self) -> List[str]:
        return [k for k in LIVE_DB_DIALECTS if self.is_configured(k)]

    def list_legacy_targets(self) -> List[Dict[str, Any]]:
        """列出本地会话可选的标识和显示名称，不读取业务数据。"""
        targets = []
        for dialect, spec in LIVE_DB_DIALECTS.items():
            database_id = f"live:{dialect}"
            if self.is_legacy_target_configured(database_id):
                targets.append({"id": database_id, "name": spec.label, "dialect": dialect,
                                "can_execute": True})
        try:
            records = self._connection_store.list_tested()
        except ValueError:
            logger.warning("已保存的活体数据库配置无法读取")
            return targets
        for record in records:
            dialect = record["dialect"]
            database_id = f"live:{dialect}:{record['id']}"
            if dialect != "postgresql" and parse_live_target(database_id):
                targets.append({"id": database_id, "name": record["name"], "dialect": dialect,
                                "can_execute": False})
        return targets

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
        """惰性构建并缓存引擎；驱动缺失/导入失败抛 LiveDbError。"""
        if dialect in self._engines:
            return self._engines[dialect]
        self._check_driver(dialect)
        cfg = self._resolve_config(dialect)
        if cfg is None:  # pragma: no cover - 调用方应先查 is_configured
            raise LiveDbError(f"{self._spec(dialect).label} 连接未配置")
        try:
            from sqlalchemy import create_engine
            engine = create_engine(cfg["url"], pool_pre_ping=True)
        except Exception as exc:
            if dialect == "postgresql":
                raise LiveDbError("无法创建 PostgreSQL 连接") from None
            raise LiveDbError(
                f"无法创建 {self._spec(dialect).label} 连接：{exc}"
            ) from exc
        self._engines[dialect] = engine
        return engine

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
                return False
            config = self._postgres_config()
            return config.tenant_id == tenant_id and config.database_connection_id == database_id

    def resolve_execution_binding(
        self, tenant_id: str, database_connection_id: str,
    ) -> ConnectionVersionBinding:
        """Read current server versions without opening a database connection or reading the Secret."""
        with self._postgres_lock:
            if not self._environ.get(POSTGRESQL_CONFIG_FILE_ENV):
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
    def _connection(self, dialect: str, *, tenant_id: str | None = None):
        if dialect != "postgresql" or not self._environ.get(POSTGRESQL_CONFIG_FILE_ENV):
            with self._engine(dialect).connect() as connection:
                config = self._resolve_config(dialect) or {}
                yield connection, config.get("schema")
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
                    if self._postgres_pool != (config, engine) and not connection.invalidated:
                        connection.invalidate()
                finally:
                    connection.close()

    # ---------- 查询与 Schema ----------

    def execute(self, dialect: str, sql: str, max_rows: int) -> Tuple[List[Dict], bool]:
        """执行只读查询，返回 (行字典列表, 是否截断)。最多 max_rows 行。"""
        if max_rows <= 0:
            raise ValueError("max_rows 必须大于 0")
        if dialect == "postgresql" and self._environ.get(POSTGRESQL_CONFIG_FILE_ENV):
            raise LiveDbError("受管 PostgreSQL 的业务 SQL 需要统一执行授权入口")
        spec = self._spec(dialect)
        if not self.is_configured(dialect):
            prefix = f"LIVE_DB_{dialect.upper()}_"
            raise LiveDbError(
                f"{spec.label} 连接未配置：请在 .env 中设置 {prefix}URL"
                f"（或 {prefix}HOST / _PORT / _USER / _PASSWORD / _DATABASE）"
            )
        try:
            from sqlalchemy import text
            with self._connection(dialect) as (conn, _schema):
                result = conn.execute(text(sql))
                columns = list(result.keys())
                raw = result.fetchmany(max_rows + 1)
                truncated = len(raw) > max_rows
                rows = [
                    {col: _jsonable(value) for col, value in zip(columns, row)}
                    for row in raw[:max_rows]
                ]
                return rows, truncated
        except LiveDbError:
            raise
        except Exception as exc:
            if dialect == "postgresql":
                logger.warning("PostgreSQL 执行失败 ({})", type(exc).__name__)
                raise LiveDbError("PostgreSQL 执行失败") from None
            logger.warning(f"活体库执行失败 dialect={dialect}: {exc}")
            raise LiveDbError(f"{spec.label} 执行失败：{exc}") from exc

    def get_schema(
        self, dialect: str, max_tables: int | None = 30,
        *, table_name: str | None = None, include_columns: bool = True,
        tenant_id: str | None = None,
    ) -> Dict[str, Any]:
        """反射库表结构（表名 + 列名/类型），供生成提示词拼装 schema 上下文。"""
        try:
            with self._connection(dialect, tenant_id=tenant_id) as (connection, schema):
                managed_postgres = dialect == "postgresql" and bool(
                    self._environ.get(POSTGRESQL_CONFIG_FILE_ENV)
                )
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
            if dialect == "postgresql":
                logger.warning("PostgreSQL Schema 反射失败 ({})", type(exc).__name__)
                raise LiveDbError("PostgreSQL Schema 反射失败") from None
            logger.warning(f"活体库 Schema 反射失败 dialect={dialect}: {exc}")
            return {"tables": [], "columns": [], "relationships": []}

    def get_target_schema(
        self, database_id: str, max_tables: int | None = 30, *,
        table_name: str | None = None, include_columns: bool = True,
    ) -> Dict[str, Any]:
        """按会话已选目标严格读取元数据，失败时不返回其他库的表结构。"""
        dialect, record = self._legacy_target_config(database_id)
        options = {"max_tables": max_tables, "table_name": table_name,
                   "include_columns": include_columns, "read_primary_keys": True}
        try:
            if record is None:
                with self._connection(dialect) as (connection, schema):
                    return self._reflect_schema(connection, dialect, schema, **options)

            from .connections import create_connection_engine

            schema = record["schema"] or (record["database"] if dialect == "hive" else None)
            engine = create_connection_engine(record, sqlite_read_only=True)
            try:
                with engine.connect() as connection:
                    return self._reflect_schema(connection, dialect, schema, **options)
            finally:
                engine.dispose()
        except Exception as exc:
            logger.warning("活体数据库元数据读取失败 dialect={} error={}", dialect, type(exc).__name__)
            raise LiveDbError("活体数据库元数据读取失败，请检查连接和读取权限") from None

    @staticmethod
    def _reflect_schema(
        connection, dialect: str, schema: str | None, *, max_tables: int | None,
        table_name: str | None, include_columns: bool, read_primary_keys: bool,
        managed_postgres: bool = False,
    ) -> Dict[str, Any]:
        from sqlalchemy import inspect, text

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
            from .metadata_builder import _SQLITE_APP_TABLES

            app_tables = _SQLITE_APP_TABLES | {"conversation_contexts"}
            names = [name for name in names
                     if name.lower() not in app_tables and not name.lower().startswith("sqlite_")]
        if table_name is not None:
            names = [name for name in names if name == table_name]

        tables: List[Dict] = []
        columns: List[Dict] = []
        for name in names[:max_tables]:
            tables.append({"table_name": name, "table_comment": ""})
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
        return {"tables": tables, "columns": columns, "relationships": [],
                "schema": schema or getattr(inspector, "default_schema_name", None)}

    def dispose(self) -> None:
        """释放全部缓存引擎（应用关闭时调用）。"""
        with self._postgres_lock:
            self._retire_postgres_pool()
        for engine in self._engines.values():
            try:
                engine.dispose()
            except Exception as exc:
                logger.warning(f"活体库引擎释放失败：{exc}")
        self._engines.clear()
