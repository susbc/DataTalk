"""检查交易的统计单位、历史范围与收付角色。通过元数据绑定列，不按 SQL 别名推断业务角色。"""

from __future__ import annotations

from dataclasses import replace

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from ..chain.ledger_intent import LedgerIntent, ledger_intent
from ..chain.transaction_intent import TransactionCheck
from .business_conditions import _conjuncts
from .column_binding import validate_column_bindings
from .flow_repair import _code
from .group_scope_repair import _condition
from .join_repair import _catalog, _NAME, _same_namespace, _SCOPE
from .path_repair import _table
from .series_repair import _plain
from .transaction_consistency import (
    _active_roles,
    _direct,
    _event_currency,
    _holder,
    _key,
    _linked,
    _outer_predicates,
    _owner_links,
    _preserve_accounts,
    _sources,
)
from .validator import internal_tables


def _branch(condition, value=1, otherwise=0):
    return exp.case().when(condition, value).else_(otherwise)


def _account_case(agg, event, owner, status):
    """识别已有的三类条件计数。行级的状态反选不能代表账号历史上从未命中。"""
    if not isinstance(agg, (exp.Count, exp.Sum)) or agg.expressions:
        return
    case = agg.this
    if isinstance(case, exp.Distinct) and isinstance(agg, exp.Count) and len(case.expressions) == 1:
        case = case.expressions[0]
    if not isinstance(case, exp.Case) or case.this or len(case.args["ifs"]) != 1:
        return
    branch = case.args["ifs"][0]
    value = branch.args["true"]
    default = case.args.get("default")
    if isinstance(agg, exp.Sum):
        if value != exp.Literal.number(1) or default != exp.Literal.number(0):
            return
    elif default not in (None, exp.Null()) or value not in (owner.account, exp.Literal.number(1)):
        return
    tests = set(_conjuncts(branch.this))
    if tests == {status}:
        return "present"
    if len(tests) == 1 and any(
        col.is_(exp.Null()) in tests for col in (event.account, status.this)
    ):
        return "empty"
    contrary = status.this.neq(status.expression)
    permitted = {contrary, exp.Not(this=event.account.is_(exp.Null()))}
    initial = _code(event.fields, "初始化")
    if initial and initial[0] == status.this.name:
        permitted.add(status.this.neq(initial[1]))
    if contrary in tests and tests <= permitted:
        return "absent"


def _partition(q, event, owner, plan):
    if (
        not _owner_links(q, event, owner)
        or q.args["from_"].this is not owner.table
        or q.args.get("having")
        or q.args["joins"][0].side != "LEFT"
    ):
        return
    join = q.args["joins"][0]
    on = set(_conjuncts(join.args["on"]))
    predicates = set(_outer_predicates(q))
    if (
        on - set(_linked(event.account, owner.account)) - {event.active}
        or predicates - {owner.active, event.active}
        or not ({owner.active, event.active} & (predicates | on))
    ):
        return
    dimensions = q.args["group"].expressions
    if not all(isinstance(c, exp.Column) and c.table == owner.alias for c in dimensions):
        return
    if q.args.get("order") and any(
        c.table == event.alias for c in q.args["order"].find_all(exp.Column)
    ):
        return
    status = event.enum(plan.partition_status)
    cases = {}
    for sel in q.selects:
        agg = sel.unalias()
        if agg in dimensions:
            continue
        role = _account_case(agg, event, owner, status)
        # 两个有流水的分类已明确，剩余项误数了全部流水。这里仅在问题明确
        # 要求三个互斥账号数、且没有额外流水指标时，才把该项还原成无流水账号数。
        if (
            not role
            and isinstance(agg, exp.Count)
            and agg.this == event.col(_key(event.fields))
            and event.count(agg)
            and set(cases) == {"present", "absent"}
            and not any(p.alias_or_name == "without_events" for p in q.selects)
        ):
            role = "empty"
            if sel.alias:
                sel.set("alias", exp.to_identifier("without_events"))
        if not role or role in cases:
            return
        cases[role] = agg
    if set(cases) != {"present", "absent", "empty"} or "ledger_match" in event.fields:
        return
    # 账号的历史标志 1 / 0 与未匹配产生的 NULL 分离。上游的账号唯一性已校验。
    matched = exp.Max(this=_branch(status))
    sub = (
        exp.select(event.account, matched.as_("ledger_match"))
        .from_(event.table.copy())
        .where(event.active)
        .group_by(event.account)
    )
    join.set("this", sub.subquery(event.alias))
    join.set("on", owner.account.eq(event.account))
    q.set("where", exp.Where(this=owner.active))
    flag = exp.column("ledger_match", table=event.alias)
    for key, test in (
        ("present", flag.eq(1)),
        ("absent", flag.eq(0)),
        ("empty", flag.is_(exp.Null())),
    ):
        cases[key].replace(exp.Sum(this=_branch(test)))
    return (
        "按本方账号预聚合历史流水，区分曾命中、有流水但从未命中和没有流水，避免一个账号进入多类。"
    )


def _exclude_status(q, event, owner, plan):
    if not _owner_links(q, event, owner) or q.args["joins"][0].side:
        return
    join = q.args["joins"][0]
    status = event.enum(plan.excluded_status)
    opposite = status.this.neq(status.expression)
    tests = _outer_predicates(q)
    on = list(_conjuncts(join.args["on"]))
    if set(on + tests) - set(_linked(event.account, owner.account)) - {
        event.active,
        owner.active,
        opposite,
    } or not {owner.active, event.active} <= set(on + tests):
        return
    having = q.args.get("having")
    if having:
        cond = having.this.unnest()
        if not (
            isinstance(cond, exp.EQ)
            and cond.expression == exp.Literal.number(0)
            and _condition(cond.this) == status
        ):
            return
    if not having and opposite not in tests + on:
        return
    dimensions = q.args["group"].expressions
    if not all(
        isinstance(c, exp.Column) and c.table in {event.alias, owner.alias} for c in dimensions
    ):
        return
    metrics = [s.unalias() for s in q.selects if s.unalias() not in dimensions]
    if (
        len(metrics) != 2
        or not any(event.count(m) for m in metrics)
        or not any(
            isinstance(m, exp.Count)
            and isinstance(m.this, exp.Distinct)
            and m.this.expressions in ([owner.account], [event.account])
            for m in metrics
        )
    ):
        return
    if "ledger_history" in (event.alias.lower(), owner.alias.lower()):
        return
    historical = replace(
        event, table=exp.alias_(exp.to_table(event.table.name), "ledger_history", table=True)
    )
    rejection = (
        exp.select("1")
        .from_(historical.table)
        .where(
            historical.account.eq(owner.account),
            historical.active,
            historical.enum(plan.excluded_status),
        )
    )
    # 外层必须保留该账号的全部流水。流水币种只影响最终分组，不能用于判定整户资格。
    leakage = owner.unit in dimensions
    q.set("having", None)
    q.set(
        "where",
        exp.Where(
            this=exp.and_(owner.active, event.active, exp.Not(this=exp.Exists(this=rejection)))
        ),
    )
    join.set("on", event.account.eq(owner.account))
    if leakage and not _event_currency(q, [event, owner]):
        return
    if event.unit not in q.args["group"].expressions:
        return
    return f"按账号跨币种排除有过{plan.excluded_status}流水的账户，仅在最终分组时拆分交易币种。"


def _unused_lookup(q, schema, dialect):
    """删除无引用、无筛选作用的主键左连接。右表的唯一性和无引用必须同时成立。"""
    tables, fields = _catalog(schema)
    joins = q.args.get("joins", [])
    if not joins:
        return
    last = joins[-1]
    if last.side != "LEFT":
        return
    key = last.this.name.lower()
    cols = fields.get(key)
    alias = last.this.alias_or_name
    if (
        not cols
        or key in internal_tables(dialect)
        or any(_SCOPE.search(c) or meta.get("type_discriminator") for c, meta in cols.items())
        or not _same_namespace([schema, *tables.values(), *cols.values()])
    ):
        return
    keys = [c for c, v in cols.items() if v.get("is_primary_key")]
    if len(keys) != 1:
        return
    pk = exp.column(keys[0], table=alias)
    tests = set(_conjuncts(last.args["on"]))
    tests.discard(exp.Not(this=pk.is_(exp.Null())))
    if len(tests) != 1:
        return
    edge = tests.pop()
    if not isinstance(edge, exp.EQ) or pk not in (edge.this, edge.expression):
        return
    peer = edge.this if edge.expression == pk else edge.expression
    if (
        not isinstance(peer, exp.Column)
        or not peer.table
        or peer.table == alias
        or peer.name != pk.name
    ):
        return
    if any(
        (not c.table or c.table.lower() == alias.lower()) and c.find_ancestor(exp.Join) is not last
        for c in q.find_all(exp.Column)
        if c.find_ancestor(exp.Select) is q
    ):
        return
    q.set("joins", joins[:-1])


def _account_membership(test, account, flow):
    if not isinstance(test, exp.In) or test.this not in (
        flow.account,
        flow.field(r"(?:交易)?对方账号"),
    ):
        return False
    nested = test.args.get("query")
    if not isinstance(nested, exp.Subquery) or not isinstance(nested.this, exp.Select):
        return False
    sub = nested.this
    return (
        _plain(sub, {"where"})
        and sub.args["from_"].this is account.table
        and sub.selects == [exp.column(account.account.name)]
        and _outer_predicates(sub) == [exp.column(account.active.this.name).eq(0)]
    )


def _role_filters(q, sources, events, owners, plan):
    """只接受角色连接、明确的方向与状态。其它条件即使看似重复也不删除。"""
    tests = _outer_predicates(q)
    for join in q.args["joins"]:
        tests.extend(_conjuncts(join.args["on"]))
    nested = [s for s in sources if s.table.find_ancestor(exp.Select) is not q]
    if nested:
        if (
            len(nested) != 1
            or nested[0].role != "owner"
            or nested[0].table.name != owners[0].table.name
        ):
            return False
        tests = [test for test in tests if not _account_membership(test, nested[0], events[0])]
    permitted = {s.active for s in events + owners}
    links = set()
    for event in events:
        peer = event.field(r"(?:交易)?对方账号")
        if any(
            not event.fields[c.name].get("column_type")
            or event.fields[c.name]["column_type"]
            != owners[0].fields[owners[0].account.name]["column_type"]
            for c in (peer, event.account)
        ):
            return False
        permitted.add(event.enum("成功"))
        if plan.positive_side:
            outgoing, incoming = event.enum("转账支出"), event.enum("转账收入")
            if outgoing.this != incoming.this:
                return False
            permitted.update(
                [
                    outgoing,
                    incoming,
                    outgoing.this.isin(outgoing.expression, incoming.expression),
                    outgoing.this.isin(incoming.expression, outgoing.expression),
                ]
            )
        else:
            permitted.add(event.enum(plan.direction))
        for col in (event.account, peer):
            permitted.add(exp.Not(this=col.is_(exp.Null())))
            for owner in owners:
                links.update(_linked(col, owner.account))
        for other in events:
            if other.alias != event.alias and plan.positive_side:
                permitted.update(_linked(peer, other.account))
    # 模型有时为已经存在于账户上的持有人 ID 额外自连一次账户表。
    # 只有该别名仅在自己的 ON 中出现，且连接键非空，才能判定它只会放大行数。
    # 两个真实角色之间的持有人比较则是业务条件，必须保留原查询交由其它规则处理。
    if plan.positive_side:
        for owner in owners:
            holder = owner.col(_holder(owner.fields))
            edge = owner.table.parent
            if (
                not isinstance(edge, exp.Join)
                or edge.side
                or owner.fields[holder.name].get("is_nullable") is not False
                or any(
                    c.table.lower() == owner.alias.lower() and c.find_ancestor(exp.Join) is not edge
                    for c in q.find_all(exp.Column)
                )
            ):
                continue
            local = set(_conjuncts(edge.args["on"]))
            nonnull = exp.Not(this=holder.is_(exp.Null()))
            for other in owners:
                if other.alias == owner.alias:
                    continue
                pairs = set(_linked(holder, other.col(_holder(other.fields))))
                if local & pairs and local <= pairs | {nonnull}:
                    permitted.update(local)
    return bool(set(tests) & links) and set(tests) <= permitted | links


_PARTY_FIELDS = {
    "风险等级": r"(?:风险|风控)等级",
    "开户渠道": "开户渠道",
    "类型": "账户类型",
    "用户ID": r"(?:平台)?用户(?:唯一)?(?:ID|编号)",
}


def _directional_sum(agg, side, events):
    """仅接受指定方向的本金合计，不把扣费、净额或其它业务条件混入本金。"""
    if not isinstance(agg, exp.Sum) or not isinstance(agg.this, exp.Case):
        return False
    return any(agg.this == _branch(s.enum(side), s.principal) for s in events)


def _parties(q, sources, events, owners, plan):
    if (
        not events
        or not owners
        or q.args.get("having")
        or len(q.selects) != 4
        or len(q.args["group"].expressions) != 3
        or len({s.table.name for s in events}) != 1
        or len({s.table.name for s in owners}) != 1
    ):
        return
    event, owner = events[0], owners[0]
    attribute = _PARTY_FIELDS[plan.party_attribute]
    attr = owner.field(attribute)
    first, second, currency, metric = (sel.unalias() for sel in q.selects)
    if attr.name in event.fields or currency not in [event.unit, *(s.unit for s in owners)]:
        return
    direct = [s.field(attribute) for s in owners]
    # 列序不一定等于问句中提及的顺序。角色别名只能作为拒绝覆盖的证据，
    # 不能凭别名选择关联路径或交换付款人与收款人。
    payer_names = {"sender", "payer", "pay", "remitter"}
    receiver_names = {"receiver", "recipient", "payee", "receive", "beneficiary"}
    conflicts = (
        (receiver_names, payer_names) if not plan.receiver_first else (payer_names, receiver_names)
    )
    if any(
        set(sel.alias.lower().split("_")) & wrong for sel, wrong in zip(q.selects[:2], conflicts)
    ):
        return
    # 可以纠正投影中缺失的限定符，但不猜测属性名或覆盖任意表达式。
    if not all(isinstance(c, exp.Column) and c.name == attr.name for c in (first, second)):
        # 互补的 CASE 可能已经正确按方向取值。仅在两个角色错误地复用
        # 完全相同的表达式时，才有依据重建双方的动态匹配。
        if not plan.positive_side or len(direct) != 2 or first != second:
            return
        if not any(
            first == _branch(event.enum(direction), a, b)
            for direction in ("转账支出", "转账收入")
            for a, b in (direct, direct[::-1])
        ):
            return
    if plan.positive_side:
        negative = "转账收入" if plan.positive_side == "转账支出" else "转账支出"
        if (
            not isinstance(metric, exp.Sub)
            or not _directional_sum(metric.this, plan.positive_side, events)
            or not _directional_sum(metric.expression, negative, events)
        ):
            return
    elif (
        len(events) != 1
        or len(owners) > 2
        or metric != exp.Sum(this=event.principal)
        or len(owners) == 2
        and first in direct
        and second in direct
        and first != second
    ):
        return
    if not _role_filters(q, sources, events, owners, plan):
        return
    keys = [first, second, currency]
    if q.args["group"].expressions not in (
        keys,
        [exp.column(s.alias_or_name) for s in q.selects[:3]],
    ):
        return
    # ORDER BY 的引用遵循输出位置。重复引用同名字段时不任意猜测排序方向。
    order = q.args.get("order")
    if order and [item.this for item in order.expressions] != q.args["group"].expressions:
        return
    if event.alias.lower() in {"ledger_payer", "ledger_recipient"}:
        return
    payer, receiver = [
        replace(owner, table=exp.alias_(exp.to_table(owner.table.name), alias, table=True))
        for alias in ("ledger_payer", "ledger_recipient")
    ]
    peer = event.field(r"(?:交易)?对方账号")
    payer_key, receiver_key = event.account, peer
    principal = event.principal
    if plan.positive_side:
        outgoing, incoming = event.enum("转账支出"), event.enum("转账收入")
        payer_key = _branch(outgoing, event.account, peer)
        receiver_key = _branch(outgoing, peer, event.account)
        principal = _branch(
            event.enum(plan.positive_side), principal, exp.Neg(this=principal.copy())
        )
        kind = outgoing.this.isin(outgoing.expression, incoming.expression)
    else:
        kind = event.enum(plan.direction)
        if plan.direction == "转账收入":
            payer_key, receiver_key = receiver_key, payer_key
    dims = [payer.field(attribute), receiver.field(attribute)]
    if plan.receiver_first:
        dims.reverse()
    dims.append(event.unit)
    q.set("from_", exp.From(this=event.table.copy()))
    q.set("joins", [])
    for side, key in ((payer, payer_key), (receiver, receiver_key)):
        q.join(
            side.table,
            on=exp.and_(side.account.eq(key), side.active),
            join_type="INNER",
            copy=False,
        )
    q.set("where", exp.Where(this=exp.and_(event.active, event.enum("成功"), kind)))
    q.set(
        "expressions",
        [
            exp.alias_(value, old.alias) if old.alias else value
            for old, value in zip(q.selects, [*dims, exp.Sum(this=principal)], strict=True)
        ],
    )
    q.set("group", exp.Group(expressions=[c.copy() for c in dims]))
    if order:
        for item, col in zip(order.expressions, dims, strict=True):
            item.set("this", col.copy())
    if plan.positive_side:
        return f"按支出和收入方向还原付款、收款账号，逐笔匹配双方账户。{plan.positive_side}本金取正，另一方向取负，保留单边流水。"
    return "按交易方向区分付款和收款账户，分别关联两端属性，按流水币种汇总。"


def _shared_count_scope(q, event, owner, plan):
    """收款方去重与交易笔数共享输入总体。只把前者遗漏的公共限制补到 ON。"""
    if (
        len(q.selects) != 3
        or not _owner_links(q, event, owner)
        or q.args["joins"][0].side != "LEFT"
        or q.selects[0].unalias() != owner.account
    ):
        return
    count, distinct = [s.unalias().copy() for s in q.selects[1:]]
    for expr in (count, distinct):
        for col in expr.find_all(exp.Column):
            if (
                col.table == owner.alias
                and col.name not in owner.fields
                and col.name in event.fields
            ):
                col.set("table", exp.to_identifier(event.alias))
    if not (
        isinstance(count, exp.Count)
        and isinstance(count.this, exp.Case)
        and isinstance(distinct, exp.Count)
        and isinstance(distinct.this, exp.Distinct)
        and len(distinct.this.expressions) == 1
    ):
        return
    peer = event.field(r"(?:交易)?对方账号")
    peer_case = distinct.this.expressions[0]
    if (
        not isinstance(peer_case, exp.Case)
        or len(peer_case.args["ifs"]) != 1
        or len(count.this.args["ifs"]) != 1
    ):
        return
    conditions = [event.enum("成功"), event.enum(plan.direction)]
    payee = peer_case.args["ifs"][0]
    if (
        payee.args["true"] != peer
        or set(_conjuncts(count.this.args["ifs"][0].this)) != set(conditions)
        or set(_conjuncts(payee.this))
        != {exp.Not(this=peer.is_(exp.Null())), peer.neq(exp.Literal.string(""))}
    ):
        return
    join = q.args["joins"][0]
    present = set(_conjuncts(join.args["on"])) | set(_outer_predicates(q))
    missing = [test for test in conditions if test not in present]
    if missing:
        # 只在候选树中补齐。下游统一验证右表条件并移动到 ON，拒绝则丢弃整个候选。
        q.where(*missing, copy=False)


def _repair(q: exp.Select, plan: LedgerIntent, schema: dict, dialect: str):
    if plan.positive_side:
        _unused_lookup(q, schema, dialect)
    sources = _sources(q, schema, dialect)
    direct = _direct(q, sources)
    events = [s for s in direct if s.role == "event"]
    owners = [s for s in direct if s.role == "owner"]
    if not events or not owners or len(events) + len(owners) != len(direct):
        return
    if plan.party_attribute:
        return _parties(q, sources, events, owners, plan)
    if len(sources) != 2 or len(direct) != 2:
        return
    event, owner = events[0], owners[0]
    if plan.preserve_accounts:
        check = TransactionCheck(
            active=True, active_roles=("owner", "event"), kind=plan.direction, keep_accounts=True
        )
        _active_roles(q, sources, check)
        _shared_count_scope(q, event, owner, plan)
        return _preserve_accounts(q, event, owner, check)
    if plan.partition_status:
        return _partition(q, event, owner, plan)
    if plan.excluded_status:
        return _exclude_status(q, event, owner, plan)


def repair_ledger(
    sql: str, dialect: str, question: str, schema_info: dict
) -> tuple[str, list[str]] | None:
    """仅为普通生成链提供候选，仍须重新走只读、授权和列绑定校验。"""
    if not sql or dialect not in {"mysql", "sqlite"} or not schema_info:
        return
    plan = ledger_intent(question)
    if not plan.guidance():
        return
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(q := statements[0], exp.Select):
            return
        if (
            not q.args.get("group")
            or not q.args.get("joins")
            or not _table(q.args["from_"].this)
            or any(
                any(v for k, v in t.args.items() if k not in {"this", "alias"})
                for t in q.find_all(exp.Table)
            )
            or not _plain(q, {"group", "order", "joins", "where", "having"})
            or any(v for k, v in q.args["group"].args.items() if k != "expressions")
            or any(
                not _table(j.this)
                or j.side not in ("", "LEFT")
                or j.kind not in ("", "INNER", "OUTER")
                or j.method
                or not j.args.get("on")
                for j in q.args["joins"]
            )
            or q.find(
                exp.Hint,
                exp.Or,
                exp.Window,
                exp.Lock,
                exp.Into,
                exp.SetOperation,
                exp.CTE,
                exp.Exists,
            )
            or any(
                n.comments
                or isinstance(n, exp.Identifier)
                and (n.quoted or not _NAME.fullmatch(n.name))
                or isinstance(n, exp.Column)
                and (n.db or n.catalog)
                for n in q.walk()
            )
        ):
            return
        original = q.copy()
        note = _repair(q, plan, schema_info, dialect)
        if not note or q == original:
            return
        rendered = q.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        parsed = parse(rendered, read=dialect)
        if (
            len(parsed) == 1
            and parsed[0].sql(dialect=dialect) == rendered
            and not validate_column_bindings(rendered, schema_info, dialect)
        ):
            return rendered, [note]
    except (
        SqlglotError,
        AttributeError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        StopIteration,
        RecursionError,
    ):
        return
