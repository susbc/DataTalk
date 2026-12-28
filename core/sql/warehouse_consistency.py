"""根据用户指定的时间关系、计数对象与来源，核对报表 SQL 的作用域和去重层次。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from ..chain.reporting_intent import ReportingIntent, reporting_intent
from .business_conditions import _conjuncts
from .column_binding import validate_column_bindings
from .entity_repair import _field
from .join_repair import _NAME, _catalog, _same_namespace
from .metric_repair import _distinct_arg
from .path_repair import _KEY, _base, _link, _owns, _valid_path
from .role_scope_repair import _kind, _meta
from .rollup_repair import _NUMBER, _restricted
from .series_repair import _plain
from .source_repair import _same_field
from .validator import internal_tables
from .warehouse_repair import (
    _CATEGORY,
    _ITEM,
    _ORDER,
    _PERSON,
    _belongs,
    _direct_table,
    _group,
    _ordered,
)


def _safe_sources(schema, tables, fields, names, dialect, layers=()):
    if not names or names & internal_tables(dialect):
        return False
    if any(
        not _NAME.fullmatch(name) or not fields.get(name) or _restricted(fields[name])
        for name in names
    ):
        return False
    # 只在纠正表来源时区分图谱 ID 中的数仓层次与数据源。映射不能跨连接、
    # catalog 或显式 schema。最终联表仍按原规则检查完整的物理路径。
    identities = [str(tables[n].get("table_id") or "").startswith("table:") for n in names]
    if layers and any(identities) and not all(identities):
        return False
    rows = [schema]
    for name in names:
        for row in (tables[name], *fields[name].values()):
            tid = row.get("table_id")
            if (
                layers
                and dialect == "hive"
                and isinstance(tid, str)
                and tid.startswith("table:hive:")
            ):
                m = re.fullmatch(r"(table:hive:[^:]+):(ods|dwm|ads|dws)\.([a-zA-Z0-9_]+)", tid)
                if not (
                    m
                    and m[2] in layers
                    and m[3].lower() == name
                    and (m[2] == "ods" or name.startswith(m[2] + "_"))
                ):
                    return False
                row = dict(row, table_id=f"{m[1]}:reporting_layer.{name}")
            rows.append(row)
    return _same_namespace(rows)


def _same_key(node, left, right, key):
    return isinstance(node, exp.EQ) and {node.this, node.expression} == {
        exp.column(key, table=left),
        exp.column(key, table=right),
    }


def _raw_edge(left, right, fields, label):
    """只接受单个、同类型且业务含义一致的业务键。"""
    key = _link(left, right, fields)
    if (
        key
        and _owns(left, fields[left], key)
        and all(re.fullmatch(label, _meta(fields[n], key), re.I) for n in (left, right))
    ):
        return key


def _distinct(value):
    return exp.Count(this=exp.Distinct(expressions=[value]), big_int=True)


def _extreme(q, plan, fields):
    """极值和达到极值的日子分别计算。跨事件比较先保留主体的全部候选行。"""
    if (
        not _plain(q, {"group", "joins", "having", "order"})
        or len(q.selects) < 3
        or q.find(exp.Subquery)
    ):
        return
    *dims, best, when = [p.unalias() for p in q.selects]
    if (
        not all(isinstance(k, exp.Column) for k in dims)
        or not _group(q, dims)
        or not _ordered(q, dims)
        or not isinstance(best, exp.Min if plan.extreme == "min" else exp.Max)
        or not isinstance(best.this, exp.Column)
        or not isinstance(when, exp.Min if plan.occurrence == "first" else exp.Max)
    ):
        return
    source = q.args["from_"].this
    table, alias = source.name.lower(), source.alias_or_name
    cols = fields[table]
    joins = q.args.get("joins") or ()
    after = plan.event_relation == "after_refund"
    metric = best.this
    if isinstance(when.this, exp.Case):
        case = when.this
        if (
            case.this
            or len(case.args["ifs"]) != 1
            or not isinstance(case.args.get("default"), (exp.Null, type(None)))
        ):
            return
        branch = case.args["ifs"][0]
        stamp = branch.args["true"]
        expected = stamp > best if after else metric.eq(best)
        if branch.this != expected:
            return
    elif not after and isinstance(when.this, exp.Column):
        stamp = when.this
    else:
        return
    if (
        not isinstance(stamp, exp.Column)
        or any(c.table not in {"", alias} for c in [*dims, stamp])
        or len({x.name.lower() for x in [*dims, metric, stamp]}) != len(dims) + 2
        or not re.match(r"STRING|VARCHAR|CHAR|DATE|TIMESTAMP", _kind(cols, stamp.name))
    ):
        return
    if after:
        if len(joins) != 1 or len(dims) != 1 or not _belongs(dims[0], cols, _PERSON):
            return
        join = joins[0]
        peer = join.this
        key = _raw_edge(table, peer.name.lower(), fields, _ORDER)
        if (
            not key
            or not _same_key(join.args["on"], alias, peer.alias_or_name, key)
            or join.side not in {"", "LEFT"}
            or stamp.table != alias
            or metric.table != peer.alias_or_name
            or not _belongs(metric, fields[peer.name.lower()], r"退款(?:时间|时刻)")
            or not _belongs(stamp, cols, r"(?:下单|订单创建)(?:时间|时刻)")
            or _kind(fields[peer.name.lower()], metric.name) != _kind(cols, stamp.name)
        ):
            return
        if (having := q.args.get("having")) and having.this != exp.not_(best.is_(exp.Null())):
            return
        # 只取有退款的订单会漏掉之后未退款的下一单。
        join.set("side", "LEFT")
        join.set("kind", None)
    elif (
        joins
        or q.args.get("having")
        or metric.table not in {"", alias}
        or not _NUMBER.match(_kind(cols, metric.name))
        or not re.search(r"日期|统计日|时间|时刻", _meta(cols, stamp.name))
    ):
        return
    position = "partition_extreme"
    if position in cols or any(p.alias.lower() == position for p in q.selects):
        return
    window = exp.Window(this=best.copy(), over="OVER", partition_by=[c.copy() for c in dims])
    inner = exp.select(*(c.copy() for c in [*dims, metric, stamp]), window.as_(position)).from_(
        source.copy()
    )
    if joins:
        inner.set("joins", [j.copy() for j in joins])
    q.set("joins", None)
    q.set("from_", exp.From(this=inner.subquery(alias)))
    # 内层不保留重复列名，每个外层投影都只读该派生表。
    if after:
        metric.set("table", exp.to_identifier(alias))
    threshold = exp.column(position, table=alias)
    test = stamp.copy() > threshold if after else metric.copy().eq(threshold)
    when.set("this", exp.case().when(test, stamp.copy()))
    if after:
        q.set("having", exp.Having(this=exp.not_(when.copy().is_(exp.Null()))))
    return "先按主体计算极值，再在满足比较条件的明细上确定对应日期，避免同层嵌套聚合。"


def _underlying(expr):
    if isinstance(expr, exp.Cast) and expr.to.is_type(
        exp.DataType.Type.DOUBLE, exp.DataType.Type.FLOAT
    ):
        return expr.this
    return expr


def _order_rate(q, schema, tables, fields, dialect):
    """计退款订单占比时，买家和全部订单来自订单；分子、分母都按订单键去重。"""
    if (
        not _plain(q, {"joins", "group", "order"})
        or len(q.selects) != 4
        or len(q.args.get("joins") or ()) != 1
        or q.find(exp.Subquery)
    ):
        return
    join = q.args["joins"][0]
    left, right = q.args["from_"].this, join.this
    a, b = left.alias_or_name, right.alias_or_name
    buyer, total, refunded, rate = [p.unalias() for p in q.selects]
    if (
        join.side != "LEFT"
        or not isinstance(buyer, exp.Column)
        or buyer.table not in {a, b}
        or not _group(q, [buyer])
        or not _ordered(q, [buyer])
        or not all(isinstance(c, exp.Count) for c in (total, refunded))
        or not isinstance(rate, exp.Div)
    ):
        return
    denominator = rate.expression
    if isinstance(denominator, exp.Nullif) and denominator.expression == exp.Literal.number(0):
        denominator = denominator.this
    numerator = _underlying(rate.this)
    if isinstance(numerator, exp.Mul) and numerator.this == exp.Literal.number("1.0"):
        numerator = numerator.expression
    if denominator != total or numerator != refunded:
        return
    original, refund = left.name.lower(), right.name.lower()
    detail = fields[refund]
    key = _field(detail, rf"^{_ORDER}$")
    refund_id = _field(detail, r"^退款(?:单|流水)?(?:ID|编号|号)$")
    if (
        not key
        or not refund_id
        or not _same_key(join.args["on"], a, b, key)
        or not _belongs(buyer, fields[original], _PERSON)
        or buyer.name in detail
    ):
        return
    if (_distinct_arg(total) or total.this) != exp.column(key, table=a) or (
        _distinct_arg(refunded) or refunded.this
    ) not in {exp.column(key, table=b), exp.column(refund_id, table=b)}:
        return
    raw = original
    if key not in fields[original]:
        if (
            not left.alias
            or not _field(fields[original], r"^订单(?:总)?数$")
            or any(
                (relationship.get(k) or "").lower() == original
                for relationship in schema.get("relationships", ())
                for k in ("from_table", "to_table")
            )
        ):
            return
        candidates = [
            n
            for n, cols in fields.items()
            if _base(n, cols)
            and _same_field(cols, fields[original], buyer.name)
            and _raw_edge(n, refund, fields, _ORDER) == key
            and _safe_sources(
                schema, tables, fields, {original, n, refund}, dialect, ("ods", "dwm")
            )
        ]
        if len(candidates) != 1:
            return
        raw = candidates[0]
    if _raw_edge(raw, refund, fields, _ORDER) != key or not _valid_path(
        schema, tables, fields, {raw, refund}, dialect
    ):
        return
    left.set("this", exp.to_identifier(tables[raw]["table_name"]))
    dimensions = [buyer, *q.args["group"].expressions]
    if order := q.args.get("order"):
        dimensions.extend(x.this for x in order.expressions)
    for c in dimensions:
        c.set("table", exp.to_identifier(a))
    if isinstance(rate.this, exp.Count):
        rate.set("this", exp.Mul(this=exp.Literal.number("1.0"), expression=rate.this.copy()))
    for counter in q.find_all(exp.Count):
        if counter == total:
            counter.replace(_distinct(exp.column(key, table=a)))
        elif counter == refunded:
            counter.replace(_distinct(exp.column(key, table=b)))
    return "用含订单键的原始订单确定买家范围，对全部订单和退款订单分别去重，保留未退款买家。"


def _daily(q, plan, schema, tables, fields, dialect):
    """只在已有表缺失目标指标且唯一一张日表同时吻合维度、日期、指标时换源。"""
    if (
        not _plain(q, {"where", "group", "having", "order"})
        or len(q.selects) != 3
        or q.find(exp.Subquery)
        or not q.args.get("having")
    ):
        return
    source = q.args["from_"].this
    original = source.name.lower()
    old = fields[original]
    dim, days, daily = [s.unalias() for s in q.selects]
    date = _distinct_arg(days)
    aggregate = daily.this if isinstance(daily, exp.Round) else daily
    if not isinstance(aggregate, exp.Avg):
        return
    measure = _underlying(aggregate.this)
    threshold = q.args["having"].this
    if (
        not _belongs(
            dim, old, _CATEGORY if plan.day_dimension == "类目" else r"城市(?:ID|编码|编号)"
        )
        or not _belongs(date, old, r"统计日(?:期)?")
        or not isinstance(measure, exp.Column)
        or measure.name in old
        or not _group(q, [dim])
        or not isinstance(threshold, (exp.GT, exp.GTE))
        or threshold.this != days
        or not isinstance(threshold.expression, exp.Literal)
        or not threshold.expression.is_int
        or q.args.get("where")
        and q.args["where"].this != exp.not_(dim.is_(exp.Null()))
        or not _ordered(q, [dim, exp.column(q.selects[-1].alias)] if q.selects[-1].alias else [dim])
    ):
        return
    metric_label = (
        r"(?:购买用户数|买家数|购买人数|购买者数)" if plan.daily_measure == "buyers" else r"订单数"
    )
    possible = []
    for name, cols in fields.items():
        if (
            not _same_field(old, cols, dim.name)
            or not _belongs(measure, cols, metric_label)
            or not _NUMBER.match(_kind(cols, measure.name))
            or {c for c in cols if _KEY.fullmatch(c)} != {dim.name}
            or not _safe_sources(schema, tables, fields, {original, name}, dialect, ("ads", "dws"))
        ):
            continue
        dates = [c for c in cols if c == "dt" or re.fullmatch("统计日期?", _meta(cols, c))]
        if len(dates) == 1 and _kind(cols, dates[0]) == _kind(old, date.name):
            possible.append((name, dates[0]))
    if len(possible) != 1:
        return
    name, key = possible[0]
    source.set("this", exp.to_identifier(tables[name]["table_name"]))
    prior_date = date.name
    for c in q.find_all(exp.Column):
        if c.name == prior_date:
            c.set("this", exp.to_identifier(key))
    if daily != aggregate:
        daily.replace(aggregate.copy())
    return "从唯一匹配维度和指标的日表取值，按该表日期计天数，对日报值直接求平均。"


def _repeat(q, plan, fields):
    """按商品和买家统计活跃天数，不在同一天的记录中验证跨日条件。"""
    if (
        not _plain(q, {"joins", "group", "order"})
        or len(q.selects) != 4
        or len(q.args.get("joins") or ()) != 1
    ):
        return
    join = q.args["joins"][0]
    facts, items = q.args["from_"].this, join.this
    events, goods = facts.name.lower(), items.name.lower()
    a, b = facts.alias_or_name, items.alias_or_name
    sku, title, buyers, repeated = [s.unalias() for s in q.selects]
    member = _distinct_arg(buyers)
    key = _raw_edge(goods, events, fields, _ITEM)
    if (
        not key
        or join.side
        or not _group(q, [sku, title])
        or not _ordered(q, [sku, title])
        or sku not in (exp.column(key, table=a), exp.column(key, table=b))
        or not _belongs(title, fields[goods], r"(?:商品|产品|物品)(?:名|名称)")
        or title.table != b
        or not _belongs(member, fields[events], _PERSON)
        or member.table != a
    ):
        return
    case = repeated.this if isinstance(repeated, exp.Sum) else _distinct_arg(repeated)
    if not isinstance(case, exp.Case) or case.this or len(case.args["ifs"]) != 1:
        return
    branch = case.args["ifs"][0]
    if isinstance(repeated, exp.Sum):
        if case.args.get("default") != exp.Literal.number(0) or branch.args[
            "true"
        ] != exp.Literal.number(1):
            return
    elif branch.args["true"] != member or not isinstance(
        case.args.get("default"), (exp.Null, type(None))
    ):
        return
    predicate = branch.this
    if (
        not isinstance(predicate, exp.In)
        or predicate.this != member
        or not isinstance(predicate.args.get("query"), exp.Subquery)
    ):
        return
    sub = predicate.args["query"].this
    if (
        not isinstance(sub, exp.Select)
        or not _plain(sub, {"where", "group", "having"})
        or not sub.args.get("from_")
        or not sub.args.get("having")
        or not sub.args.get("where")
    ):
        return
    nested = sub.args["from_"].this
    peer = nested.alias_or_name
    person = exp.column(member.name, table=peer)
    lower = sub.args["having"].this
    if (
        nested.name != facts.name
        or peer.lower() in (a.lower(), b.lower())
        or sub.selects != [person]
        or not _group(sub, [person])
        or not isinstance(lower, (exp.GTE, exp.GT))
        or lower.expression != exp.Literal.number(plan.repeat_days - int(isinstance(lower, exp.GT)))
    ):
        return
    day = _distinct_arg(lower.this)
    requested = (
        plan.date_key if plan.date_key == "dt" else _field(fields[events], r"^(?:下单|订单)日期$")
    )
    if (
        not requested
        or day != exp.column(requested, table=peer)
        or not _kind(fields[events], day.name)
    ):
        return
    for expression, other in [(join.args["on"], b), (sub.args["where"].this, peer)]:
        terms = list(_conjuncts(expression))
        if not any(_same_key(t, a, other, key) for t in terms) or not all(
            _same_key(t, a, other, key) or _same_key(t, a, other, day.name) for t in terms
        ):
            return
    days = "distinct_days"
    if days in fields[events]:
        return
    product = exp.column(key, table=peer)
    inside = (
        exp.select(product, person, lower.this.copy().as_(days))
        .from_(nested.copy())
        .group_by(product, person)
    )
    q.set("from_", exp.From(this=inside.subquery(a)))
    join.set("on", exp.column(key, table=a).eq(exp.column(key, table=b)))
    matches = exp.column(days, table=a) >= plan.repeat_days
    repeated.replace(_distinct(exp.case().when(matches, member.copy())))
    return "先按商品和买家去重统计下单日期，商品资料仅按业务键关联，再按商品统计购买及达标人数。"


def _apply(q, plan, schema, dialect):
    if (
        not isinstance(q, exp.Select)
        or not q.args.get("from_")
        or not q.args.get("group")
        or q.find(
            exp.CTE,
            exp.SetOperation,
            exp.Hint,
            exp.Into,
            exp.Window,
            exp.Limit,
            exp.Offset,
            exp.Lock,
        )
        or any(
            n.comments
            or isinstance(n, exp.Identifier)
            and (n.quoted or not _NAME.fullmatch(n.name))
            for n in q.walk()
        )
        or any(c.db or c.catalog for c in q.find_all(exp.Column))
    ):
        return
    tables, fields = _catalog(schema)
    sources = list(q.find_all(exp.Table))
    names = {t.name.lower() for t in sources}
    if (
        not all(_direct_table(t) for t in sources)
        or not _safe_sources(
            schema, tables, fields, names, dialect, ("ods", "dwm") if plan.rate_entity else ()
        )
        or len({t.alias_or_name.lower() for t in sources}) != len(sources)
        or any(
            not _direct_table(s.args["from_"].this)
            for s in q.find_all(exp.Select)
            if s.args.get("from_")
        )
        or any(
            not _direct_table(j.this)
            or not j.args.get("on")
            or j.kind not in {"", "INNER", "OUTER"}
            or j.method
            or j.side not in ("", "LEFT")
            or j.kind == "OUTER"
            and j.side != "LEFT"
            or any(v and k not in ("this", "on", "kind", "side") for k, v in j.args.items())
            for j in q.find_all(exp.Join)
        )
    ):
        return
    if plan.rate_entity == "order":
        return _order_rate(q, schema, tables, fields, dialect)
    if plan.day_dimension:
        return _daily(q, plan, schema, tables, fields, dialect)
    if (plan.repeat_days or plan.event_relation == "after_refund") and not _valid_path(
        schema, tables, fields, names, dialect
    ):
        return
    if plan.event_relation:
        return _extreme(q, plan, fields)
    if plan.repeat_days:
        return _repeat(q, plan, fields)


def repair_reporting(
    sql: str, question: str, dialect: str, schema_info: dict
) -> tuple[str, list[str]]:
    """只返回可重解析且字段归属完整的候选，调用方仍须执行统一的权限和语法检查。"""
    if not sql or not schema_info or dialect not in {"hive", "mysql", "sqlite", "spark"}:
        return sql, []
    plan = reporting_intent(question)
    if plan == ReportingIntent():
        return sql, []
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1:
            return sql, []
        original = statements[0]
        query = original.copy()
        note = _apply(query, plan, schema_info, dialect)
        if note and query != original:
            fixed = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse(fixed, read=dialect) == [query] and not validate_column_bindings(
                fixed, schema_info, dialect
            ):
                return fixed, [note]
    except (ValueError, SqlglotError, RecursionError, TypeError, AttributeError, KeyError):
        pass
    return sql, []
