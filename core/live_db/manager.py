"""活体数据库连接管理器。

按方言惰性构建 SQLAlchemy 引擎（NullPool，逐查询短连接，避免持有
外部数据库的长连接），统一提供：

- ``is_configured`` / ``configured_dialects``：连接配置状态查询；
- ``execute``：只读查询，行数截断与 SQLite 路径一致的 (rows, truncated)；
- ``get_schema``：SQLAlchemy 反射表/列结构，供生成提示词使用。

配置约定见包 docstring。所有失败都抛 ``LiveDbError``（带可操作的配置提示），
由上层转成对用户友好的错误消息，绝不抛出裸驱动异常。
"""
from __future__ import annotations

import importlib.util
import os
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Tuple

from loguru import logger

from .registry import LIVE_DB_DIALECTS

_MISSING_DRIVER_HINT = "请运行：pip install {modules}"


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
                 environ: Optional[Mapping[str, str]] = None):
        """
        Args:
            configs: 方言 → 连接配置（url 或 host/port/user/password/database），
                仅接受注册表内的方言键；显式传入优先于环境变量。
            environ: 环境变量来源，缺省 os.environ（测试可注入）。
        """
        self._environ: Mapping[str, str] = environ if environ is not None else os.environ
        self._configs: Dict[str, Dict[str, Any]] = {
            key: dict(cfg)
            for key, cfg in (configs or {}).items()
            if key in LIVE_DB_DIALECTS
        }
        self._engines: Dict[str, Any] = {}
        self._missing_drivers: Dict[str, str] = {}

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
        return self._resolve_config(dialect) is not None

    def configured_dialects(self) -> List[str]:
        return [k for k in LIVE_DB_DIALECTS if self.is_configured(k)]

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
            raise LiveDbError(
                f"无法创建 {self._spec(dialect).label} 连接：{exc}"
            ) from exc
        self._engines[dialect] = engine
        return engine

    # ---------- 查询与 Schema ----------

    def execute(self, dialect: str, sql: str, max_rows: int) -> Tuple[List[Dict], bool]:
        """执行只读查询，返回 (行字典列表, 是否截断)。最多 max_rows 行。"""
        if max_rows <= 0:
            raise ValueError("max_rows 必须大于 0")
        cfg = self._resolve_config(dialect)
        spec = self._spec(dialect)
        if cfg is None:
            prefix = f"LIVE_DB_{dialect.upper()}_"
            raise LiveDbError(
                f"{spec.label} 连接未配置：请在 .env 中设置 {prefix}URL"
                f"（或 {prefix}HOST / _PORT / _USER / _PASSWORD / _DATABASE）"
            )
        engine = self._engine(dialect)
        try:
            from sqlalchemy import text
            with engine.connect() as conn:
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
            logger.warning(f"活体库执行失败 dialect={dialect}: {exc}")
            raise LiveDbError(f"{spec.label} 执行失败：{exc}") from exc

    def get_schema(self, dialect: str, max_tables: int = 30) -> Dict[str, Any]:
        """反射库表结构（表名 + 列名/类型），供生成提示词拼装 schema 上下文。"""
        engine = self._engine(dialect)
        try:
            from sqlalchemy import inspect
            inspector = inspect(engine)
            tables: List[Dict] = []
            columns: List[Dict] = []
            for table_name in inspector.get_table_names()[:max_tables]:
                tables.append({
                    "table_name": table_name,
                    "table_comment": "",
                })
                for col in inspector.get_columns(table_name):
                    columns.append({
                        "table_name": table_name,
                        "column_name": col.get("name"),
                        "column_type": str(col.get("type") or ""),
                        "column_comment": "",
                        "is_primary_key": bool(col.get("primary_key")),
                        "is_nullable": bool(col.get("nullable", True)),
                    })
            return {"tables": tables, "columns": columns, "relationships": []}
        except LiveDbError:
            raise
        except Exception as exc:
            logger.warning(f"活体库 Schema 反射失败 dialect={dialect}: {exc}")
            return {"tables": [], "columns": [], "relationships": []}

    def dispose(self) -> None:
        """释放全部缓存引擎（应用关闭时调用）。"""
        for engine in self._engines.values():
            try:
                engine.dispose()
            except Exception as exc:
                logger.warning(f"活体库引擎释放失败：{exc}")
        self._engines.clear()
