"""核对单个统计指标与问句的比较、时序和口径，不移除范围限制。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from ..chain.analytical_intent import AnalyticalIntent, analytical_intent, normalize_report
from ..chain.query_contract import query_contract
from ..chain.semantic_terms import concept_text
from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .column_binding import validate_column_bindings
from .contract_repair import _activity, _numeric, _optional
from .entity_repair import _field
from .join_repair import _NAME, _SCOPE, _catalog, _same_namespace
from .metric_repair import _distinct_arg
from .path_repair import _KEY
from .role_scope_repair import _kind, _meta
from .rollup_repair import _NUMBER
from .series_repair import _plain
from .source_repair import _same_field
from .validator import internal_tables
from .warehouse_consistency import _safe_sources, _same_key, repair_reporting
from .warehouse_repair import _CATEGORY, _PERSON, _belongs, _direct_table, _group, _ordered


_BALANCE = r"(?:当前)?(?:可用)?余额"
_ACCOUNT = r"(?:资金)?(?:账号|账户号)(?:[（(](?:全局)?唯一(?:键)?[）)])?"


def _fraction(q, cols):
    """CASE 判零并不能保证整值的 DECIMAL 在所有执行器中都做小数除法。"""
    divisions = list(q.find_all(exp.Div))
    if len(divisions) != 1 or not _plain(q, {"where", "group", "having", "order"}):
        return
    ratio = divisions[0]
    if ratio.find_ancestor(
        exp.Cast, exp.Round, exp.Floor, exp.Ceil, exp.Order, exp.Having, exp.Where
    ):
        return
    left, right = ratio.this, ratio.expression
    if isinstance(left, exp.Cast) and left.to.is_type(exp.DataType.Type.DECIMAL):
        left = left.this
    if isinstance(right, exp.Nullif) and right.expression == exp.Literal.number(0):
        right = right.this
    if (
        not isinstance(left, exp.Sum)
        or not isinstance(right, exp.Sum)
        or not _numeric(cols, right.this)
        or not isinstance(left.this, exp.Case)
        or len(left.this.args["ifs"]) != 1
        or left.this.args["ifs"][0].args["true"] != right.this
        or left.this.args.get("default") != exp.Literal.number(0)
        or not any(p.unalias() == right for p in q.selects)
    ):
        return
    ratio.set("this", exp.Mul(this=exp.Literal.number("1.0"), expression=ratio.this.copy()))
    return "金额占比在除法前将分子提升为小数，原分组、条件、精度和分母判零方式不变。"


def _nearest(q, fields, plan, question, schema):
    """按同一维度寻找严格相邻的余额。账号不同不等于余额更高或更低。"""
    if (
        not _plain(q, {"joins", "where", "group", "order"})
        or len(q.args.get("joins") or ()) != 1
        or len(q.selects) != 3
    ):
        return
    source = q.args["from_"].this
    join = q.args["joins"][0]
    if (
        join.side != "LEFT"
        or join.method
        or join.kind not in {"", "OUTER"}
        or not join.args.get("on")
        or join.this.name.lower() != source.name.lower()
    ):
        return
    a, b = source.alias_or_name, join.this.alias_or_name
    cols = fields[source.name.lower()]
    key, balance, candidate = (s.unalias() for s in q.selects)
    higher = plan.comparison == "higher"
    if (
        a.lower() == b.lower()
        or not _belongs(key, cols, _ACCOUNT)
        or not _unique_key(cols, key.name.lower())
        or not _belongs(balance, cols, _BALANCE)
        or not _NUMBER.match(_kind(cols, balance.name))
        or not key.table == balance.table == a
        or not _group(q, [key, balance])
        or not isinstance(candidate, exp.Min if higher else exp.Max)
    ):
        return
    peer = exp.column(balance.name, table=b)
    comparisons = list(_conjuncts(join.args["on"]))
    target = candidate.this
    if isinstance(target, exp.Case):
        if (
            target.this
            or len(target.args["ifs"]) != 1
            or not isinstance(target.args.get("default"), (exp.Null, type(None)))
        ):
            return
        branch = target.args["ifs"][0]
        comparisons.extend(_conjuncts(branch.this))
        target = branch.args["true"]
    if target != peer:
        return
    dimensions = [_field(cols, r"^开户渠道"), _field(cols, r"^(?:账户)?币种")]
    if not all(d and any(_same_key(t, a, b, d) for t in comparisons) for d in dimensions):
        return
    condition = peer > balance if higher else peer < balance
    if any(
        node.name.lower() == balance.name.lower()
        for t in comparisons
        if t != condition
        for node in t.find_all(exp.Column)
    ):
        return
    # 主体和候选可能分别使用口语和正式表达，两者都明确要求有效时才传播删除条件。
    contract = query_contract(re.sub(r"没(?:有)?删掉的(?=(?:资金)?账户)", "未删除的", question))
    # 仅在问句明确要求保留无匹配主体时，将已核准的严格余额比较移入 ON。
    # 其余右表谓词仍由 _optional 逐项证明。OR、非严格比较或反向条件不得拆分。
    where = q.args.get("where")
    if where and contract.preserve and not contract.exclude_matches:
        terms = list(_conjuncts(where.this))
        reverse = balance < peer if higher else balance > peer
        moved = [t for t in terms if t == condition or t == reverse]
        if len(moved) == 1:
            rest = [t for t in terms if t is not moved[0]]
            q.set("where", exp.Where(this=exp.and_(*rest)) if rest else None)
            if condition not in comparisons:
                join.set("on", exp.and_(join.args["on"], condition))
                comparisons.append(condition)
    _optional(q, fields, contract, concept_text(question))
    if contract.all_scopes:
        _activity(q, fields, schema)
    where = q.args.get("where")
    if where and any(c.table != a for c in where.find_all(exp.Column)):
        return
    if condition not in comparisons:
        join.set("on", exp.and_(join.args["on"], condition))
    return "先在同渠道、同币种的候选中严格比较两户余额，再取相邻值。右表限制放在关联条件中，保留无匹配账户。"


def _running(q, cols):
    if not _plain(q, {"where", "order"}):
        return
    windows = list(q.find_all(exp.Window))
    if len(windows) != 1:
        return
    window = windows[0]
    order = window.args.get("order")
    parts = window.args.get("partition_by") or []
    stamp = _field(cols, r"^(?:账户)?(?:开户|创建)(?:日期|时间|时刻)$")
    if (
        not isinstance(window.this, exp.Sum)
        or not _belongs(window.this.this, cols, _BALANCE)
        or not stamp
        or not re.match("DATETIME|TIMESTAMP|DATE", _kind(cols, stamp))
        or len(parts) not in (1, 2)
        or not isinstance(parts[0], exp.Column)
        or not _meta(cols, parts[0].name).startswith(("币种", "账户币种"))
        or not order
        or len(order.expressions) not in (1, 2)
        or any(o.args.get("desc") for o in order.expressions)
    ):
        return
    account = order.expressions[-1].this
    if (
        not _belongs(account, cols, _ACCOUNT)
        or not _unique_key(cols, account.name.lower())
        or not any(s.unalias() == account for s in q.selects)
        or window.args.get("alias")
    ):
        return
    spec = exp.WindowSpec(kind="ROWS", start="UNBOUNDED", start_side="PRECEDING", end="CURRENT ROW")
    if window.args.get("spec") and window.args["spec"] != spec:
        return
    first = exp.Ordered(this=exp.column(stamp, table=account.table or None), nulls_first=True)
    if len(parts) == 2 and parts[1] != account:
        return
    if len(order.expressions) == 2:
        if order.expressions[0].this != first.this or len(parts) == 1:
            return
    else:
        order.set("expressions", [first, order.expressions[0].copy()])
    if len(parts) == 2:
        # 唯一账号放在分区中会让每行自成一组，无法累计此前开户账户的余额。
        window.set("partition_by", [parts[0].copy()])
    if not window.args.get("spec"):
        window.set("spec", spec)
    return "累计窗口先按开户时间升序，再用唯一账号打破并列，逐行累计到当前账户。"


def _raw_group(q, cols):
    """已有原始标记时，只删除其对应的冗余文字描述，不影响统计范围或分组。"""
    group = q.args.get("group")
    if (
        not _plain(q, {"group", "order", "where"})
        or not group
        or len(group.expressions) not in (1, 2)
    ):
        return
    labels = [s for s in q.selects if isinstance(s.unalias(), exp.Case) and s.alias]
    if len(labels) != 1 or labels[0].alias.lower() in cols:
        return
    label = labels[0]
    case = label.unalias()
    if case.this or len(case.args["ifs"]) != 1:
        return
    test = case.args["ifs"][0]
    terms = [test.args["true"], case.args.get("default")]
    if not all(isinstance(v, exp.Literal) and v.is_string for v in terms) or not any(
        "流失" in v.name for v in terms
    ):
        return
    if not isinstance(test.this, exp.EQ) or test.this.expression not in (
        exp.Literal.number(0),
        exp.Literal.number(1),
    ):
        return
    flag = test.this.this
    if (
        not isinstance(flag, exp.Column)
        or flag.name.lower() not in cols
        or not (
            flag.name.lower() in {"is_churned", "churn_flag"}
            or re.search("流失", _meta(cols, flag.name))
        )
        or not _ordered(q, [exp.column(label.alias), flag])
        or any(
            not isinstance(
                s.unalias(), (exp.Count, exp.Sum, exp.Avg, exp.Div, exp.Column, exp.Cast)
            )
            for s in q.selects
            if s != label
        )
    ):
        return
    if any(s.unalias() == flag for s in q.selects):
        if set(group.expressions) not in ({exp.column(label.alias), flag}, {case, flag}):
            return
        label.pop()
    else:
        if group.expressions not in ([case], [exp.column(label.alias)]):
            return
        label.set("this", flag.copy())
    group.set("expressions", [flag.copy()])
    for term in q.args["order"].expressions if q.args.get("order") else ():
        if term.this == exp.column(label.alias):
            term.set("this", case.copy())
    return "按原始流失标记分组并返回标记，移除同一标记的额外文字列，保留排序含义。"


def _daily(q, plan, schema, tables, fields, dialect):
    if (
        not _plain(q, {"group", "having", "order"})
        or not q.args.get("group")
        or len(q.args["group"].expressions) != 1
    ):
        return
    source = q.args["from_"].this
    old = source.name.lower()
    dim = q.args["group"].expressions[0]
    picks = [s.unalias() for s in q.selects]
    counts = [s for s in picks if isinstance(s, exp.Count)]
    metrics = [s for s in picks if isinstance(s, (exp.Avg, exp.Min, exp.Max))]
    if (
        len(counts) != 1
        or dim not in picks
        or len(picks) != 2 + len(metrics)
        or not any(isinstance(m, exp.Avg) for m in metrics)
        or not any(isinstance(m, (exp.Min, exp.Max)) for m in metrics)
        or not _belongs(
            dim,
            fields[old],
            _CATEGORY if plan.daily_dimension == "类目" else r"城市(?:ID|编码|编号)",
        )
        or not _ordered(q, [dim] + [exp.column(s.alias) for s in q.selects if s.alias])
    ):
        return
    days = counts[0]
    date = _distinct_arg(days)
    measure = metrics[0].this
    if (
        not isinstance(date, exp.Column)
        or not isinstance(measure, exp.Column)
        or any(m.this != measure for m in metrics)
        or not (
            _belongs(date, fields[old], r"统计日(?:期)?")
            or date.name.lower() in {"dt", "ds"}
            and date.name in fields[old]
        )
    ):
        return
    label = r"(?:购买用户数|买家数|购买人数)" if plan.daily_measure == "买家数" else "订单数"
    prefix = "(?:类目|品类)" if plan.daily_dimension == "类目" else "城市"
    # 若生成器已写出了目标日报的列名，要求其与候选表上的唯一度量精确对应。
    missing = measure.name.lower() not in fields[old]
    if not missing and not _belongs(measure, fields[old], rf"(?:{prefix})?{label}"):
        return
    if having := q.args.get("having"):
        threshold = having.this
        if (
            not isinstance(threshold, (exp.GT, exp.GTE))
            or threshold.this != days
            or not isinstance(threshold.expression, exp.Literal)
            or not threshold.expression.is_int
            or int(threshold.expression.name) + int(isinstance(threshold, exp.GT))
            not in (1, plan.minimum_days)
        ):
            return
    candidates = []
    for name, cols in fields.items():
        metric = _field(cols, rf"^{label}$")
        dates = [c for c in cols if c in {"dt", "ds"} or re.fullmatch("统计日期?", _meta(cols, c))]
        if (
            metric
            and (not missing or metric == measure.name.lower())
            and _NUMBER.match(_kind(cols, metric))
            and _same_field(fields[old], cols, dim.name)
            and {c for c in cols if _KEY.fullmatch(c)} == {dim.name}
            and _safe_sources(schema, tables, fields, {name, old}, dialect, ("ads", "dws"))
            and len(dates) == 1
            and _kind(cols, dates[0]) == _kind(fields[old], date.name)
        ):
            candidates.append((name, metric, dates[0]))
    if len(candidates) != 1:
        return
    name, metric, day = candidates[0]
    if old != name and not source.alias and any(c.table for c in q.find_all(exp.Column)):
        return
    source.set("this", exp.to_identifier(tables[name]["table_name"]))
    for m in metrics:
        m.this.set("this", exp.to_identifier(metric))
    date.set("this", exp.to_identifier(day))
    q.set("having", exp.Having(this=days.copy() >= plan.minimum_days))
    return "按唯一匹配维度和指标的销售日表统计，日均和极值共用日报口径，按去重日期数检查分组资格。"


def _split_lag(q, fields):
    """单表明细在 WHERE 直接使用窗口时，将同一窗口统一命名，窗口外谓词保留在原范围。"""
    source = q.args["from_"].this
    if (
        not _plain(q, {"where", "order"})
        or not _direct_table(source)
        or len(list(q.find_all(exp.Select))) != 1
        or not q.args["where"].find(exp.Window)
    ):
        return False
    cols = fields.get(source.name.lower())
    columns = list(q.find_all(exp.Column))
    aliases = {c.table for c in columns if c.table}
    if (
        not cols
        or len(aliases) > 1
        or source.alias
        and aliases - {source.alias}
        or any(c.name.lower() not in cols for c in columns)
    ):
        return False
    # 已核实所有列属于唯一输入表，可安全去掉生成器多余的单个表限定符。
    for c in columns:
        c.set("table", None)
    picks = [s for s in q.selects if isinstance(s.unalias(), exp.Window)]
    if len(picks) != 1 or not picks[0].alias or picks[0].alias.lower() in cols:
        return False
    projection = picks[0].copy()
    win = projection.unalias()
    if not isinstance(win.this, exp.Lag) or any(w != win for w in q.find_all(exp.Window)):
        return False
    for w in list(q.find_all(exp.Window)):
        w.replace(exp.column(projection.alias))
    inside = []
    outside = []
    for t in _conjuncts(q.args["where"].this):
        if any(c.name == projection.alias for c in t.find_all(exp.Column)):
            outside.append(t)
        else:
            inside.append(t)
    if not outside or any(t.find(exp.AggFunc) for t in inside):
        return False
    dependencies = list(dict.fromkeys(c.name for c in win.find_all(exp.Column)))
    query = exp.select(*(exp.column(k) for k in dependencies), projection).from_(source.copy())
    if inside:
        query.where(*inside, copy=False)
    q.set("from_", exp.From(this=query.subquery("daily_history")))
    q.set("where", exp.Where(this=exp.and_(*outside)))
    return True


def _changes(q, plan, schema, tables, fields, dialect):
    """上下两层分别限定下单日与变化方向，避免先筛出下降记录再开窗。"""
    if not _plain(q, {"where", "with_", "order"}) or not q.args.get("where"):
        return
    if q.args["where"].find(exp.Window) and not _split_lag(q, fields):
        return
    root = q.args["from_"].this
    if isinstance(root, exp.Subquery) and not q.ctes:
        inner = root.this
    elif (
        len(q.ctes) == 1
        and _direct_table(root)
        and q.ctes[0].alias == root.name
        and not q.ctes[0].alias_column_names
        and not q.args["with_"].args.get("recursive")
        and root.name.lower() not in tables
    ):
        inner = q.ctes[0].this
    else:
        return
    if (
        not isinstance(inner, exp.Select)
        or not _plain(inner, {"where"})
        or not inner.args.get("from_")
        or not _direct_table(inner.args["from_"].this)
        or len(list(q.find_all(exp.Select))) != 2
    ):
        return
    source = inner.args["from_"].this
    table = source.name.lower()
    if not _safe_sources(schema, tables, fields, {table}, dialect):
        return
    cols = fields[table]
    count = _field(cols, r"^(?:当日|当天下单|每日|单日)(?:订单数|订单量)$")
    windows = [w for w in inner.selects if isinstance(w.unalias(), exp.Window)]
    if (
        not count
        or not _NUMBER.match(_kind(cols, count))
        or len(windows) != 1
        or not windows[0].alias
        or windows[0].alias.lower() in cols
        or len(list(q.find_all(exp.Window))) != 1
    ):
        return
    win = windows[0].unalias()
    lag = win.this
    parts = win.args.get("partition_by") or []
    order = win.args.get("order")
    if (
        not isinstance(lag, exp.Lag)
        or not _belongs(
            lag.this, cols, r"(?:当日|当天|每日|单日)(?:支付|实付|付款)(?:金额|额|总额)"
        )
        or lag.args.get("offset") not in (None, exp.Literal.number(1))
        or lag.args.get("default") not in (None, exp.Null(), exp.Literal.number(0))
        or win.args.get("spec")
        or win.args.get("alias")
        or len(parts) != 1
        or not _belongs(parts[0], cols, _PERSON)
        or not order
        or len(order.expressions) != 1
        or order.expressions[0].args.get("desc")
    ):
        return
    if lag.args.get("default") == exp.Literal.number(0):
        lag.set("default", exp.Null())
    stamp = order.expressions[0].this
    if (
        not isinstance(stamp, exp.Column)
        or not (stamp.name in {"dt", "ds"} or _belongs(stamp, cols, r"(?:统计|下单|业务)日期"))
        or any(c not in inner.selects for c in (parts[0], stamp, lag.this))
    ):
        return
    direction = exp.LT if plan.day_change == "decrease" else exp.GT
    comparisons = [t for t in _conjuncts(q.args["where"].this) if isinstance(t, direction)]
    differences = [s.unalias() for s in q.selects if isinstance(s.unalias(), exp.Sub)]
    if len(comparisons) != 1 or len(differences) != 1:
        return
    now, before = comparisons[0].this, comparisons[0].expression
    diff = differences[0]
    if (
        not all(
            isinstance(c, exp.Column) and c.table in {"", root.alias_or_name} for c in (now, before)
        )
        or before.name != windows[0].alias
        or now.name != lag.this.name
        or {diff.this, diff.expression} != {now, before}
    ):
        return
    activity = exp.column(count, table=lag.this.table or None) > 0
    where = inner.args.get("where")
    if where and any(c.name == count for c in where.find_all(exp.Column)):
        if activity not in _conjuncts(where.this):
            return
    else:
        inner.where(activity, copy=False)
    left, right = (before, now) if plan.day_change == "decrease" else (now, before)
    diff.set("this", left.copy())
    diff.set("expression", right.copy())
    for pick in q.selects:
        if (
            isinstance(pick.this, exp.Column)
            and pick.this.name == stamp.name
            and pick.alias.lower() in {"current_date", "current_timestamp"}
        ):
            pick.args["alias"].set("quoted", True)
    return "先保留下单日，再按用户取相邻两次下单日的支付额，按变化方向计算正的差额。"


def _apply(q, question, plan, schema, dialect):
    if (
        not isinstance(q, exp.Select)
        or not q.args.get("from_")
        or q.find(exp.Hint, exp.Into, exp.Lock, exp.SetOperation, exp.Limit, exp.Offset, exp.Exists)
        or any(
            x.comments
            or isinstance(x, exp.Identifier)
            and (x.quoted or not _NAME.fullmatch(x.name))
            for x in q.walk()
        )
        or any(x.db or x.catalog for x in q.find_all(exp.Column))
    ):
        return
    tables, fields = _catalog(schema)
    if not tables or not fields:
        return
    if plan.day_change:
        return _changes(q, plan, schema, tables, fields, dialect)
    source = q.args["from_"].this
    if (
        not _direct_table(source)
        or q.find(exp.Subquery, exp.CTE)
        or any(not _direct_table(t) for t in q.find_all(exp.Table))
        or q.find(exp.Window)
        and not plan.ordered_balance
    ):
        return
    name = source.name.lower()
    cols = fields.get(name)
    if (
        not cols
        or name in internal_tables(dialect)
        or not _same_namespace([schema, tables[name], *cols.values()])
        or any(
            _SCOPE.search(k) or row.get("type_discriminator") or "租户" in _meta(cols, k)
            for k, row in cols.items()
        )
    ):
        return
    if plan.comparison:
        return _nearest(q, fields, plan, question, schema)
    if q.args.get("joins") or any(
        c.table not in {"", source.alias_or_name} for c in q.find_all(exp.Column)
    ):
        return
    if plan.amount_share:
        return _fraction(q, cols)
    if plan.ordered_balance:
        return _running(q, cols)
    if plan.raw_group:
        return _raw_group(q, cols)
    if plan.daily_dimension:
        return _daily(q, plan, schema, tables, fields, dialect)


def repair_analytical(
    sql: str, dialect: str, question: str, schema_info: dict
) -> tuple[str, list[str]] | None:
    """只提交可无损往返解析、列归属明确的候选；调用方负责重新校验权限及只读性。"""
    if not sql or not schema_info or dialect not in {"mysql", "sqlite", "spark", "hive"}:
        return None
    plan = analytical_intent(question)
    if plan == AnalyticalIntent():
        return None
    if plan.refund_orders:
        candidate, notes = repair_reporting(sql, normalize_report(question), dialect, schema_info)
        return (candidate, notes) if notes else None
    try:
        stmt = parse(sql, read=dialect)
        if len(stmt) != 1 or not isinstance(stmt[0], exp.Select):
            return None
        q = stmt[0].copy()
        note = _apply(q, question, plan, schema_info, dialect)
        if note and q != stmt[0]:
            candidate = q.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse(candidate, read=dialect) == [q] and not validate_column_bindings(
                candidate, schema_info, dialect
            ):
                return candidate, [note]
    except (
        SqlglotError,
        TypeError,
        ValueError,
        RecursionError,
        IndexError,
        KeyError,
        AttributeError,
    ):
        return None
    return None
