"""用局部、只读的合成数据检查候选。无需连接业务库，也不接收参考查询或评测数据。"""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
import re
import sqlite3

import sqlglot
from sqlglot import exp, ErrorLevel
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from .candidate_plan import Candidate
from .join_repair import _NAME, _catalog
from .sqlite_simulation import emulate_full_join, emulate_global_having
from .validator import is_safe_read_query, validate_query_scope


@dataclass(frozen=True, slots=True)
class Observation:
    outcome: str
    columns: int = 0
    rows: tuple[tuple, ...] = ()


@dataclass(frozen=True, slots=True)
class Feedback:
    accept: bool
    original: str
    alternative: str
    evidence: str = ""


_FUNCTIONS = frozenset(
    "abs avg ntile cast coalesce count date datetime dense_rank first_value floor ifnull instr lag last_value "
    "lead length lower ltrim max min nullif rank replace round row_number rtrim strftime substr substring "
    "sum total trim upper like".split()
)


def _sample(name, column, i, fields):
    # 生成有重复、有缺失匹配、跨币种和并列值的小型关系。仅用列定义，忽略样本值和默认表达式。
    name = name.lower()
    n = i % 12
    kind = (column.get("column_type") or "").lower()
    # 一张宽表的一天包含不同维度行。全站值在同日相同，不同统计日可能同值。
    if {"stat_date", "global_order_cnt", "global_net_sales"} <= fields.keys():
        day = n // 2
        # 同日跨类目重复城市指标，或跨城市重复类目指标。其他日期也可恰好同额。
        city = 1 + (day + (n % 2 if day % 2 else 0)) % 3
        category = 1 + (day + (0 if day % 2 else n % 2)) % 3
        if name in ("city_code", "category_id"):
            return city if name == "city_code" else category
        if name in ("city_order_cnt", "category_order_cnt", "city_net_sales", "category_net_sales"):
            key = city if name.startswith("city") else category
            return (3, 5, 5)[key - 1] if name.endswith("_cnt") else (30, 65, 50)[key - 1]
        if name == "stat_date":
            return f"2024-{day // 3 + 1:02d}-{day % 3 + 1:02d}"
        if name == "global_order_cnt":
            return (3, 5, 5)[day % 3]
        if name == "global_buyer_cnt":
            return (3, 2, 4)[day % 3]
        if name == "global_net_sales":
            return (30, 65, 50)[day % 3]
    # 日报须在同一天出现并列值和第三档，才有机会发现漏掉每组名次上限。
    if {"dt", "order_cnt", "net_sales_amount"} <= fields.keys() and (
        "city_code" in fields or "category_id" in fields
    ):
        if name == "dt":
            return f"2024-01-{1 + n // 4 + int(n == 11):02d}"
        if name in ("city_code", "category_id"):
            return n % 4 + 1
        if name == "net_sales_amount":
            return (90, 50, 50, 10)[n % 4] + n // 4
    if name == "out_trans_no":
        return (None, "", str(i + 1))[n % 3]
    if name == "is_deleted":
        return int(n == 11)
    if name in ("dt", "create_time", "event_date", "refund_time", "register_time"):
        return f"2024-{1 + n // 6:02d}-{1 + 2 * ((n + 1) // 2):02d}"
    if name in ("account_no", "opposite_account_no", "target_id"):
        k = (n * 5 + 1) % 7 if name == "opposite_account_no" else n
        if name == "account_no" and "trans_no" in fields:
            k = n % 6
        return str(k + 1)
    if name == "user_id":
        return str(n // 2 + 1)
    if name in ("trans_no", "id", "refund_id"):
        return i + 1
    if name == "order_id":
        return n // 2 + 1 if "refund_id" in fields else n + 1
    if name == "currency_code":
        return "CNY" if n % 3 else "USD"
    if name == "fee_amount":
        return (0, 1, 2.5, 5, 5, 10, 0, 1.25, 3, 0, 10, 20)[n]
    if name == "trans_type":
        return (1, 2, 3, 4, 4, 3, 2, 1, 3, 3, 1, 4)[n]
    if name == "trans_status":
        return 2 if n % 5 else 3
    if name == "account_status":
        return int(n % 4 != 0)
    if name == "is_churned":
        return n % 2
    if name == "rfm_score":
        return 10 * n
    if name == "expire_time":
        return None if n % 2 else "2025-02-01"
    if name.endswith(("level", "_type", "_code", "_channel", "_id", "_scene")):
        return n % 3 + 1
    if re.search(r"char|text|string", kind):
        return f"v{n % 4}"
    if "amount" in name or "balance" in name:
        return (0, 10, 10, 40, 105, 1700, 40, 15)[n % 8]
    return (n // 2) % 4


def _alternate_sample(key, col, i, fields):
    """第二组反例打破角色、金额、时序及状态之间的偶然相关性。保持主键与外键取值域。"""
    if key in (
        "balance",
        "frozen_balance",
        "balance_after",
        "trans_amount",
        "actual_amount",
        "freeze_amount",
    ):
        offset = {
            "balance": 2,
            "frozen_balance": 5,
            "balance_after": 3,
            "trans_amount": 0,
            "actual_amount": 6,
            "freeze_amount": 1,
        }
        # 仅平移同一序列仍会让不同口径的 SUM 完全相同。
        value = (0, 16, 9, 23, 100, 18, 9, 1, 21, 0, 1001, 17)[(i + offset[key]) % 12]
        return max(0, value - offset[key])
    if "target_type" in fields and "target_id" in fields:
        if key == "create_time":
            return f"2024-01-{1 + (i // 6):02d} 18:00:00"
        if key == "target_id":
            # 让一个有多户和多种交易状态的用户重复上榜，暴露直接连接名单的重复计数。
            if i in (0, 7):
                return "1"
            return f"{12 - i:02d}"
    if key == "is_deleted":
        return int(i in (3, 10))
    if key in (
        "open_channel",
        "account_type",
        "risk_level",
        "trans_type",
        "pay_channel",
        "target_type",
    ):
        return (
            (3, 2, 1, 2, 1, 3, 1, 1, 2, 3, 2, 1)[(i + len(key)) % 12]
            if key != "trans_type"
            else (3, 4, 1, 3, 3, 2, 4, 4, 2, 3, 2, 1)[i]
        )
    if key == "goods_id" and {"order_id", "user_id"} <= fields.keys():
        return (1, 1, 2, 2, 3, 1, 1, 3, 2, 1, 3, 3)[i]
    if key == "gender" and re.search("char|text|string", col.get("column_type") or "", re.I):
        return ("F", "M")[i % 2]
    if key == "refund_time" and "dt" in fields and i % 3 == 0:
        return f"2024-03-{i + 1:02d} 03:20:00"
    # 加入第三种交易状态，令 “不是成功” 与 “失败” 在反例中可区分。
    if key == "trans_status" and i in (1, 7):
        return 1
    if key == "support_tickets":
        return (0, 7, 3, 1, 2, 0, 1, 0, 8, 5, 3, 2)[i]
    if key == "orders_30d":
        return (0, 0, 4, 1, 2, 2, 0, 0, 4, 3, 1, 2)[i]
    if key == "fee_amount":
        return (3, 0, 4, 0, 5, 6, 11, 10, 0, 0, 4, 12)[i]
    if key == "user_id" and "account_no" not in fields and "order_id" not in fields:
        return i + 1
    return _sample(key, col, i, fields)


def _date_boundary(*queries):
    """从受限只读 SQL 中定位日期边界。只返回日历值，不传递任何 SQL 文本。"""
    for query in queries:
        if query is None:
            continue
        for lit in query.find_all(sqlglot.exp.Literal):
            if lit.is_string and re.fullmatch(r"[1-9]\d{3}-\d{2}-\d{2}", lit.this):
                try:
                    day = date.fromisoformat(lit.this)
                    if day.year < 9999:
                        return day
                except ValueError:
                    continue


def _channel_values(*queries):
    """为分类字段保留匹配和不匹配行，只当作绑定参数写入合成库。"""
    exp = sqlglot.exp
    values = {}
    for query in queries:
        if query is None:
            continue
        for predicate in query.find_all(exp.EQ, exp.In):
            col = predicate.this
            if not isinstance(col, exp.Column) or col.name.lower() not in (
                "pay_channel",
                "open_channel",
                "currency_code",
                "goods_name",
                "category_name",
                "gender",
            ):
                continue
            for v in (
                predicate.expressions if isinstance(predicate, exp.In) else [predicate.expression]
            ):
                if (
                    isinstance(v, exp.Literal)
                    and v.is_string
                    and re.fullmatch(r"[\w-]{1,32}", v.this)
                ):
                    items = values.setdefault(col.name.lower(), [])
                    if len(items) < 4 and v.this not in items:
                        items.append(v.this)
    return values


def _create(conn, schema, names, variant=0, boundary=None, channels=None):
    tables, fields = _catalog(schema)
    if not names or len(names) > 8 or not names <= tables.keys():
        raise ValueError("来源不唯一")
    for name in sorted(names):
        columns = fields[name]
        if not (0 < len(columns) <= 160) or not all(_NAME.fullmatch(k) for k in [name, *columns]):
            raise ValueError("无法构造列")

        def decl(col):
            return (
                "TEXT"
                if re.search("text|char|date|string|time", col.get("column_type") or "", re.I)
                else "NUMERIC"
            )

        attributes = ", ".join(f'"{n}" {decl(col)}' for n, col in columns.items())
        conn.execute(f'CREATE TABLE "{name}" ({attributes})')
        markers = ",".join("?" for _ in columns)

        def raw_sample(key, col, i):
            if not variant:
                return _sample(key, col, i, columns)
            if channels and key in channels and decl(col) == "TEXT" and i % 3 != 2:
                return channels[key][(i // 3) % len(channels[key])]
            if boundary and key in (
                "create_time",
                "expire_time",
                "event_date",
                "refund_time",
                "dt",
                "stat_date",
            ):
                if key == "expire_time" and i % 5 == 0:
                    return None
                day = (boundary + timedelta(days=(i % 3) - 1)).isoformat()
                if key.endswith("_time"):
                    return day + (" 00:00:00", " 09:45:00", " 23:59:59")[i // 4]
                return day
            return _alternate_sample(key, col, i, columns)

        def sample(key, col, i):
            value = raw_sample(key, col, i)
            if (
                isinstance(value, str)
                and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)
                and re.fullmatch(r"datetime|timestamp", col.get("column_type") or "", re.I)
            ):
                return value + " 00:00:00"
            return value

        conn.executemany(
            f'INSERT INTO "{name}" VALUES ({markers})',
            (tuple(sample(key, col, i) for key, col in columns.items()) for i in range(12)),
        )
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA trusted_schema=OFF")

    def authorize(op, arg, function, db, source):
        if (
            op == sqlite3.SQLITE_SELECT
            or (op == sqlite3.SQLITE_READ and db in (None, "main") and (arg or "").lower() in names)
            or (op == sqlite3.SQLITE_FUNCTION and (function or "").lower() in _FUNCTIONS)
        ):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    conn.set_authorizer(authorize)
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16384)
    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 8192)
    conn.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 80)


def _day_intervals(tree, schema):
    """只在试算副本中转换 MySQL 整日偏移。日期与时间戳分开处理，不猜测派生列或月份。"""
    _, catalog = _catalog(schema)
    scopes = {id(scope.expression): scope for scope in traverse_scope(tree)}

    def date_function(value):
        if isinstance(value, (exp.Date, exp.TsOrDsToDate)):
            return "DATE"
        if not isinstance(value, exp.Column):
            return
        scope = scopes.get(id(value.find_ancestor(exp.Select)))
        while scope:
            relations = {k.lower(): source for k, (_, source) in scope.selected_sources.items()}
            owner = value.table.lower()
            if not owner and len(relations) != 1:
                return
            if owner and owner not in relations:
                scope = scope.parent
                continue
            table = relations[owner] if owner else next(iter(relations.values()))
            if not isinstance(table, exp.Table):
                return
            col = catalog[table.name.lower()].get(value.name.lower(), {})
            kind = (col.get("column_type") or "").lower()
            return {"date": "DATE", "datetime": "DATETIME", "timestamp": "DATETIME"}.get(kind)

    for expr in reversed(list(tree.find_all(exp.Add, exp.Sub, exp.DateAdd, exp.DateSub))):
        n = expr.expression
        if isinstance(expr, (exp.Add, exp.Sub)):
            if not isinstance(n, exp.Interval):
                continue
            unit = n.args.get("unit")
            n = n.this
        else:
            unit = expr.args.get("unit")
        fn = date_function(expr.this)
        if (
            not fn
            or unit is None
            or unit.name.upper() != "DAY"
            or not isinstance(n, exp.Literal)
            or not re.fullmatch(r"[0-9]{1,5}", n.this)
        ):
            return False
        days = int(n.this) * (-1 if isinstance(expr, (exp.Sub, exp.DateSub)) else 1)
        expr.replace(
            exp.Anonymous(
                this=fn, expressions=[expr.this.copy(), exp.Literal.string(f"{days:+d} days")]
            )
        )
    return tree.find(exp.Interval) is None


def _render(sql, dialect, tables, schema):
    if not sql or len(sql) > 4096 or not is_safe_read_query(sql, dialect):
        return None
    scope = validate_query_scope(
        sql, allowed_tables=list(tables), allowed_schemas=[], dialect=dialect
    )
    if not scope["valid"]:
        return None
    query = sqlglot.parse_one(sql, read=dialect)
    if query.find(exp.Placeholder, exp.Parameter) or any(
        c.args.get("recursive") for c in query.find_all(exp.With)
    ):
        return None
    # 只给两组反例定义相同的模拟系统日，不影响待交付 SQL 或真实执行时钟。
    simulation = query
    if query.find(sqlglot.exp.CurrentDate):
        simulation = query.copy()
        for clock in simulation.find_all(sqlglot.exp.CurrentDate):
            if clock.this is None:
                clock.replace(sqlglot.exp.Literal.string("2025-02-15"))
    if dialect == "mysql" and query.find(exp.Interval, exp.DateAdd, exp.DateSub):
        if simulation is query:
            simulation = query.copy()
        if not _day_intervals(simulation, schema):
            return None
    if sqlite3.sqlite_version_info < (3, 39, 0) and dialect in ("mysql", "hive"):
        simulation = emulate_global_having(simulation)
        if dialect == "hive" and any(j.side == "FULL" for j in simulation.find_all(exp.Join)):
            simulation = emulate_full_join(simulation)
    stmt = simulation.sql(dialect="sqlite", unsupported_level=ErrorLevel.RAISE)
    if not is_safe_read_query(stmt, "sqlite"):
        return None
    return stmt, set(scope["tables"]), query


def _observe(conn, stmt):
    remaining = 200

    def bounded():
        nonlocal remaining
        remaining -= 1
        return int(remaining <= 0)

    conn.set_progress_handler(bounded, 1000)
    try:
        cur = conn.execute(stmt)
        rows = cur.fetchmany(129)
        if len(rows) > 128:
            return Observation("truncated")
        return Observation("ok", len(cur.description), tuple(rows))
    except sqlite3.Error as exc:
        text = str(exc).lower()
        if "misuse of window" in text or "misuse of aliased window" in text:
            return Observation("window_scope")
        if "misuse of aggregate" in text or "misuse of aliased aggregate" in text:
            return Observation("aggregate_scope")
        if "no such column" in text or "ambiguous column" in text:
            return Observation("binding")
        return Observation("unsupported")
    finally:
        conn.set_progress_handler(None, 0)


def _constraints(query):
    # 同一个表达式有多种等价写法，结构差异只用于解释有数据见证的冲突。
    return (
        sum(1 for _ in query.find_all(exp.Join)),
        sum(1 for _ in query.find_all(exp.Group)),
        sum(1 for _ in query.find_all(exp.Window)),
        sum(1 for _ in query.find_all(exp.Distinct)),
    )


def compare_candidate(
    schema: dict,
    dialect: str,
    proposed: Candidate,
    original: str | None,
    *,
    allowed_tables: list[str],
    ordered=False,
    require_failure=False,
) -> Feedback:
    """原 SQL 必须已通过调用者的授权校验。这里只在临时库试算，执行失败不会降低校验要求。"""
    try:
        candidate = _render(proposed.sql, dialect, allowed_tables, schema)
        if not candidate:
            return Feedback(False, "skipped", "unsupported")
        base = _render(original, dialect, allowed_tables, schema) if original else None
        if original and not base:
            return Feedback(False, "unsupported", "skipped")
        names = candidate[1] | (base[1] if base else set())
        boundary = _date_boundary(base[2] if base else None, candidate[2])
        channels = _channel_values(candidate[2], base[2] if base else None)
        observations = []
        for variant in (0, 1):
            with closing(sqlite3.connect(":memory:", cached_statements=0)) as conn:
                _create(conn, schema, names, variant, boundary, channels)
                before = _observe(conn, base[0]) if base else Observation("unavailable")
                after = _observe(conn, candidate[0])
                if after.outcome != "ok" or after.columns != proposed.columns:
                    return Feedback(
                        False, before.outcome, after.outcome, "候选未通过试算或列数校验。"
                    )
                if before.outcome not in (
                    "ok",
                    "binding",
                    "window_scope",
                    "aggregate_scope",
                    "unavailable",
                ):
                    return Feedback(False, before.outcome, "ok")
                observations.append((before, after))
        if any(prior.outcome != "ok" for prior, _ in observations):
            if observations[0][0].outcome != observations[1][0].outcome:
                return Feedback(False, "unstable", "ok")
            return Feedback(True, before.outcome, "ok", "备选查询通过两组合成数据和结果列校验。")
        if require_failure:
            return Feedback(False, "ok", "ok")
        if before.columns != after.columns:
            return Feedback(True, "ok", "ok", "初稿输出列数与规划不一致。")
        differences = sum(
            (a.rows != b.rows) if ordered else (Counter(a.rows) != Counter(b.rows))
            for a, b in observations
        )
        if not differences:
            return Feedback(False, "ok", "ok", "两组合成数据均未发现差异。")
        reason = "两种计算结果不同。"
        if base[1] != candidate[1]:
            reason = "指标来源不同。"
        elif _constraints(base[2]) != _constraints(candidate[2]):
            reason = "关联、分组或窗口层次不同。"
        return Feedback(True, "ok", "ok", f"{differences} 组合成数据证实结果有差异。" + reason)
    except (
        SqlglotError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        sqlite3.Error,
        OverflowError,
        RecursionError,
    ):
        return Feedback(False, "skipped", "unsupported")


def probe(schema, dialect, sql, allowed_tables):
    """只返回执行类别与列数。生成反馈时不得带上任何结果行或引擎报错原文。"""
    try:
        query = _render(sql, dialect, allowed_tables, schema)
        if not query:
            return Observation("skipped")
        with closing(sqlite3.connect(":memory:", cached_statements=0)) as conn:
            _create(conn, schema, query[1])
            result = _observe(conn, query[0])
            return Observation(result.outcome, result.columns)
    except (
        SqlglotError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        sqlite3.Error,
        OverflowError,
        RecursionError,
    ):
        return Observation("skipped")
