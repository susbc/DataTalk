"""用交易列注释、枚举与查询中已有的条件核对交易双方的范围。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from ..chain.flow_plan import flow_plan
from ..chain.semantic_terms import semantic_text
from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .column_binding import validate_column_bindings
from .filter_repair import _enum
from .group_scope_repair import _active_filter
from .join_repair import _NAME, _SCOPE, _catalog, _same_namespace
from .path_repair import _table
from .role_scope_repair import _deleted
from .series_repair import _label, _plain
from .validator import internal_tables


def _field(cols, pattern, fallback=""):
    """以业务注释确认字段，缺少注释时只接受约定明确的标识符。"""
    choices = [
        k
        for k, c in cols.items()
        if re.fullmatch(pattern, _label(c), re.I)
        or not _label(c)
        and fallback
        and re.fullmatch(fallback, k, re.I)
    ]
    return choices[0] if len(choices) == 1 else None


def _code(cols, label):
    pairs = [(k, code) for k, c in cols.items() if (code := _enum(c, label)) is not None]
    if len(pairs) != 1:
        return None
    key, code = pairs[0]
    return key, exp.Literal.number(code)


def _account_key(cols):
    return _field(cols, r"(?:资金|本方)账号")


def _unit(cols):
    return _field(cols, r"(?:交易)?币种", r"(?:trans_)?currency(?:_code)?")


def _stamp(cols):
    return _field(cols, r"(?:交易)?创建时间", r"create(?:d)?_(?:time|at)")


def _counted(item, alias, cols):
    event = _field(cols, r"(?:平台)?交易单号")
    count = item.unalias()
    return (
        isinstance(count, exp.Count)
        and not count.expressions
        and (
            count.this == exp.Star()
            or event
            and _unique_key(cols, event)
            and cols[event].get("is_nullable") is False
            and count.this == exp.column(event, table=alias)
        )
    )


def _holder(q, aliases, fields, tables, schema):
    """主体为流水；名单仅用于条件计数，不能把未列入名单的流水从总体删去。"""
    if (
        len(set(aliases.values())) != 3
        or len(q.args.get("joins") or ()) != 2
        or not _plain(q, {"where", "group", "joins", "order"})
        or len(q.selects) != 3
        or not q.args.get("group")
    ):
        return None
    owner, txn, ban = aliases
    accounts, events, targets = [fields[aliases[a]] for a in aliases]
    first, second = q.args["joins"]
    own = _account_key(accounts)
    account = _account_key(events)
    user = _field(accounts, r"(?:平台)?用户(?:唯一)?(?:ID|编号)")
    marked = _field(targets, r"(?:拉黑|名单)对象(?:ID|编号)?")
    kind = _code(targets, "用户")
    dates = (_stamp(events), _stamp(targets))
    units = (_unit(accounts), _unit(events))
    flags = [_deleted(cols) for cols in (accounts, events, targets)]
    if (
        not all((own, account, user, marked, kind, *dates, *units, *flags))
        or not _unique_key(accounts, own)
        or not accounts[own].get("column_type")
        or accounts[own]["column_type"] != events[account].get("column_type")
        or first.side
        or first.kind not in ("", "INNER")
        or first.method
        or first.args.get("on") != exp.column(own, table=owner).eq(exp.column(account, table=txn))
        or second.side != "LEFT"
        or second.kind not in ("", "OUTER")
        or second.method
        or not second.args.get("on")
        or flags[2] != "is_deleted"
        or not _active_filter(schema, tables, fields, aliases[ban])
        or not _counted(q.selects[1], txn, events)
    ):
        return None
    links = {
        exp.column(user, table=owner).eq(exp.column(marked, table=ban)),
        exp.column(kind[0], table=ban).eq(kind[1]),
    }
    active = exp.column(flags[2], table=ban).eq(0)
    existing = set(_conjuncts(second.args["on"]))
    if existing != links and existing != links | {active}:
        return None
    if set(_conjuncts(q.args["where"].this)) != {
        exp.column(flags[0], table=owner).eq(0),
        exp.column(flags[1], table=txn).eq(0),
    }:
        return None
    condition = exp.GTE(
        this=exp.column(dates[0], table=txn), expression=exp.column(dates[1], table=ban)
    )
    subtotal = exp.Sum(this=exp.Case().when(condition, 1).else_(0))
    if q.selects[2].unalias() != subtotal:
        return None
    old = exp.column(units[0], table=owner)
    new = exp.column(units[1], table=txn)
    dimension = q.selects[0].unalias()
    group = q.args["group"]
    if (
        dimension not in (old, new)
        or group.expressions != [dimension]
        or dimension == new
        and active in existing
    ):
        return None
    if order := q.args.get("order"):
        if any(o.this != dimension for o in order.expressions):
            return None
        for term in order.expressions:
            term.set("this", new.copy())
    dimension.replace(new)
    group.set("expressions", [new.copy()])
    if active not in existing:
        second.set("on", exp.and_(second.args["on"], active))
    return "以交易币种统计流水总数，把名单的未删除条件放在左连接中，未匹配名单的交易仍计入总数。"


def _no_incoming(q, aliases, fields, tables, schema, dialect):
    """只补同库唯一账户主键的资格检查，不把外层分组币种引入全币种排除子查询。"""
    if (
        len(aliases) != 2
        or len(set(aliases.values())) != 1
        or len(q.selects) != 4
        or not _plain(q, {"where", "having", "group", "order"})
        or not q.args.get("having")
        or not q.args.get("group")
    ):
        return None
    a, b = aliases
    cols = fields[aliases[a]]
    key = _account_key(cols)
    unit = _unit(cols)
    fee = _field(cols, r"手续费(?:金额)?")
    flag = _deleted(cols)
    success, outgoing, incoming = (_code(cols, label) for label in ("成功", "转账支出", "转账收入"))
    if (
        not all((key, unit, fee, flag, success, outgoing, incoming))
        or outgoing[0] != incoming[0]
        or cols[key].get("is_nullable") is not False
        or flag != "is_deleted"
        or not _active_filter(schema, tables, fields, aliases[a])
        or not _counted(q.selects[2], a, cols)
    ):
        return None
    dims = [exp.column(k, table=a) for k in (key, unit)]
    if (
        [s.unalias() for s in q.selects[:2]] != dims
        or q.args["group"].expressions != dims
        or q.selects[-1].unalias() != exp.Sum(this=exp.column(fee, table=a))
        or q.args.get("order")
        and any(t.this not in dims for t in q.args["order"].expressions)
    ):
        return None
    test = q.args["having"].this
    if (
        not isinstance(test, exp.Not)
        or not isinstance(test.this, exp.In)
        or test.this.this != dims[0]
    ):
        return None
    sub = test.this.args["query"].this
    if (
        not isinstance(sub, exp.Select)
        or not _plain(sub, {"where", "distinct"})
        or not sub.args.get("where")
        or sub.selects != [exp.column(key, table=b)]
        or sub.args["from_"].this.alias_or_name != b
    ):
        return None
    for item, alias, kind in ((q, a, outgoing), (sub, b, incoming)):
        predicates = set(_conjuncts(item.args["where"].this))
        wanted = {exp.column(name, table=alias).eq(code) for name, code in (kind, success)}
        live = exp.column(flag, table=alias).eq(0)
        if predicates != wanted | {live} and not (item is q and predicates == wanted):
            return None
    candidates = [
        n
        for n, c in fields.items()
        if n != aliases[a]
        and _account_key(c) == key
        and _unique_key(c, key)
        and c[key].get("column_type") == cols[key].get("column_type")
        and _field(c, r"(?:平台)?用户(?:唯一)?(?:ID|编号)")
        and _deleted(c) == flag
    ]
    if len(candidates) != 1:
        return None
    name = candidates[0]
    master = tables[name]["table_name"]
    if (
        not _NAME.fullmatch(master)
        or name in internal_tables(dialect)
        or not re.search(r"(?:资金|主)账户", tables[name].get("table_comment") or "")
        or re.search(r"快照|汇总|备份|归档|历史", tables[name].get("table_comment") or "")
        or fields[name][key].get("is_nullable") is not False
        or any(_SCOPE.search(k) or c.get("type_discriminator") for k, c in fields[name].items())
        or not _same_namespace(
            [schema, tables[name], tables[aliases[a]], *fields[name].values(), *cols.values()]
        )
        or _enum(fields[name][flag], "未删") != "0"
        or not cols[key].get("column_type")
        or any(
            (r.get(k) or "").lower() in (name, aliases[a])
            for r in schema.get("relationships") or ()
            for k in ("from_table", "to_table")
        )
        or "flow_owner" in {k.lower() for k in aliases}
    ):
        return None
    link = dims[0].eq(exp.column(key, table="flow_owner"))
    q.join(
        exp.alias_(exp.to_table(master), "flow_owner", table=True),
        on=link,
        join_type="INNER",
        copy=False,
    )
    for alias in (a, "flow_owner"):
        predicate = exp.column(flag, table=alias).eq(0)
        if predicate not in _conjuncts(q.args["where"].this):
            q.where(predicate, copy=False)
    return "按唯一资金账号限定未删除账户和转出流水；转入资格仍跨全部币种检查。"


def _lag(q, cols):
    """将 WHERE 中对上一笔的引用提前投影到同窗口的 CTE，保留原有行号条件。"""
    ctes = q.ctes
    if (
        len(ctes) != 1
        or q.args["with_"].args.get("recursive")
        or ctes[0].alias_column_names
        or not _plain(q, {"with_", "where"})
        or len(q.selects) != 3
    ):
        return None
    cte = ctes[0]
    source = q.args["from_"].this
    inner = cte.this
    if (
        source.name != cte.alias
        or not isinstance(inner, exp.Select)
        or not _plain(inner, {"where"})
        or not inner.args.get("from_")
        or not inner.args.get("where")
        or source.name.lower() == inner.args["from_"].this.name.lower()
        or not all(isinstance(p, exp.Column) for p in inner.selects[:-1])
        or not inner.selects
        or not inner.selects[-1].alias
    ):
        return None
    dimensions = {p.name: p for p in inner.selects[:-1]}
    number = inner.selects[-1]
    row = number.unalias()
    if (
        len(dimensions) != len(inner.selects) - 1
        or number.alias.lower() in cols
        or not isinstance(row, exp.Window)
        or not isinstance(row.this, exp.RowNumber)
        or not row.args.get("order")
        or row.args.get("spec")
        or row.args.get("alias")
        or any(
            c.name not in cols or c.table not in ("", inner.args["from_"].this.alias_or_name)
            for c in inner.find_all(exp.Column)
        )
    ):
        return None
    account = _account_key(cols)
    unit = _unit(cols)
    stamp = _stamp(cols)
    event = _field(cols, r"(?:平台)?交易单号")
    amount = _field(cols, r"(?:交易)?本金(?:金额)?")
    keys = (account, unit, stamp, event, amount)
    order = row.args["order"].expressions
    if (
        not all(keys)
        or set(keys) != dimensions.keys()
        or not _unique_key(cols, event)
        or cols[event].get("is_nullable") is not False
        or row.args.get("partition_by") != [dimensions[account], dimensions[unit]]
        or [k.this for k in order] != [dimensions[stamp], dimensions[event]]
        or any(k.args.get("desc") for k in order)
    ):
        return None
    first, second, last = q.selects
    lag = second.unalias()
    alias = source.alias_or_name
    if (
        first.unalias() != exp.column(event, table=alias)
        or last.unalias() != exp.column(amount, table=alias)
        or not second.alias
        or second.alias.lower() in cols
        or second.alias.lower() == number.alias.lower()
        or not isinstance(lag, exp.Window)
        or not isinstance(lag.this, exp.Lag)
        or lag.this.this != last.unalias()
        or lag.this.args.get("default") is not None
        or lag.this.args.get("offset") not in (None, exp.Literal.number(1))
    ):
        return None
    previous = lag.copy()
    for col in list(previous.find_all(exp.Column)):
        if col.table != alias or col.name not in dimensions:
            return None
        col.replace(dimensions[col.name].copy())
    shape = previous.copy()
    shape.set("this", row.this.copy())
    if shape != row:
        return None
    tests = list(_conjuncts(q.args["where"].this))
    identity = exp.GT(this=exp.column(number.alias, table=alias), expression=exp.Literal.number(1))
    comparison = exp.LT(this=last.unalias().copy(), expression=lag.copy())
    if len(tests) != 2 or set(tests) != {identity, comparison}:
        return None
    status = _code(cols, "成功")
    flag = _deleted(cols)
    scope = list(_conjuncts(inner.args["where"].this))
    if (
        not status
        or not flag
        or len(scope) != 2
        or not all(isinstance(t, exp.EQ) and isinstance(t.this, exp.Column) for t in scope)
        or {(t.this.name, t.expression) for t in scope} != {status, (flag, exp.Literal.number(0))}
    ):
        return None
    inner.append("expressions", previous.as_(second.alias))
    for part in [second, q.args["where"]]:
        part.find(exp.Window).replace(exp.column(second.alias, table=alias))
    return (
        "按相同分区和顺序在明细层先计算上一笔本金，再在外层比较，避免在 WHERE 中直接调用窗口函数。"
    )


def _reverse(q, aliases, fields):
    """未匹配的支出：右侧收款限定须在 ON，右侧非空唯一键的 IS NULL 留在 WHERE。"""
    if (
        len(aliases) != 2
        or len(set(aliases.values())) != 1
        or not _plain(q, {"joins", "where"})
        or len(q.args.get("joins") or ()) != 1
    ):
        return None
    join = q.args["joins"][0]
    if (
        join.side != "LEFT"
        or join.method
        or join.kind not in ("", "OUTER")
        or not join.args.get("on")
    ):
        return None
    outer, inner = aliases
    cols = fields[aliases[outer]]
    own = _account_key(cols)
    peer = _field(cols, r"对方账号")
    unit = _unit(cols)
    amount = _field(cols, r"(?:交易)?本金(?:金额)?")
    event = _field(cols, r"(?:平台)?交易单号")
    flag = _deleted(cols)
    success, outgoing, incoming = (_code(cols, label) for label in ("成功", "转账支出", "转账收入"))
    if (
        not all((own, peer, unit, amount, event, flag, success, outgoing, incoming))
        or outgoing[0] != incoming[0]
        or not _unique_key(cols, event)
        or cols[event].get("is_nullable") is not False
        or [p.unalias() for p in q.selects]
        != [exp.column(k, table=outer) for k in (event, own, peer, amount)]
    ):
        return None

    def predicates(alias, direction):
        return {
            exp.column(flag, table=alias).eq(0),
            exp.column(success[0], table=alias).eq(success[1]),
            exp.column(direction[0], table=alias).eq(direction[1]),
        }

    left, right = predicates(outer, outgoing), predicates(inner, incoming)
    absent = exp.column(event, table=inner).is_(exp.Null())
    links = {(own, peer), (peer, own), (unit, unit), (amount, amount)}
    tests = list(_conjuncts(q.args["where"].this))
    on = list(_conjuncts(join.args["on"]))
    if tests.count(absent) != 1 or not left <= set(tests) or not right & set(tests):
        return None
    matches = set()
    for test in [*on, *tests]:
        if test in left or test == absent:
            if test in on:
                return None
            continue
        if test in right:
            continue
        if not isinstance(test, exp.EQ) or not all(
            isinstance(c, exp.Column) for c in (test.this, test.expression)
        ):
            return None
        a, b = test.this, test.expression
        if a.table == inner:
            a, b = b, a
        if a.table != outer or b.table != inner:
            return None
        matches.add((a.name, b.name))
    if matches != links or not right <= set(on + tests):
        return None

    # 原有两侧限制一项也不能少。仅去掉意义相同的重复谓词。
    def combine(items):
        return exp.and_(*dict.fromkeys(items))

    join.set("on", combine(on + [t for t in tests if t not in left and t != absent]))
    q.args["where"].set("this", combine([t for t in tests if t in left or t == absent]))
    return "将收入流水的条件和双方互换账号、同本金同币种的匹配放到 ON，保留收款端未匹配判断。"


def repair_flow(
    sql: str, dialect: str, schema: dict, question: str
) -> tuple[str, list[str]] | None:
    plan = flow_plan(question)
    if not (plan.listed_holder or plan.no_incoming or plan.preceding or plan.missing_reverse):
        return None
    if dialect not in {"mysql", "sqlite"} or not sql or not schema:
        return None
    text = semantic_text(question)
    if re.search(r"租户|跨库|不按|不要|无须|而非|仅限|不取|只排除|相反|不含匹配", text):
        return None
    if plan.listed_holder and (
        not re.search(r"未删(?:除)?(?:的)?用户类?黑名单|(?:黑)?名单.{0,4}未删", text)
        or "账户币种" in text
    ):
        return None
    if plan.no_incoming and (
        not re.search(r"账户.{0,9}(?:流水|交易).{0,8}未删|未删(?:除)?(?:的)?资金账户", text)
        or re.search(r"不关联|无需匹配|无账户|含已删|不管账户", text)
    ):
        return None
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            return None
        q = statements[0]
        if (
            not q.args.get("from_")
            or not q.args.get("where")
            or q.find(exp.Exists, exp.Hint)
            or (q.find(exp.Subquery) and not plan.no_incoming)
            or any(
                n.comments
                or isinstance(n, exp.Identifier)
                and (n.quoted or not _NAME.fullmatch(n.name))
                or isinstance(n, exp.Column)
                and (n.db or n.catalog)
                for n in q.walk()
            )
        ):
            return None
        tables, fields = _catalog(schema)
        sources = list(q.find_all(exp.Table))
        if not sources or not all(_table(t) for t in sources):
            return None
        if plan.preceding and q.ctes and len(sources) == 2:
            sources = [sources[-1]]
        aliases = {t.alias_or_name: t.name.lower() for t in sources}
        names = set(aliases.values())
        if (
            len({k.lower() for k in aliases}) != len(sources)
            or names & internal_tables(dialect)
            or not all(fields.get(t) for t in names)
            or not _same_namespace(
                [schema, *(r for n in names for r in (tables[n], *fields[n].values()))]
            )
            or any(
                _SCOPE.search(k) or c.get("type_discriminator")
                for n in names
                for k, c in fields[n].items()
            )
        ):
            return None
        if q.args.get("group") and any(
            v for k, v in q.args["group"].args.items() if k != "expressions"
        ):
            return None
        if plan.listed_holder:
            note = _holder(q, aliases, fields, tables, schema)
        elif plan.no_incoming:
            note = _no_incoming(q, aliases, fields, tables, schema, dialect)
        elif plan.preceding and q.ctes and len(aliases) == 1:
            note = _lag(q, fields[sources[0].name.lower()])
        elif plan.missing_reverse:
            note = _reverse(q, aliases, fields)
        else:
            return None
        if not note:
            return None
        rendered = q.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse(rendered, read=dialect) == [q] and not validate_column_bindings(
            rendered, schema, dialect
        ):
            return rendered, [note]
    except (SqlglotError, AttributeError, KeyError, ValueError, TypeError, RecursionError):
        pass
    return None
