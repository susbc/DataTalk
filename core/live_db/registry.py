"""活体数据库方言注册表。

每种数据库一条记录，集中维护三类「方言名」的映射关系，避免散落硬编码：

- ``key``：产品内统一标识（UI 选项、meta、session 存储都用它）；
- ``sa_dialect``：SQLAlchemy 方言前缀（决定走哪个驱动建连接）；
- ``parse_dialect``：sqlglot / SQLFluff 的解析方言——OceanBase / GoldenDB
  走 MySQL 协议、openGauss 走 PostgreSQL 协议，解析器没有独立方言名，
  一律映射到协议母方言，防止未知方言把整条校验链路打断。
"""
from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class LiveDbSpec:
    """单个活体数据库方言的静态描述。"""

    key: str
    label: str
    sa_dialect: str
    parse_dialect: str
    default_port: int
    driver_modules: Tuple[str, ...]


LIVE_DB_DIALECTS = {
    spec.key: spec
    for spec in (
        LiveDbSpec("mysql", "MySQL", "mysql+pymysql", "mysql", 3306, ("pymysql",)),
        LiveDbSpec("hive", "Hive", "hive+pyhive", "hive", 10000, ("pyhive", "thrift")),
        LiveDbSpec("oracle", "Oracle", "oracle+oracledb", "oracle", 1521, ("oracledb",)),
        LiveDbSpec("postgresql", "PostgreSQL", "postgresql+psycopg2", "postgres", 5432, ("psycopg2",)),
        # OceanBase / GoldenDB 均为 MySQL 兼容协议：驱动与解析都复用 MySQL。
        LiveDbSpec("oceanbase", "OceanBase", "mysql+pymysql", "mysql", 2881, ("pymysql",)),
        LiveDbSpec("opengauss", "openGauss", "postgresql+psycopg2", "postgres", 5432, ("psycopg2",)),
        LiveDbSpec("goldendb", "GoldenDB", "mysql+pymysql", "mysql", 3306, ("pymysql",)),
    )
}


def is_live_dialect(dialect: object) -> bool:
    """判断标识是否注册在活体数据库清单内。"""
    return isinstance(dialect, str) and dialect in LIVE_DB_DIALECTS


def parse_live_target(database_id: object) -> tuple[str, str | None] | None:
    """解析服务端方言目标或已保存的命名连接标识。"""
    if not isinstance(database_id, str):
        return None
    parts = database_id.split(":")
    if len(parts) not in (2, 3) or parts[0] != "live":
        return None
    dialect = parts[1]
    if len(parts) == 2:
        return (dialect, None) if is_live_dialect(dialect) else None
    connection_id = parts[2]
    if (is_live_dialect(dialect) or dialect == "sqlite") and connection_id and connection_id.strip() == connection_id:
        return dialect, connection_id
    return None


def is_remote_metadata_target_allowed(database_id: object, *, column_search: bool = False) -> bool:
    """Keep named connections and live column search on the local chat path."""
    if not isinstance(database_id, str) or not database_id.strip().lower().startswith("live:"):
        return True
    target = parse_live_target(database_id)
    return target is not None and target[1] is None and not column_search
