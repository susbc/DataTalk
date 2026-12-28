"""在分组前后分别核对入选资格、求和顺序、配对方向及名次。"""

from __future__ import annotations

import re
from decimal import Decimal

from sqlglot import exp

from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .role_scope_repair import _deleted, _meta


def _field(fields, prefix):
    matches = [k for k in fields if _meta(fields, k).startswith(prefix)]
    return matches[0] if len(matches) == 1 else None


def _qualify(q, fields, plan):
    """组内同时要求有 A、没有 B 时，行级类型过滤会让 B 永远不可见。"""
    kind = _field(fields, "账户类型")
    if (
        not kind
        or not q.args.get("where")
        or not q.args.get("group")
        or q.find(exp.Join, exp.Subquery)
    ):
        return
    codes = re.findall(r"(\d+)\s*[-:：]\s*([\u4e00-\u9fa5]+账户)", _meta(fields, kind))
    values = {name: int(code) for code, name in codes}
    if (
        not {plan.require, plan.forbid} <= values.keys()
        or len(values) != len(codes)
        or len(set(values.values())) != len(codes)
    ):
        return
    if not any(isinstance(p.unalias(), exp.Count) for p in q.selects):
        return
    clauses = list(_conjuncts(q.args["where"].this))
    filters = [x for x in clauses if any(c.name.lower() == kind for c in x.find_all(exp.Column))]
    if len(filters) != 1 or not isinstance(filters[0], (exp.In, exp.EQ)):
        return
    predicate = filters[0]
    col = predicate.this
    if not isinstance(col, exp.Column) or predicate.find(exp.Subquery):
        return
    literals = predicate.expressions if isinstance(predicate, exp.In) else [predicate.expression]
    if not literals or any(
        not isinstance(x, exp.Literal) or not x.is_int or int(x.this) not in values.values()
        for x in literals
    ):
        return
    if values[plan.require] not in {int(x.this) for x in literals}:
        return
    if any(c.name.lower() == kind for c in q.args["group"].find_all(exp.Column)):
        return
    if old := q.args.get("having"):
        # 不移除未知 HAVING 限制。仅允许存在性与不存在性的常规条件计数。
        for term in _conjuncts(old.this):
            if not isinstance(term, (exp.EQ, exp.GT)) or term.expression != exp.Literal.number(0):
                return
            agg = term.this
            if not isinstance(agg, (exp.Count, exp.Sum)) or not isinstance(agg.this, exp.Case):
                return
            case = agg.this
            if (
                case.this
                or len(case.args["ifs"]) != 1
                or case.args["ifs"][0].args["true"] != exp.Literal.number(1)
            ):
                return
            if isinstance(agg, exp.Count) and case.args.get("default") is not None:
                return
            if isinstance(agg, exp.Sum) and case.args.get("default") != exp.Literal.number(0):
                return
            target = plan.require if isinstance(term, exp.GT) else plan.forbid
            if case.args["ifs"][0].this != col.eq(values[target]):
                return
    rest = [term for term in clauses if term is not predicate]
    q.set("where", exp.Where(this=exp.and_(*rest)) if rest else None)
    counts = [
        exp.Sum(this=exp.case().when(col.copy().eq(values[name]), 1).else_(0))
        for name in (plan.require, plan.forbid)
    ]
    q.set("having", exp.Having(this=exp.and_(counts[0] > 0, counts[1].eq(0))))
    return "以条件计数分别检验组内存在和不存在的类型，保留全组明细计算总数。"


def _scaled(q, fields, plan):
    """合计之比的计数列必须位于聚合中，不能挑取某一行。"""
    if (
        len(q.selects) != 2
        or not q.find(exp.Count)
        or q.find(exp.Group, exp.Window, exp.Having, exp.Subquery, exp.Sum)
    ):
        return
    ts = list(q.find_all(exp.Table))
    if len(ts) > 2 or len({t.name for t in ts}) != 1:
        return
    if len(ts) == 2:
        join = q.args["joins"][0]
        key = join.args.get("on")
        if (
            join.side
            or not isinstance(key, exp.EQ)
            or not all(isinstance(x, exp.Column) for x in (key.this, key.expression))
        ):
            return
        if (
            key.this.name != key.expression.name
            or not _unique_key(fields, key.this.name)
            or {key.this.table, key.expression.table} != {t.alias_or_name for t in ts}
        ):
            return
    divs = list(q.find_all(exp.Div))
    if (
        len(divs) != 1
        or divs[0].find_ancestor(exp.Where, exp.Join, exp.Order)
        or not q.args.get("where")
    ):
        return
    div = divs[0]
    product = div.this
    denominator = div.expression
    if not isinstance(product, exp.Mul) or not isinstance(denominator, exp.Column):
        return
    a, b = product.this, product.expression
    numerator, factor = (a, b) if isinstance(a, exp.Column) else (b, a)
    if (
        not isinstance(numerator, exp.Column)
        or numerator.name == denominator.name
        or not isinstance(factor, exp.Literal)
        or not factor.is_number
    ):
        return
    if Decimal(factor.this) != plan.scale:
        return
    filters = list(_conjuncts(q.args["where"].this))
    if not all(
        exp.GT(this=c.copy(), expression=exp.Literal.number(0)) in filters
        for c in (numerator, denominator)
    ):
        return
    div.set(
        "this",
        exp.Mul(
            this=exp.Literal.number(f"{plan.scale}.0"), expression=exp.Sum(this=numerator.copy())
        ),
    )
    div.set("expression", exp.Sum(this=denominator.copy()))
    return "按同批主体分别汇总两个次数，按指定单位缩放合计之比。"


def _pair(q, fields, plan):
    joins = q.args.get("joins") or ()
    if len(joins) != 1 or not q.args.get("where") or q.find(exp.Group, exp.Subquery, exp.Window):
        return
    join = joins[0]
    left, right = q.args["from_"].this, join.this
    if left.name != right.name or join.side or not join.args.get("on"):
        return
    a, b = left.alias_or_name, right.alias_or_name
    key = _field(fields, plan.pair_key)
    channel, currency, kind, flag = (
        _field(fields, "开户渠道"),
        _field(fields, "币种"),
        _field(fields, "账户类型"),
        _deleted(fields),
    )
    if not (key and _unique_key(fields, key) and channel and currency and kind and flag) or a == b:
        return

    def col(k, side=a):
        return exp.column(k, table=side)

    terms = [*_conjuncts(join.args["on"]), *_conjuncts(q.args["where"].this)]
    constraints = [
        col(channel).eq(col(channel, b)),
        col(currency).eq(col(currency, b)),
        col(kind).neq(col(kind, b)),
        col(flag).eq(0),
        col(flag, b).eq(0),
    ]
    if len(terms) != 6 or not all(t in terms for t in constraints):
        return
    primary = [k for k, v in fields.items() if v.get("is_primary_key")]
    if len(primary) != 1:
        return
    order = next(
        (x for x in terms if x == exp.LT(this=col(primary[0]), expression=col(primary[0], b))), None
    )
    if order is None or not all(
        isinstance(p.unalias(), exp.Column) and p.unalias().name in (channel, currency, kind, key)
        for p in q.selects
    ):
        return
    order.replace(exp.LT(this=col(key), expression=col(key, b)))
    q.set(
        "expressions",
        [
            col(key).as_("first_account"),
            col(key, b).as_("second_account"),
            col(channel),
            col(currency),
        ],
    )
    return "按问句指定的业务账号确定配对方向并返回两个账号，避免把内部编号或账户类型当作账号。"


def _rank(q, fields):
    """只转换明确为按币种比较各渠道合计的重复聚合。"""
    having = q.args.get("having")
    group = q.args.get("group")
    if (
        not group
        or not having
        or len(q.selects) != 3
        or q.find(exp.Window, exp.Join, exp.Limit, exp.Or)
    ):
        return
    part, peer, value = (
        _field(fields, "币种"),
        _field(fields, "开户渠道"),
        _field(fields, "可用余额"),
    )
    flag = _deleted(fields)
    if not all((part, peer, value, flag)) or len(group.expressions) != 2:
        return
    a, b, agg = [p.unalias() for p in q.selects]
    if not (
        isinstance(a, exp.Column)
        and a.name == part
        and isinstance(b, exp.Column)
        and b.name == peer
        and set(group.expressions) == {a, b}
        and isinstance(agg, exp.Sum)
        and isinstance(agg.this, exp.Column)
        and agg.this.name == value
        and q.selects[2].alias
    ):
        return
    if len({t.name for t in q.find_all(exp.Table)}) != 1 or not having.find(exp.Subquery):
        return
    if not isinstance(having.this, exp.EQ) or not having.find(exp.Sum):
        return
    # 内层仅有同表的分组、关联和有效性条件，不能丢掉业务阈值或其它筛选。
    if any(c.name not in (part, peer, value, flag) for c in having.find_all(exp.Column)):
        return
    if any(x != exp.Literal.number(0) for x in having.find_all(exp.Literal)):
        return
    nested = any(isinstance(mx.this, exp.Sum) for mx in having.find_all(exp.Max))
    invalid_filter = any(
        agg.find_ancestor(exp.Where, exp.Select) is not None
        and isinstance(agg.find_ancestor(exp.Where, exp.Select), exp.Where)
        for agg in having.find_all(exp.Sum)
    )
    if not nested and not invalid_filter:
        return
    if any(
        not isinstance(total.this, exp.Column) or total.this.name != value
        for total in having.find_all(exp.Sum)
    ):
        return
    for scope in having.find_all(exp.Select):
        clause = scope.args.get("where")
        if not clause:
            return
        for term in _conjuncts(clause.this):
            if isinstance(term, exp.GT) and all(
                isinstance(n, exp.Sum) for n in (term.this, term.expression)
            ):
                continue
            if not isinstance(term, (exp.EQ, exp.NEQ)) or not isinstance(term.this, exp.Column):
                return
            if (
                term.this.name == flag
                and isinstance(term, exp.EQ)
                and term.expression == exp.Literal.number(0)
            ):
                continue
            if (
                term.this.name not in (part, peer)
                or not isinstance(term.expression, exp.Column)
                or term.this.name != term.expression.name
            ):
                return
    names = [s.output_name for s in q.selects]
    if len(set(names)) != 3 or "group_pos" in names:
        return
    term = exp.Ordered(this=agg.copy(), desc=True, nulls_first=False)
    rank = exp.Window(
        this=exp.DenseRank(),
        over="OVER",
        partition_by=[a.copy()],
        order=exp.Order(expressions=[term]),
    )
    order = q.args.get("order")
    if order:
        if any(c.name not in names for c in order.find_all(exp.Column)):
            return
        for c in order.find_all(exp.Column):
            c.set("table", None)
        q.set("order", None)
    q.set("having", None)
    q.append("expressions", rank.as_("group_pos"))
    outer = exp.select(*(exp.column(name) for name in names)).from_(q.subquery("totals"))
    outer.where(exp.column("group_pos").eq(1), copy=False)
    outer.set("order", order)
    return outer, "先按维度求和再按合计排名，保留同一分区中所有并列的第一名。"


def check_group(q, catalog, plan):
    root = q.args.get("from_")
    if not root or not isinstance(root.this, exp.Table) or q.find(exp.Limit, exp.Offset, exp.Union):
        return
    fields = catalog[root.this.name.lower()]
    if plan.measure == "top_total":
        return _rank(q, fields)
    if plan.pair_key:
        note = _pair(q, fields, plan)
    elif plan.require and plan.forbid:
        note = _qualify(q, fields, plan)
    elif plan.measure == "ratio_of_totals":
        note = _scaled(q, fields, plan)
    else:
        return
    if note:
        return q, note
