"""仅在问句明确角色且同一查询的字段与条件能相互印证时修复。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse, parse_one
from sqlglot.errors import SqlglotError

from ..chain.role_scope import role_plan
from ..chain.semantic_terms import semantic_text
from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .column_binding import validate_column_bindings
from .join_repair import _NAME, _SCOPE, _SIMPLE, _catalog, _same_namespace
from .metric_repair import _distinct_arg
from .path_repair import _link, _owns, _table, _valid_path
from .validator import internal_tables


def _meta(fields, key):
    return fields.get(key.lower(), {}).get("column_comment") or ""


def _kind(fields, key):
    return (fields.get(key.lower(), {}).get("column_type") or "").strip().upper()


def _deleted(fields):
    candidates = [
        k
        for k in fields
        if k in {"is_deleted", "deleted", "deleted_flag"}
        and re.match(r"(?:TINYINT|SMALLINT|INT|BOOL|BIT)", _kind(fields, k))
        and (not _meta(fields, k) or re.search(r"0[-:=：、 ]+未删", _meta(fields, k)))
    ]
    return candidates[0] if len(candidates) == 1 else None


def _redundant_day_bounds(q, sub, cols, outer, inner, tests):
    """仅消除同一时间戳相对于自身日期的恒真界限。相关日期相等已排除空值。"""
    bounds = [t for t in tests if isinstance(t, (exp.GTE, exp.LT))]
    if len(bounds) != 2:
        return None
    low, high = sorted(bounds, key=lambda c: isinstance(c, exp.LT))
    if not isinstance(low, exp.GTE) or not isinstance(high, exp.LT):
        return None
    ts = low.this
    if (
        not isinstance(ts, exp.Column)
        or ts.table != outer
        or high.this != ts
        or not re.fullmatch(r"DATETIME(?:\(\d+\))?", _kind(cols, ts.name))
        or not isinstance(low.expression, exp.TsOrDsToDate)
        or low.expression.this != ts
        or not isinstance(high.expression, exp.Add)
        or high.expression.this != low.expression
    ):
        return None
    step = high.expression.expression
    if (
        not isinstance(step, exp.Interval)
        or step.this != exp.Literal.string("1")
        or step.args.get("unit") != exp.Var(this="DAY")
    ):
        return None
    peer = exp.TsOrDsToDate(this=exp.column(ts.name, table=inner))
    if not any(
        isinstance(c, exp.EQ) and {c.this, c.expression} == {peer, low.expression}
        for c in _conjuncts(sub.args["where"].this)
    ):
        return None
    q.args["where"].set("this", exp.and_(*(t for t in tests if t not in bounds)))
    return "已按两侧日期相等判断同日，移除时间戳与自身当日零点及次日零点的重复比较。"


def _self_scope(q, aliases, fields):
    """同一张表的正向 EXISTS。外层越界的唯一条件必须与本侧未删除条件完全对称。"""
    outer = q.args["from_"].this.alias_or_name
    tests = list(_conjuncts(q.args["where"].this))
    checks = [t for t in tests if isinstance(t, exp.Exists)]
    if len(checks) != 1 or q.args.get("joins") or len(set(aliases.values())) != 1:
        return None
    sub = checks[0].this
    if (
        not isinstance(sub, exp.Select)
        or not sub.args.get("where")
        or not sub.args.get("from_")
        or sub.selects != [exp.Literal.number(1)]
        or sub.args.get("joins")
        or any(v and k not in {"from_", "where", "expressions"} for k, v in sub.args.items())
    ):
        return None
    inner = sub.args["from_"].this.alias_or_name
    flag = _deleted(fields[aliases[outer]])
    if not flag:
        return None
    outside = exp.column(flag, table=outer).eq(0)
    misplaced = exp.column(flag, table=inner).eq(0)
    if (
        misplaced not in tests
        and outside in tests
        and misplaced in list(_conjuncts(sub.args["where"].this))
    ):
        return _redundant_day_bounds(q, sub, fields[aliases[outer]], outer, inner, tests)
    if tests.count(misplaced) != 1 or tests.count(outside) != 1:
        return None
    # 不搬动 OR 分支、未关联的子查询、已有删除谓词或跨作用域的其他引用。
    inner_tests = list(_conjuncts(sub.args["where"].this))
    if (
        any(c.name.lower() == flag for c in sub.find_all(exp.Column))
        or any(
            c.table != outer
            for c in q.find_all(exp.Column)
            if c.find_ancestor(exp.Select) is q and c.parent != misplaced
        )
        or not any(
            isinstance(t, exp.EQ)
            and all(isinstance(c, exp.Column) for c in (t.this, t.expression))
            and t.this.name == t.expression.name
            and {t.this.table, t.expression.table} == {outer, inner}
            for t in inner_tests
        )
    ):
        return None
    sub.where(misplaced, copy=False)
    q.args["where"].set("this", exp.and_(*(t for t in tests if t != misplaced)))
    return f"将 {inner}.{flag} 的条件移回声明该别名的相关子查询，分别核对两侧流水。"


def _paired_derived(q, aliases, fields):
    """派生表已按账号和日期去重时，同币种约束须同时进入去重粒度与关联。"""
    joins = q.args.get("joins") or []
    if len(joins) != 1 or len(set(aliases.values())) != 1:
        return None
    join = joins[0]
    if (
        not isinstance(join.this, exp.Subquery)
        or not join.this.alias
        or join.this.alias_column_names
        or join.side
        or join.method
        or join.kind not in ("", "INNER")
        or not join.args.get("on")
    ):
        return None
    sub = join.this.this
    if (
        not isinstance(sub, exp.Select)
        or len(sub.selects) != 2
        or not sub.args.get("distinct")
        or not sub.args.get("where")
        or not sub.args.get("from_")
        or any(
            v and k not in {"expressions", "from_", "distinct", "where"}
            for k, v in sub.args.items()
        )
    ):
        return None
    outer = q.args["from_"].this.alias_or_name
    inner = sub.args["from_"].this.alias_or_name
    pair = join.this.alias
    cols = fields[aliases[outer]]
    acct, stamp = sub.selects
    expr = stamp.unalias()
    if (
        not isinstance(acct, exp.Column)
        or acct.table not in ("", inner)
        or pair.lower() == outer.lower()
        or not re.search("资金账号|账户号", _meta(cols, acct.name))
        or not stamp.alias
        or not isinstance(expr, (exp.TsOrDsToDate, exp.Date))
        or not isinstance(expr.this, exp.Column)
        or expr.this.table not in ("", inner)
        or any(c.table not in ("", inner) for c in sub.find_all(exp.Column))
    ):
        return None
    projected_date = expr.copy()
    projected_date.this.set("table", exp.to_identifier(outer))
    links = list(_conjuncts(join.args["on"]))
    expected = [
        exp.column(acct.name, table=outer).eq(exp.column(acct.name, table=pair)),
        projected_date.eq(exp.column(stamp.alias, table=pair)),
    ]
    if len(links) != 2 or set(links) != set(expected):
        return None
    units = [
        k
        for k in cols
        if re.match(r"(?:交易)?币种", _meta(cols, k))
        or not _meta(cols, k)
        and re.fullmatch(r"(?:trans(?:action)?_)?currency(?:_code)?", k)
    ]
    if len(units) != 1 or units[0] in {stamp.alias.lower(), acct.name.lower()}:
        return None
    unit = units[0]
    if any(c.name.lower() == unit for c in q.find_all(exp.Column)):
        return None
    sub.select(exp.column(unit, table=acct.table or None), append=True, copy=False)
    join.set(
        "on",
        exp.and_(join.args["on"], exp.column(unit, table=outer).eq(exp.column(unit, table=pair))),
    )
    return "按账号、自然日、交易币种共同去重并关联，避免用其他币种的充值匹配本笔交易。"


def _holder(q, join, left, right, attrs, owners, text):
    """左侧已明确类型编码时，只消解 ON 中的矛盾类型，保留未匹配行。"""
    types = re.findall(r"对象类型(?:编码)?(?:为|是|=|只选|仅取|只取|限定为)?(\d+)", text)
    if (
        len(types) != 1
        or join.side != "LEFT"
        or len(q.selects) != 3
        or q.args.get("group")
        or not re.search(
            r"(?:未删|没有删).{0,6}(?:资金)?账户|账户(?:都|也|均)?(?:以|须|要|需)?未删", text
        )
    ):
        return None
    key, scene, holder = (s.unalias() for s in q.selects)
    if (
        not all(isinstance(c, exp.Column) for c in (key, scene, holder))
        or [key.table, scene.table, holder.table] != [left, left, right]
        or not key.name.lower().endswith("_id")
        or "对象" not in _meta(attrs, key.name)
        or "用户" not in _meta(owners, holder.name)
    ):
        return None
    kind = key.name.lower()[:-3] + "_type"
    flag, owner_flag = _deleted(attrs), _deleted(owners)
    if (
        not flag
        or not owner_flag
        or kind not in attrs
        or not re.search(rf"(?<!\d){re.escape(types[0])}\s*[-:：]", _meta(attrs, kind))
    ):
        return None
    where = list(_conjuncts(q.args["where"].this))
    expected = exp.column(kind, table=left).eq(exp.Literal.number(types[0]))
    if len(where) != 2 or expected not in where or exp.column(flag, table=left).eq(0) not in where:
        return None
    parts = list(_conjuncts(join.args["on"]))
    links = [
        p
        for p in parts
        if isinstance(p, exp.EQ)
        and p.this == key
        and isinstance(p.expression, exp.Column)
        and p.expression.table == right
        and _unique_key(owners, p.expression.name.lower())
        and re.search("资金账号|账户号", _meta(owners, p.expression.name))
    ]
    if len(links) != 1:
        return None
    active = exp.column(owner_flag, table=right).eq(0)
    conflicts = [
        t
        for t in parts
        if isinstance(t, exp.EQ)
        and t.this == expected.this
        and t != expected
        and isinstance(t.expression, exp.Literal)
        and t.expression.is_int
    ]
    if (
        len(conflicts) > 1
        or any(t not in [links[0], active, expected, *conflicts] for t in parts)
        or not conflicts
        and active in parts
    ):
        return None
    keep = [p for p in parts if p not in conflicts]
    if active not in keep:
        keep.append(active)
    join.set("on", exp.and_(*keep))
    return f"按问句和 WHERE 指定的对象类型 {types[0]} 匹配，未删除账户条件限定在左连接中，未匹配时保留原记录。"


def _recipient(q, join, aliases, fields, text):
    if join.side or len(q.selects) != 4 or not q.args.get("group"):
        return None
    grade, unit, count, total = (s.unalias() for s in q.selects)
    payer = _distinct_arg(count)
    if (
        not isinstance(total, exp.Sum)
        or not all(isinstance(c, exp.Column) for c in (grade, unit, payer, total.this))
        or q.args["group"].expressions != [grade, unit]
    ):
        return None
    if any(x.table not in aliases for x in (unit, payer, total.this, grade)):
        return None
    on = join.args["on"]
    if not isinstance(on, exp.EQ) or not all(
        isinstance(c, exp.Column) for c in (on.this, on.expression)
    ):
        return None
    sides = {c.table: c.name.lower() for c in (on.this, on.expression)}
    if set(sides) != set(aliases):
        return None
    recipients = [a for a, k in sides.items() if _unique_key(fields[aliases[a]], k)]
    if len(recipients) != 1:
        return None
    recipient = recipients[0]
    flow = next(a for a in aliases if a != recipient)
    accounts, events = fields[aliases[recipient]], fields[aliases[flow]]
    account, opposite = sides[recipient], sides[flow]
    currency = unit.name.lower()
    if (
        not _unique_key(accounts, account)
        or (
            account != payer.name.lower()
            and not (payer.table == flow and payer.name.lower() == opposite)
        )
        or account == opposite
        or not re.search("对方账号|对方账户", _meta(events, opposite))
        or not re.search("资金账号|账户号", _meta(events, account))
        or not re.search("风险等级|风控等级", _meta(accounts, grade.name))
        or grade.name.lower() in events
        or "本金" not in _meta(events, total.this.name)
        or total.this.name.lower() in accounts
        or "币种" not in _meta(accounts, currency)
        or not _kind(events, currency)
        or _kind(events, currency) != _kind(accounts, currency)
        or _kind(events, account) != _kind(accounts, account)
        or _kind(events, opposite) != _kind(accounts, account)
    ):
        return None
    tests = list(_conjuncts(q.args["where"].this))
    if any(
        not isinstance(x, exp.EQ)
        or not isinstance(x.this, exp.Column)
        or not isinstance(x.expression, exp.Literal)
        or not x.expression.is_int
        for x in tests
    ):
        return None
    if not any(
        x.this.table == flow
        and re.search(rf"(?<!\d){x.expression.this}\s*[-:：]转账支出", _meta(events, x.this.name))
        for x in tests
    ):
        return None
    order = q.args.get("order")
    sort_aliases = [
        exp.column(s.alias)
        for s in q.selects[:2]
        if s.alias
        and sum(x.output_name.lower() == s.alias.lower() for x in q.selects) == 1
        and s.alias.lower() not in accounts
        and s.alias.lower() not in events
    ]
    if order and any(it.this not in (grade, unit, *sort_aliases) for it in order.expressions):
        return None
    active = []
    if re.search(r"(?:双方|两边|两侧|流水和收款账户)(?:都|均)?(?:须|需|要)?未删", text):
        for alias, cols in ((flow, events), (recipient, accounts)):
            flag = _deleted(cols)
            if not flag:
                return None
            cond = exp.column(flag, table=alias).eq(0)
            if any(t.this == cond.this and t != cond for t in tests):
                return None
            if cond not in tests:
                active.append(cond)
    if (
        grade.table == recipient
        and unit.table == payer.table == total.this.table == flow
        and payer.name.lower() == account
        and not active
    ):
        return None
    # 只改输出和分组、排序的同一币种项；保留原交易条件和对方账号关联。
    units = [unit, q.args["group"].expressions[1]]
    grades = [grade, q.args["group"].expressions[0]]
    if order:
        units.extend(it.this for it in order.expressions if it.this == unit)
        grades.extend(it.this for it in order.expressions if it.this == grade)
    for col in [payer, total.this, *units]:
        col.set("table", exp.to_identifier(flow))
    if payer.name.lower() != account:
        payer.set("this", exp.to_identifier(events[account]["column_name"]))
    for col in grades:
        col.set("table", exp.to_identifier(recipient))
    if active:
        q.where(*active, copy=False)
    return f"收款账户提供风险等级，去重付款账号、交易币种与本金均来自支出流水 {flow}。" + (
        "已补充未删除条件。" if active else ""
    )


def _repeat(q, join, aliases, fields, schema, tables, dialect, text):
    """原订单负责识别买家，另一个订单别名负责退款日和排除原单。"""
    if (
        join.side
        or not q.args.get("distinct")
        or len(q.selects) != 3
        or q.args.get("group")
        or q.args.get("order")
        or not _valid_path(schema, tables, fields, set(aliases.values()), dialect)
    ):
        return None
    buyer, day, order = (s.unalias() for s in q.selects)
    if (
        not all(isinstance(c, exp.Column) for c in (buyer, day, order))
        or buyer.table != order.table
        or {buyer.table, day.table} != set(aliases)
        or day.name.lower() not in text
    ):
        return None
    old, refund = buyer.table, day.table
    a, b = aliases[old], aliases[refund]
    orders, refunds = fields[a], fields[b]
    key = order.name.lower()
    if (
        key != _link(a, b, fields)
        or not _owns(a, orders, key)
        or "订单" not in _meta(orders, key)
        or "退款" not in "".join(_meta(refunds, k) for k in refunds)
        or buyer.name.lower() in refunds
        or not re.search("用户|买家|购买者", _meta(orders, buyer.name))
        or not _kind(orders, day.name)
        or _kind(orders, day.name) != _kind(refunds, day.name)
    ):
        return None
    other_day = exp.column(day.name, table=old)
    other_order = exp.column(order.name, table=refund)
    expected = [buyer.copy().eq(exp.column(buyer.name, table=refund)), other_day.eq(day.copy())]
    tests = list(_conjuncts(join.args["on"]))
    where = q.args["where"]
    crossed = (
        len(tests) == 2
        and set(tests) == set(expected)
        and isinstance(where.this, exp.NEQ)
        and {where.this.this, where.this.expression} == {order, other_order}
    )
    # 已正确定位原订单，却把“另一单号不同”误用为日期不等。仅在独立的买家列
    # 不存在、问句明确要求新订单日期等于退款日时，允许校正这两个谓词。
    conditions = list(_conjuncts(where.this))
    main_conditions = {expected[0], exp.NEQ(this=other_day.copy(), expression=day.copy())}
    wrong_day = (
        tests == [order.copy().eq(other_order.copy())]
        and len(conditions) in (2, 3)
        and set(conditions)
        in (
            main_conditions,
            main_conditions | {exp.NEQ(this=order.copy(), expression=other_order.copy())},
        )
        and re.search(r"(?:新|其他|另[一外]|别的)订单", text)
        and not re.search(
            r"隔日|次日|跨日|非当天|不同日期|下单日后|订单日之后|原订单.*?日期不同", text
        )
    )
    if not crossed and not wrong_day:
        return None
    peer = "another_order"
    if peer in {alias.lower() for alias in aliases}:
        return None
    source = next(t for t in q.find_all(exp.Table) if t.alias_or_name == old)
    new = source.copy()
    new.set("alias", exp.TableAlias(this=exp.to_identifier(peer)))
    join.set("on", order.copy().eq(other_order.copy()))
    on = exp.and_(
        buyer.copy().eq(exp.column(buyer.name, table=peer)),
        day.copy().eq(exp.column(day.name, table=peer)),
    )
    q.append("joins", exp.Join(this=new, kind="INNER", on=on))
    where.this.replace(exp.NEQ(this=exp.column(order.name, table=peer), expression=other_order))
    return f"先以 {key} 定位被退款订单及买家，再用独立订单别名限定相同买家、退款当日且订单号不同。"


def _repeat_linked(q, aliases, fields, schema, tables, dialect, text):
    """原始单和再购单已有完备关系时，只消除误引用和破坏组合去重的附加列。"""
    joins = q.args.get("joins") or []
    if (
        len(joins) != 2
        or len(q.selects) != 4
        or not q.args.get("distinct")
        or any(j.side or j.method or j.kind not in ("", "INNER") for j in joins)
        or any(
            v and k not in {"from_", "joins", "where", "expressions", "distinct"}
            for k, v in q.args.items()
        )
        or not _valid_path(schema, tables, fields, set(aliases.values()), dialect)
        or not re.search(
            r"按(?:买家|购买者|用户)(?:id|编号)[、,和]退款(?:日期|日)(?:和|及|、|,)(?:被退款的?|原)订单(?:号|id)(?:列出|输出|返回)",
            text,
        )
        or re.search(r"(?:同时|还要|另|也)(?:列|输出|给出|返回|显示)", text)
    ):
        return None
    buyer, day, order, other = (s.unalias() for s in q.selects)
    if not all(isinstance(c, exp.Column) for c in (buyer, day, order, other)):
        return None
    refund, old, peer = (
        t.alias_or_name for t in (q.args["from_"].this, joins[0].this, joins[1].this)
    )
    if (
        [c.table for c in (buyer, day, order, other)] != [old, refund, old, peer]
        or aliases[old] != aliases[peer]
        or aliases[refund] == aliases[peer]
        or order.name != other.name
        or day.name.lower() not in text
    ):
        return None
    a, b = aliases[old], aliases[refund]
    orders, refunds = fields[a], fields[b]
    key = order.name.lower()
    if (
        key != _link(a, b, fields)
        or not _owns(a, orders, key)
        or "订单" not in _meta(orders, key)
        or "退款" not in "".join(_meta(refunds, k) for k in refunds)
        or buyer.name.lower() in refunds
        or not re.search("用户|买家|购买者", _meta(orders, buyer.name))
        or not _kind(orders, day.name)
        or _kind(orders, day.name) != _kind(refunds, day.name)
    ):
        return None
    peer_buyer = exp.column(buyer.name, table=peer)
    date = exp.column(day.name, table=peer).eq(day.copy())
    invalid = peer_buyer.copy().eq(exp.column(buyer.name, table=refund))
    tests = list(_conjuncts(q.args["where"].this))
    links = list(_conjuncts(joins[1].args["on"]))
    if (
        joins[0].args.get("on") != exp.column(order.name, table=refund).eq(order.copy())
        or len(links) != 2
        or set(links)
        != {buyer.copy().eq(peer_buyer), exp.NEQ(this=other.copy(), expression=order.copy())}
        or len(tests) != 2
        or set(tests) != {invalid, date}
    ):
        return None
    q.args["where"].set("this", date)
    q.set("expressions", q.selects[:3])
    return "买家由原订单确定，同一买家的其他订单只用于验证退款当日再购，按指定的买家、退款日期和原订单号去重。"


def repair_role_scope(
    sql: str, dialect: str, schema: dict, question: str
) -> tuple[str, list[str]] | None:
    plan = role_plan(question)
    if not sql or dialect not in {"mysql", "hive", "sqlite", "spark"} or len(plan.guidance()) != 1:
        return None
    text = semantic_text(question).casefold()
    if re.search(r"租户|跨库|快照|拉链|不应|不要|无须|而非|不按|不取|不使用", text):
        return None
    if plan.repeat_on_refund and (
        not re.search(r"(?:原|被退款的?)订单(?:号|id)", text)
        or re.search(
            r"(?:输出|列出|展示|显示|给出|返回|提供|附上)[^,。;]{0,10}(?:新的?|新下的|其他|另一个)订单",
            text,
        )
    ):
        return None
    try:
        stmts = parse(sql, read=dialect)
        if len(stmts) != 1 or not isinstance(stmts[0], exp.Select):
            return None
        q = stmts[0]
        derived = plan.paired_events and len(list(q.find_all(exp.Subquery))) == 1
        if (
            not q.args.get("where")
            or not q.args.get("from_")
            or any(
                not (
                    isinstance(n, (*_SIMPLE, exp.Exists, exp.TsOrDsToDate, exp.Date))
                    or plan.paired_events
                    and isinstance(n, (exp.Interval, exp.Var, exp.Add))
                    or derived
                    and isinstance(n, exp.Subquery)
                )
                or n.comments
                or isinstance(n, exp.Identifier)
                and (n.quoted or not _NAME.fullmatch(n.name))
                or isinstance(n, exp.Column)
                and (
                    not n.table
                    and not (derived and n.find_ancestor(exp.Subquery))
                    and not (plan.outgoing_recipient and n.find_ancestor(exp.Order))
                    or n.db
                    or n.catalog
                )
                for n in q.walk()
            )
        ):
            return None
        sources = list(q.find_all(exp.Table))
        linked = plan.repeat_on_refund and len(sources) == 3
        if (len(sources) != 2 and not linked) or not all(_table(t) for t in sources):
            return None
        aliases = {t.alias_or_name: t.name.lower() for t in sources}
        if len({k.lower() for k in aliases}) != len(sources):
            return None
        tables, fields = _catalog(schema)
        names = set(aliases.values())
        if (
            names & internal_tables(dialect)
            or not all(fields.get(t) for t in names)
            or any(_SCOPE.search(k) for t in names for k in fields[t])
            or any(
                (rel.get(side) or "").lower() in names
                for rel in schema.get("relationships") or ()
                for side in ("from_table", "to_table")
            )
            or not _same_namespace(
                [schema, *(row for t in names for row in (tables[t], *fields[t].values()))]
            )
        ):
            return None
        joins = q.args.get("joins") or ()
        if linked:
            note = _repeat_linked(q, aliases, fields, schema, tables, dialect, text)
        elif derived:
            note = _paired_derived(q, aliases, fields)
        elif plan.paired_events:
            note = _self_scope(q, aliases, fields)
        elif (
            len(joins) != 1
            or not joins[0].args.get("on")
            or joins[0].method
            or joins[0].kind not in ("", "INNER", "OUTER")
            or len(names) != 2
            or q.find(exp.Exists)
        ):
            return None
        elif plan.optional_holder:
            left, right = (t.alias_or_name for t in sources)
            note = _holder(
                q, joins[0], left, right, fields[aliases[left]], fields[aliases[right]], text
            )
        elif plan.outgoing_recipient:
            note = _recipient(q, joins[0], aliases, fields, text)
        elif plan.repeat_on_refund:
            note = _repeat(q, joins[0], aliases, fields, schema, tables, dialect, text)
        else:
            return None
        if not note:
            return None
        fixed = q.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(fixed, read=dialect) != q or validate_column_bindings(fixed, schema, dialect):
            return None
        return fixed, [note]
    except (SqlglotError, KeyError, AttributeError, TypeError, ValueError, RecursionError):
        return None
