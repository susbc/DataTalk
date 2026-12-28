"""根据已输出的维度、角色和显式元数据校验关联粒度。不给未知关系补条件。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse, parse_one
from sqlglot.errors import SqlglotError

from ..chain.entity_plan import entity_plan
from ..chain.semantic_terms import semantic_text
from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .column_binding import validate_column_bindings
from .join_repair import _NAME, _SCOPE, _SIMPLE, _catalog, _same_namespace
from .metric_repair import _distinct_arg
from .path_repair import _base, _link, _owns, _table, _valid_path
from .role_scope_repair import _deleted, _kind, _meta
from .validator import internal_tables


def _field(cols, pattern):
    matches = [k for k in cols if re.search(pattern, _meta(cols, k))]
    return matches[0] if len(matches) == 1 else None


def _cases(q):
    result = []
    for s in q.selects:
        x = s.unalias()
        if isinstance(x, exp.Sum) and isinstance(x.this, exp.Case):
            case = x.this
            if (
                case.this
                or case.args.get("default") != exp.Literal.number(0)
                or len(case.args["ifs"]) != 1
            ):
                return []
            result.append(case.args["ifs"][0])
    return result


def _both(a, b, k, op=exp.EQ):
    return op(this=exp.column(k, table=a), expression=exp.column(k, table=b))


def _pair(q, aliases, fields):
    """每对账号用账号本身去重，类型只判不等，不应用第二个方向条件截断样本。"""
    if len(aliases) != 2 or len(set(aliases.values())) != 1 or not q.args.get("where"):
        return None
    a, b = aliases
    cols = fields[aliases[a]]
    acct = _field(cols, r"^(?:资金账号|账户号)")
    channel = _field(cols, r"^开户渠道")
    currency = _field(cols, r"^币种")
    kind = _field(cols, r"^账户类型")
    flag = _deleted(cols)
    if (
        not all((acct, channel, currency, kind, flag))
        or not _unique_key(cols, acct)
        or not re.match("VARCHAR|CHAR|STRING|TEXT", _kind(cols, acct))
    ):
        return None
    join = q.args["joins"][0]
    if join.side or len(q.selects) != 4:
        return None
    terms = [*_conjuncts(join.args["on"]), *_conjuncts(q.args["where"].this)]
    base = [
        _both(a, b, channel),
        _both(a, b, currency),
        exp.column(flag, table=a).eq(0),
        exp.column(flag, table=b).eq(0),
    ]
    if len(terms) != 6 or not all(x in terms for x in base):
        return None
    small, large, ch, cur = [s.unalias() for s in q.selects]
    if ch != exp.column(channel, table=a) or cur != exp.column(currency, table=a):
        return None
    less = _both(a, b, acct, exp.LT)
    different = _both(a, b, kind, exp.NEQ)
    if (
        small == less.this
        and large == less.expression
        and less in terms
        and not q.args.get("group")
        and not q.args.get("having")
    ):
        narrower = next(
            (t for t in terms if t in (_both(a, b, kind, exp.LT), _both(a, b, kind, exp.GT))), None
        )
        if not narrower:
            return None
        narrower.replace(different)
        return "账号的字典序已唯一确定配对方向。类型只要求不同，避免漏掉类型次序相反的账号对。"
    # 仅在能证明 CASE 与分组都使用了类型而非账号、HAVING 只是非空计数时恢复逐对输出。
    primary = [k for k, v in cols.items() if v.get("is_primary_key")]
    group, having = q.args.get("group"), q.args.get("having")
    if (
        len(primary) != 1
        or not group
        or not having
        or q.args.get("order")
        or different not in terms
        or group.expressions != [ch, cur, different.this, different.expression]
        or not isinstance(having.this, exp.GT)
        or having.this.expression != exp.Literal.number(0)
        or not isinstance(having.this.this, exp.Count)
        or not isinstance(having.this.this.this, exp.Distinct)
        or having.this.this.this.expressions != [less.this, less.expression]
    ):
        return None
    by_id = next((t for t in terms if t == _both(a, b, primary[0], exp.LT)), None)
    if by_id is None:
        return None
    for case, x, y in ((small, less.this, less.expression), (large, less.expression, less.this)):
        if (
            not isinstance(case, exp.Case)
            or case.this
            or len(case.args["ifs"]) != 1
            or case.args["ifs"][0].this != _both(a, b, kind, exp.LT)
            or case.args["ifs"][0].args.get("true") != x
            or case.args.get("default") != y
        ):
            return None
    by_id.replace(less)
    small.replace(less.this.copy())
    large.replace(less.expression.copy())
    q.set("group", None)
    q.set("having", None)
    return "按账号字典序逐对输出，避免按类型合并不同账号对。"


def _activity(q, aliases, fields):
    if (
        len(aliases) != 3
        or len(set(aliases.values())) != 3
        or not q.args.get("group")
        or not q.args.get("where")
        or len(q.selects) != 4
        or not all(j.side == "LEFT" for j in q.args["joins"])
    ):
        return None
    root, account, flow = aliases
    parent, owner, events = (fields[t] for t in aliases.values())
    subject, risk, channels, failed = (s.unalias() for s in q.selects)
    channel = _distinct_arg(channels)
    if (
        not all(isinstance(c, exp.Column) for c in (subject, risk, channel))
        or (subject.table, risk.table, channel.table) != (root, root, flow)
        or "对象" not in _meta(parent, subject.name)
        or "风险" not in _meta(parent, risk.name)
        or "支付渠道" not in _meta(events, channel.name)
        or q.args["group"].expressions != [subject, risk]
    ):
        return None
    cases = _cases(q)
    if (
        len(cases) != 1
        or not isinstance(failed, exp.Sum)
        or cases[0].args["true"] != exp.Literal.number(1)
    ):
        return None
    cond = cases[0].this
    if (
        not isinstance(cond, exp.NEQ)
        or not isinstance(cond.this, exp.Column)
        or cond.this.table != flow
        or not isinstance(cond.expression, exp.Literal)
        or not cond.expression.is_int
    ):
        return None
    comment = _meta(events, cond.this.name)
    # 成功的补集还包括处理中、待确认等状态。失败仅以字典明确的枚举为准。
    failure = re.findall(r"(?<!\d)(\d+)\s*[-:：]\s*失败(?=$|[\s,，、;；])", comment)
    if (
        len(failure) != 1
        or failure[0] == cond.expression.this
        or not re.search(
            rf"(?<!\d){cond.expression.this}\s*[-:：]\s*成功(?=$|[\s,，、;；])", comment
        )
    ):
        return None
    join1, join2 = q.args["joins"]
    links = [list(_conjuncts(j.args["on"])) for j in (join1, join2)]
    acct = _field(owner, r"^资金账号")
    holder = _field(owner, r"用户(?:唯一)?(?:ID|编号)")
    if (
        not acct
        or not holder
        or not _unique_key(owner, acct)
        or _both(account, flow, acct) not in links[1]
        or subject.copy().eq(exp.column(holder, table=account)) not in links[0]
    ):
        return None
    for alias, cols, tests in (
        (root, parent, list(_conjuncts(q.args["where"].this))),
        (account, owner, links[0]),
        (flow, events, links[1]),
    ):
        flag = _deleted(cols)
        if not flag or exp.column(flag, table=alias).eq(0) not in tests:
            return None
    if any(c == cond.this and c is not cond.this for c in q.find_all(exp.Column)):
        return None
    cond.replace(cond.this.copy().eq(exp.Literal.number(failure[0])))
    return f"按状态注释仅统计失败编码 {failure[0]}，不把处理中等其他非成功状态算作失败。"


def _refund(q, aliases, tables, fields, schema, dialect, text):
    """退款、原订单、买家、地域四个角色。日期仅用在两项条件求和。"""
    joins = q.args.get("joins") or []
    if (
        len(aliases) != 3
        or len(set(aliases.values())) != 3
        or len(q.selects) != 4
        or not q.args.get("group")
        or q.args.get("where")
        or q.args.get("having")
        or any(j.side for j in joins)
    ):
        return None
    refund, order, last = aliases
    r, o, x = aliases.values()
    day, region = (s.unalias() for s in q.selects[:2])
    if (
        not isinstance(day, exp.Column)
        or day.table != refund
        or day.name.lower() not in text
        or not isinstance(region, exp.Column)
        or region.table != last
        or q.args["group"].expressions != [day, region]
        or q.args.get("order")
        and any(t.this not in (day, region) for t in q.args["order"].expressions)
    ):
        return None
    key = _link(r, o, fields)
    if (
        not key
        or not _owns(o, fields[o], key)
        or "订单" not in _meta(fields[o], key)
        or joins[0].args["on"] != _both(refund, order, key)
        or not _kind(fields[r], day.name)
        or _kind(fields[r], day.name) != _kind(fields[o], day.name)
    ):
        return None
    cases = _cases(q)
    if len(cases) != 2 or cases[0].args["true"] != cases[1].args["true"]:
        return None
    amount = cases[0].args["true"]
    if (
        not isinstance(amount, exp.Column)
        or amount.table != refund
        or "退款金额" not in _meta(fields[r], amount.name)
        or cases[0].this != _both(refund, order, day.name)
        or cases[1].this
        not in (_both(refund, order, day.name, exp.GT), _both(refund, order, day.name, exp.GTE))
    ):
        return None
    tests = list(_conjuncts(joins[1].args["on"]))
    dates = [_both(a, last, day.name) for a in (refund, order)]
    keys = [e for e in tests if e not in dates]
    partition = fields[x].get(day.name.lower(), {})
    if (
        len(tests) not in (1, 2)
        or len(keys) != 1
        or not isinstance(keys[0], exp.EQ)
        or len(tests) > 1
        and (
            not partition
            or tables[x].get("partition_keys")
            or any(partition.get(k) for k in ("is_primary_key", "is_partition", "is_partition_key"))
        )
        or any(
            c.name.lower() == day.name.lower() and (c.table == last and _meta(fields[x], c.name))
            for c in joins[1].args["on"].find_all(exp.Column)
        )
    ):
        return None
    user = keys[0].this.name.lower()
    if (
        keys[0] != _both(order, last, user)
        or not re.search(r"用户|买家", _meta(fields[o], user))
        or not re.search(r"注册城市|档案.*城市", text)
        or len(tests) > 1
        and day.name.lower() not in {"dt", "ds"}
    ):
        return None
    # 无论错误落在用户表还是城市表，都必须只有一条原始实体路径。
    possible = []
    for u, ucols in fields.items():
        if (
            not _base(u, ucols)
            or u in {r, o}
            or _link(o, u, fields) != user
            or not _owns(u, ucols, user)
        ):
            continue
        for city, cols in fields.items():
            if (
                city in {u, r, o}
                or x not in {city, u}
                or not _base(city, cols)
                or not re.fullmatch(r"省份?(?:代码|编码)", _meta(cols, region.name))
            ):
                continue
            area = _link(u, city, fields)
            if (
                area
                and _owns(city, cols, area)
                and "城市" in _meta(cols, area)
                and region.name.lower() not in ucols
                and user not in cols
            ):
                possible.append((u, city, area))
    if len(possible) != 1:
        return None
    profile, city, area = possible[0]
    if (
        not _valid_path(schema, tables, fields, {r, o, profile, city}, dialect)
        or any(_deleted(fields[n]) for n in (r, o, profile, city))
        or any(
            re.search("快照|历史|拉链", tables[n].get("table_comment") or "")
            for n in (profile, city)
        )
    ):
        return None
    fresh = "region_source"
    if fresh in {a.lower() for a in aliases}:
        return None
    person, place = (last, fresh) if x == profile else (fresh, last)

    def linked(name, alias, prev, field):
        table = exp.Table(
            this=exp.to_identifier(tables[name]["table_name"]),
            alias=exp.TableAlias(this=exp.to_identifier(alias)),
        )
        return exp.Join(this=table, kind="INNER", on=_both(prev, alias, field))

    q.set(
        "joins", [joins[0], linked(profile, person, order, user), linked(city, place, person, area)]
    )
    refs = [c for c in q.find_all(exp.Column) if c == region]
    for c in refs:
        c.set("table", exp.to_identifier(place))
    cases[1].set("this", _both(refund, order, day.name, exp.GT))
    return f"经 {profile} 的注册城市和 {city} 的省份编码分组，日期仅比较退款和下单两侧，次日起计入后退款。"


def repair_entity(
    sql: str, dialect: str, schema: dict, question: str
) -> tuple[str, list[str]] | None:
    plan = entity_plan(question)
    if not sql or dialect not in {"mysql", "sqlite", "hive", "spark"} or len(plan.guidance()) != 1:
        return None
    text = semantic_text(question).casefold()
    if re.search(
        r"跨库|租户|版本|历史|拉链|快照|分区|不要|不按|无须|禁止|不要求|"
        r"非成功|不成功|除成功|未成功|处理中也算|类型较小|按类型排序|档案日期|同日档案",
        text,
    ):
        return None
    try:
        stmts = parse(sql, read=dialect)
        if len(stmts) != 1 or not isinstance(stmts[0], exp.Select):
            return None
        q = stmts[0]
        joins = q.args.get("joins") or []
        if (
            not q.args.get("from_")
            or not joins
            or any(
                j.method or j.kind not in ("", "INNER", "OUTER") or not j.args.get("on")
                for j in joins
            )
            or any(
                not isinstance(n, (*_SIMPLE, exp.Case, exp.If, exp.Having))
                or n.comments
                or isinstance(n, exp.Identifier)
                and (n.quoted or not _NAME.fullmatch(n.name))
                or isinstance(n, exp.Column)
                and (not n.table or n.db or n.catalog)
                for n in q.walk()
            )
            or any(
                v
                and k
                not in {
                    "expressions",
                    "from_",
                    "joins",
                    "group",
                    "where",
                    "having",
                    "order",
                    "distinct",
                }
                for k, v in q.args.items()
            )
        ):
            return None
        sources = [q.args["from_"].this, *(j.this for j in joins)]
        if not all(_table(t) for t in sources):
            return None
        aliases = {t.alias_or_name: t.name.lower() for t in sources}
        if len({a.lower() for a in aliases}) != len(sources):
            return None
        tables, fields = _catalog(schema)
        names = set(aliases.values())
        if (
            names & internal_tables(dialect)
            or not all(fields.get(n) for n in names)
            or any(
                _SCOPE.search(k) or col.get("type_discriminator")
                for t in names
                for k, col in fields[t].items()
            )
            or any(
                (edge.get(side) or "").lower() in names
                for edge in schema.get("relationships") or ()
                for side in ("from_table", "to_table")
            )
            or not _same_namespace(
                [schema, *(row for t in names for row in (tables[t], *fields[t].values()))]
            )
        ):
            return None
        if plan.account_pairs:
            note = _pair(q, aliases, fields)
        elif plan.subject_activity:
            note = _activity(q, aliases, fields)
        else:
            note = _refund(q, aliases, tables, fields, schema, dialect, text)
        if not note:
            return None
        candidate = q.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(candidate, read=dialect) != q or validate_column_bindings(
            candidate, schema, dialect
        ):
            return None
        return candidate, [note]
    except (SqlglotError, TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return None
