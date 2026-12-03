"""活体数据库（Live DB）支持。

把 MySQL / Hive / Oracle / OceanBase / openGauss / GoldenDB 作为可选择的
执行目标接入生成与执行链路：

- registry：方言注册表（连接协议、解析方言、默认端口、驱动模块）；
- manager：按方言惰性构建 SQLAlchemy 引擎，执行只读查询并反射 Schema。

对话 SQL 执行由 ``LiveDbManager`` 读取显式配置或环境变量。设置页中的命名
连接由 ``DatabaseConfigStore`` 独立持久化，测试通过后可用于图谱构建及
对话的实时元数据读取。
"""
from .config_store import DatabaseConfigError, DatabaseConfigStore
from .connections import (
    CONFIG_DIALECTS,
    connection_fingerprint,
    default_port,
    dialect_label,
    normalize_connection,
    test_connection,
)
from .manager import LiveDbError, LiveDbManager
from .registry import LIVE_DB_DIALECTS, LiveDbSpec, is_live_dialect, parse_live_target

__all__ = [
    "CONFIG_DIALECTS",
    "LIVE_DB_DIALECTS",
    "DatabaseConfigError",
    "DatabaseConfigStore",
    "LiveDbError",
    "LiveDbManager",
    "LiveDbSpec",
    "connection_fingerprint",
    "default_port",
    "dialect_label",
    "is_live_dialect",
    "parse_live_target",
    "normalize_connection",
    "test_connection",
]
