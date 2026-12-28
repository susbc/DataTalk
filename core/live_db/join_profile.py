"""为已授权的命名连接核验一对 JOIN 键。调用方负责连接测试与知识库绑定。"""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from math import ceil
import re
from time import monotonic

from sqlalchemy import text

from core.knowledge.join_discovery import compatible_types
from core.sql.validator import SYSTEM_SCHEMAS, internal_tables
from core.utils.deadline import DeadlineCapacityError, DeadlineRunner, remaining_seconds

from .connections import create_connection_engine, normalize_connection
from .manager import LiveDbError

_calls = DeadlineRunner("datatalk-join-profile", 2)
_UNSUPPORTED = "关联键验证仅支持同库的 SQLite 文件和 MySQL InnoDB 表。"
_OBJECT = "请选择本库中两张不同的普通表及可唯一识别的物理字段。"
_SCHEMA = "源库字段与知识库不一致，请先同步表结构。"
_TYPE = "无法确认关联字段的类型或排序规则一致，请检查源库并同步表结构。"
_TIMEOUT = "关联键验证超时或已取消，请稍后重试。"
_FAILED = "无法完成只读关联键验证，请检查连接、权限和数据库版本。"


class JoinProfileError(LiveDbError):
    """仅包含固定提示，不包含连接、数据库返回值或 SQL。"""


@dataclass(frozen=True)
class JoinProfile:
    source_rows: int
    source_non_null: int
    source_distinct: int
    target_rows: int
    target_non_null: int
    target_distinct: int
    unmatched_rows: int

    @property
    def source_nulls(self) -> int:
        return self.source_rows - self.source_non_null

    @property
    def target_nulls(self) -> int:
        return self.target_rows - self.target_non_null

    @property
    def target_duplicates(self) -> int:
        """目标端超出各非空键首行的记录数。"""
        return self.target_non_null - self.target_distinct

    @property
    def matched_rows(self) -> int:
        return self.source_non_null - self.unmatched_rows


@dataclass(frozen=True)
class _Key:
    table: str
    column: str
    expected_type: str | None
    columns: Collection[str] | None

    def check_columns(self, names: list[str]) -> None:
        if self.column not in names or len(set(n.casefold() for n in names)) != len(names):
            raise JoinProfileError(_OBJECT)
        if self.columns is not None and (
            isinstance(self.columns, (str, bytes)) or len(self.columns) != len(names)
            or set(self.columns) != set(names)
        ):
            raise JoinProfileError(_SCHEMA)


def _check_names(cfg, source, target):
    dialect = cfg["dialect"]
    if dialect not in ("sqlite", "mysql"):
        raise JoinProfileError(_UNSUPPORTED)
    names = [source.table, source.column, target.table, target.column]
    if dialect == "mysql":
        db = cfg["database"]
        if db.casefold() in SYSTEM_SCHEMAS or (cfg["schema"] and cfg["schema"] != db):
            raise JoinProfileError(_UNSUPPORTED)
        if not 0 < len(db) <= 64 or not db.replace("-", "_").isidentifier():
            raise JoinProfileError(_OBJECT)
    if not all(isinstance(n, str) and 0 < len(n) <= 64 and n.isidentifier() for n in names):
        raise JoinProfileError(_OBJECT)
    tables = {source.table.casefold(), target.table.casefold()}
    if len(tables) != 2 or tables & internal_tables(dialect) or (
        dialect == "sqlite" and any(t.startswith("sqlite_") for t in tables)
    ):
        raise JoinProfileError(_OBJECT)


def _shape(value: str) -> str:
    # SQLAlchemy 反射的 MySQL 整数名称省略显示宽度和 UNSIGNED。
    shape = re.split(r"\s+(?:UNSIGNED|SIGNED|CHARACTER SET|COLLATE)\b", value.strip().upper())[0]
    shape = re.sub(r"\s+", "", shape)
    shape = re.sub(r"^((?:TINY|SMALL|MEDIUM|BIG)?INT(?:EGER)?)(?:\(\d+\))?$", r"\1", shape)
    return "INTEGER" if shape == "INT" else shape


def _check_type(key, sql_type, charset, collation):
    if compatible_types(sql_type, "TEXT"):
        if not collation:
            raise JoinProfileError(_TYPE)
        if charset:
            sql_type += f" CHARACTER SET {charset}"
        sql_type += f" COLLATE {collation}"
    if key.expected_type is not None and (
        not compatible_types(key.expected_type, sql_type)
        or _shape(key.expected_type) != _shape(sql_type)
    ):
        raise JoinProfileError(_TYPE)
    return sql_type, collation


def _sqlite_key(run, key):
    # table_list 区分物理表、视图、虚拟表和影子表。旧 SQLite 不支持时拒绝。
    tables = run(f'PRAGMA main.table_list("{key.table}")').all()
    if len(tables) != 1 or tables[0][:3] != ("main", key.table, "table"):
        raise JoinProfileError(_OBJECT)
    columns = run(f'PRAGMA main.table_xinfo("{key.table}")').all()
    key.check_columns([c[1] for c in columns])
    column = next(c for c in columns if c[1] == key.column)
    if column[6]:  # 隐藏字段、虚拟或存储生成列
        raise JoinProfileError(_OBJECT)
    # table_xinfo 不报告 COLLATE。只编译等值表达式，读取比较指令的排序规则，
    # 不执行表达式或加载任何键值。无法明确解析时拒绝，不猜测 BINARY。
    plan = run(f'EXPLAIN SELECT q."{key.column}" = :probe FROM main."{key.table}" AS q',
               {"probe": None})
    collations = [op[5] for op in plan if op[1] == "Eq"]
    if len(collations) != 1:
        raise JoinProfileError(_TYPE)
    collation = collations[0]
    if collation is None and column[5] and column[2].upper() == "INTEGER":
        collation = "BINARY"  # INTEGER PRIMARY KEY 的 rowid 比较
    elif isinstance(collation, str):
        collation = collation.partition("-")[0].upper()
    if collation not in {"BINARY", "NOCASE", "RTRIM"}:
        raise JoinProfileError(_TYPE)
    return _check_type(key, column[2], None, collation)


def _mysql_keys(run, db, keys, source, target):
    if run("SELECT DATABASE()").scalar_one() != db:
        raise JoinProfileError(_UNSUPPORTED)
    params = {"db": db, "src": keys[0].table, "dst": keys[1].table}

    def check_tables():
        tables = run("""
            SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE, ENGINE
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = :db AND LOWER(TABLE_NAME) IN (LOWER(:src), LOWER(:dst))
            LIMIT 3
        """, params).all()
        if len(tables) != 2 or set(tables) != {
            (db, key.table, "BASE TABLE", "InnoDB") for key in keys
        }:
            raise JoinProfileError(_UNSUPPORTED)

    check_tables()
    # 持有两张表的元数据锁直至回滚，重新核对反射与上锁间发生的 DDL。
    run(f"SELECT COUNT(*) FROM {source}, {target} WHERE 1=0").scalar_one()
    check_tables()
    columns = run("""
        SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, CHARACTER_SET_NAME, COLLATION_NAME, EXTRA
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = :db AND TABLE_NAME IN (:src, :dst)
        ORDER BY TABLE_NAME, ORDINAL_POSITION
    """, params).all()
    types = []
    for key in keys:
        key.check_columns([c[1] for c in columns if c[0] == key.table])
        column = next(c for c in columns if c[:2] == (key.table, key.column))
        if re.search(r"(VIRTUAL|STORED) GENERATED|INVISIBLE", column[5], re.I):
            raise JoinProfileError(_OBJECT)
        types.append(_check_type(key, *column[2:5]))
    return types


def _read(conn, cfg, source, target, remaining_ms):
    mysql = cfg["dialect"] == "mysql"
    db, q = (cfg["database"], "`") if mysql else ("main", '"')
    src, dst = (f"{q}{db}{q}.{q}{k.table}{q}" for k in (source, target))
    sk, tk = f"s.{q}{source.column}{q}", f"t.{q}{target.column}{q}"

    def run(sql, params=None):
        remaining_ms()
        return conn.execute(text(sql), params or {})

    def set_limit():
        ms = remaining_ms()
        run("SET SESSION max_execution_time = :ms", {"ms": min(ms, existing_ms or ms)})

    if mysql:
        existing_ms, lock_seconds = run(
            "SELECT @@SESSION.max_execution_time, @@SESSION.lock_wait_timeout"
        ).one()
        if type(existing_ms) is not int or existing_ms < 0 or (
            type(lock_seconds) is not int or lock_seconds < 1
        ):
            raise JoinProfileError(_FAILED)
        set_limit()
        run("SET SESSION lock_wait_timeout = :seconds",
            {"seconds": min(lock_seconds, ceil(remaining_ms() / 1000))})
        run("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        run("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        left, right = _mysql_keys(run, db, (source, target), src, dst)
    else:
        run("PRAGMA query_only = ON")
        run("PRAGMA trusted_schema = OFF")
        run(f"PRAGMA busy_timeout = {remaining_ms()}")
        run("BEGIN")
        left, right = _sqlite_key(run, source), _sqlite_key(run, target)
    if left[1] != right[1] or not compatible_types(left[0], right[0]):
        raise JoinProfileError(_TYPE)

    if mysql:
        set_limit()
    totals = run(f"""
        SELECT COUNT(*), COUNT({tk}), COUNT(DISTINCT {tk}) FROM {dst} AS t
    """).one()
    # 两侧排除 NULL，按源行计数。目标键重复时也不会放大结果。
    if mysql:
        set_limit()
    rows = run(f"""
        SELECT COUNT(*), COUNT({sk}), COUNT(DISTINCT {sk}),
               COUNT(CASE WHEN {sk} IS NOT NULL AND {sk} NOT IN
                     (SELECT {tk} FROM {dst} AS t WHERE {tk} IS NOT NULL) THEN 1 END)
        FROM {src} AS s
    """).one()
    if any(type(n) is not int for n in (*rows, *totals)) or not (
        0 <= rows[2] <= rows[1] <= rows[0] and 0 <= rows[3] <= rows[1]
        and 0 <= totals[2] <= totals[1] <= totals[0]
    ):
        raise JoinProfileError(_FAILED)
    return JoinProfile(*rows[:3], *totals, rows[3])


def profile_join(
    config: dict, from_table: str, from_column: str, to_table: str, to_column: str, *,
    from_type: str | None = None, to_type: str | None = None,
    from_columns: Collection[str] | None = None, to_columns: Collection[str] | None = None,
    timeout_ms: int = 10_000,
) -> JoinProfile:
    """在单个只读快照核验所选键。只计非空的未匹配源行，不返回样本值。"""
    if type(timeout_ms) is not int or not 0 < timeout_ms <= 30_000:
        raise JoinProfileError("关联键验证的时限须为 1 至 30000 毫秒。")
    source = _Key(from_table, from_column, from_type, from_columns)
    target = _Key(to_table, to_column, to_type, to_columns)

    def query(cancelled):
        def expired():
            return cancelled.is_set() or monotonic() >= end

        def remaining_ms():
            if expired():
                raise TimeoutError
            return max(1, int((end - monotonic()) * 1000))

        cfg = normalize_connection(config)
        _check_names(cfg, source, target)
        sqlite = cfg["dialect"] == "sqlite"
        if sqlite and config.get("schema") not in (None, "", "main"):
            raise JoinProfileError(_UNSUPPORTED)
        engine = create_connection_engine(
            cfg, sqlite_read_only=sqlite, probe_timeout=ceil(remaining_ms() / 1000),
        )
        try:
            remaining_ms()
            with engine.connect() as conn:
                if sqlite:
                    driver = conn.connection.driver_connection
                    driver.set_progress_handler(expired, 1000)
                try:
                    return _read(conn, cfg, source, target, remaining_ms)
                finally:
                    if sqlite:
                        driver.set_progress_handler(None, 0)
                    conn.rollback()
        finally:
            engine.dispose()

    try:
        seconds = min(timeout_ms / 1000, remaining_seconds() or float("inf"))
        end = monotonic() + seconds
        return _calls.run(query, seconds)
    except JoinProfileError:
        raise
    except DeadlineCapacityError:
        raise JoinProfileError("关联键验证仍在运行，请稍后重试。") from None
    except TimeoutError:
        raise JoinProfileError(_TIMEOUT) from None
    except Exception as exc:
        cause = getattr(exc, "orig", exc)
        if getattr(cause, "sqlite_errorcode", None) in (5, 6, 9) or (
            cause.args and cause.args[0] in (1205, 1317, 3024)
        ):
            raise JoinProfileError(_TIMEOUT) from None
        raise JoinProfileError(_FAILED) from None
