"""以主体、组资格、比较对象和列粒度核对账户类查询。只调整证据完整的 AST。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from ..chain.account_intent import AccountIntent, account_intent
from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .column_binding import validate_column_bindings
from .filter_repair import _enum
from .group_scope_repair import _active_filter, _condition, _total
from .join_repair import _NAME, _SCOPE, _catalog, _same_namespace
from .metric_repair import _distinct_arg
from .role_scope_repair import _deleted, _kind, _meta
from .series_repair import _label, _plain
from .validator import internal_tables


def _field(fields, label):
    """字段须由库中唯一的业务标签确定，不从全局目录猜测同名列。"""
    patterns = {
        "风险等级": r"风[险控]等级",
        "持有人": r"(?:平台)?用户(?:唯一)?(?:ID|编号)",
        "账户": r"(?:资金)?账号",
        "对象": r"(?:拉黑|名单)对象(?:ID|编号)?",
    }
    keys = [
        k
        for k, col in fields.items()
        if re.fullmatch(patterns.get(label, label), _label(col), re.I)
    ]
    if len(keys) == 1 and _NAME.fullmatch(keys[0]):
        return keys[0]


def _values(field):
    labels = re.findall(r"\d+\s*[-=:：]\s*([一-鿿A-Za-z]+)", field.get("column_comment") or "")
    return {v for name in labels if (v := _enum(field, name)) is not None}


def _scalar_metrics(q, catalog):
    """聚合对比不应按聚合输出的序号再分组。只在单一已知来源恢复错误限定符。"""
    if not (
        isinstance(q, exp.Select)
        and len(q.selects) == 3
        and _plain(q, {"where", "group"})
        and q.args.get("from_")
        and isinstance(q.args["from_"].this, exp.Table)
    ):
        return
    if q.find(exp.Window, exp.Subquery, exp.Exists, exp.CTE, exp.Star):
        return
    first, second, gap = [p.unalias() for p in q.selects]
    if (
        not isinstance(first, (exp.Avg, exp.Sum, exp.Count))
        or type(second) is not type(first)
        or first == second
        or not isinstance(gap, exp.Sub)
        or gap.this != first
        or gap.expression != second
    ):
        return
    group = q.args.get("group")
    if group and any(not k.is_int or k.this not in {"1", "2", "3"} for k in group.expressions):
        return
    source = q.args["from_"].this
    columns = list(q.find_all(exp.Column))
    fields = catalog[source.name.lower()]
    if not columns or any(col.name.lower() not in fields for col in columns):
        return
    qualifiers = {c.table.lower() for c in columns if c.table}
    if len(qualifiers) > 1:
        return
    fixed = False
    if qualifiers and source.alias_or_name.lower() not in qualifiers:
        if source.alias:
            return
        for c in columns:
            if c.table:
                c.set("table", None)
        fixed = True
    if group:
        q.set("group", None)
        fixed = True
    if fixed:
        return q, "按唯一输入表核对三个聚合表达式，整组只返回一行，取消对聚合输出序号的分组。"


def _single_row(q):
    """要求同时返回两个值和差时，只重用已经存在的两个单值表达式。"""
    if isinstance(q, exp.Select):
        if not _plain(q, {"where"}) or q.find(exp.Subquery, exp.Window) or len(q.selects) != 1:
            return
        d = q.selects[0].unalias()
        if (
            not isinstance(d, exp.Sub)
            or not isinstance(d.this, (exp.Avg, exp.Sum, exp.Count))
            or type(d.this) is not type(d.expression)
            or d.this == d.expression
            or q.selects[0].alias.lower() in {"left_metric", "right_metric"}
        ):
            return
        q.set(
            "expressions",
            [
                d.this.copy().as_("left_metric"),
                d.expression.copy().as_("right_metric"),
                q.selects[0],
            ],
        )
        return q, "按要求在差值前补回参与相减的两项统计，沿用原条件和聚合。"
    if not isinstance(q, exp.Union) or any(
        v and k not in ("this", "expression", "distinct")
        for union in q.find_all(exp.Union)
        for k, v in union.args.items()
    ):
        return
    parts = list(q.flatten())
    if len(parts) != 3 or any(not isinstance(x, exp.Select) or len(x.selects) != 1 for x in parts):
        return
    a, b, delta = parts
    if not _plain(delta, set()) or delta.args.get("from_") or a == b:
        return
    for src in (a, b):
        if (
            not _plain(src, {"where"})
            or not src.args.get("from_")
            or not isinstance(src.args["from_"].this, exp.Table)
            or not isinstance(src.selects[0].unalias(), (exp.Avg, exp.Sum, exp.Count))
            or src.find(exp.Subquery, exp.Window)
        ):
            return
    difference = delta.selects[0].unalias()
    if not isinstance(difference, exp.Sub) or not all(
        isinstance(x, exp.Subquery) and x.this == src
        for x, src in [(difference.this, a), (difference.expression, b)]
    ):
        return
    # 保留各分支的所有过滤条件和空集语义，两个标量不依赖额外连接。
    out = exp.select(
        exp.Alias(this=difference.this.copy(), alias=exp.to_identifier("left_metric")),
        exp.Alias(this=difference.expression.copy(), alias=exp.to_identifier("right_metric")),
        difference.copy().as_("value_difference"),
    )
    return out, "两个单值统计与差值按要求并排输出，保留各自的筛选。"


def _one_to_one(join, table, fields):
    """仅允许对同一张表按非空唯一键做等值回连，不能放大统计的明细行。"""
    right = join.this
    if isinstance(right, exp.Subquery):
        inner = right.this
        if (
            not right.alias
            or right.alias_column_names
            or not isinstance(inner, exp.Select)
            or not _plain(inner, set())
            or not inner.args.get("from_")
            or not all(isinstance(c, exp.Column) for c in inner.selects)
            or len({c.name for c in inner.selects}) != len(inner.selects)
        ):
            return False
        right = inner.args["from_"].this
    on = join.args.get("on")
    return (
        isinstance(right, exp.Table)
        and right.name == table.name
        and isinstance(on, exp.EQ)
        and join.side in ("", "LEFT")
        and all(isinstance(c, exp.Column) for c in (on.this, on.expression))
        and on.this.name == on.expression.name
        and {on.this.table, on.expression.table} == {table.alias_or_name, join.this.alias_or_name}
        and table.alias_or_name.lower() != join.this.alias_or_name.lower()
        and _unique_key(fields, on.this.name)
        and fields[on.this.name].get("is_nullable") is False
    )


def _running(q, table, fields):
    group = q.args.get("group")
    joins = q.args.get("joins") or []
    if (
        not group
        or len(group.expressions) != 1
        or len(joins) > 1
        or not _plain(q, {"joins", "where", "group", "order"})
        or q.find(exp.Window, exp.Exists)
        or joins
        and not _one_to_one(joins[0], table, fields)
    ):
        return
    day = group.expressions[0]
    items = [s.unalias() for s in q.selects]
    if (
        not isinstance(day, exp.Column)
        or day not in items
        or day.table not in (table.alias_or_name, "")
        or _kind(fields, day.name) != "DATE"
        or fields[day.name].get("is_nullable") is not False
    ):
        return
    metrics = [m for m in items if m != day]
    if not metrics:
        return
    for metric in metrics:
        if not isinstance(metric, (exp.Count, exp.Sum)) or metric.expressions:
            return
        if isinstance(metric.this, exp.Distinct):
            key = _distinct_arg(metric)
            if not isinstance(key, exp.Column) or not _unique_key(fields, key.name):
                return
        elif not isinstance(metric.this, (exp.Column, exp.Star)):
            return
    for metric in metrics:
        metric.replace(
            exp.Window(
                this=exp.Sum(this=metric.copy()),
                over="OVER",
                order=exp.Order(expressions=[exp.Ordered(this=day.copy(), nulls_first=True)]),
            )
        )
    return q, "按已有日期汇总后逐日累加，只有唯一键回连时才沿用同表明细。"


def _atoms(expr):
    """只在随后能核对整棵布尔树时使用，不能保留 OR 的部分分支。"""
    expr = expr.unnest()
    if isinstance(expr, (exp.Or, exp.And)):
        yield from _atoms(expr.this)
        yield from _atoms(expr.expression)
    else:
        yield expr


def _group(q, fields, plan):
    where, group = q.args.get("where"), q.args.get("group")
    having = q.args.get("having")
    if (
        not group
        or not (where or having)
        or not _plain(q, {"where", "group", "having", "order"})
        or q.find(exp.Subquery, exp.Window)
        or not any(_total(x.unalias(), fields) for x in q.selects)
    ):
        return
    field = _field(fields, plan.qualifications[0].field)
    if not field or any(c.name == field for c in group.find_all(exp.Column)):
        return
    codes = _values(fields[field])
    expected = [(r.present, r.code or _enum(fields[field], r.label)) for r in plan.qualifications]
    if any(code not in codes for _, code in expected):
        return
    refs = {
        x
        for clause in (where, having)
        if clause
        for x in clause.find_all(exp.Column)
        if x.name == field
    }
    if len(refs) != 1:
        return
    col = next(iter(refs))
    active = exp.column(_deleted(fields), table=col.table or None).eq(0)
    tested = set()
    for atom in _atoms(where.this) if where else ():
        if atom == active:
            continue
        if (
            not isinstance(atom, (exp.In, exp.EQ, exp.NEQ))
            or atom.this != col
            or atom.find(exp.Subquery)
        ):
            return
        values = atom.expressions if isinstance(atom, exp.In) else [atom.expression]
        if not values or any(
            not isinstance(x, exp.Literal) or not x.is_int or x.this not in codes for x in values
        ):
            return
        if isinstance(atom, exp.NEQ) and (False, atom.expression.this) not in expected:
            return
        tested.update(v.this for v in values)
    if tested and not any(code in tested for _, code in expected):
        return
    conditions = [(yes, col.eq(exp.Literal.number(code))) for yes, code in expected]
    if having:
        observed = set()
        reversed_indicator = False
        for part in _conjuncts(having.this):
            if not isinstance(part, (exp.GT, exp.EQ)) or part.expression != exp.Literal.number(0):
                return
            if isinstance(part, exp.GT) and _total(part.this, fields):
                # GROUP BY 已保证每组至少有一条记录。
                continue
            cond = _condition(part.this)
            if cond is None and isinstance(part.this, exp.Sum):
                # SUM(命中=0, 其他=1)=0 表示全组命中，和整组没有命中的要求相反。
                inverted = [
                    test
                    for yes, test in conditions
                    if not yes
                    and isinstance(part, exp.EQ)
                    and part.this.this == exp.case().when(test, 0).else_(1)
                ]
                if len(inverted) == 1:
                    cond = inverted[0]
                    reversed_indicator = True
            rule = (isinstance(part, exp.GT), cond)
            if rule not in conditions:
                return
            observed.add(rule)
        if not tested and observed != set(conditions):
            return
        if not tested and not reversed_indicator and where:
            # 已在有效范围验证了全部资格，不因条件计数写法不同而改写。
            return
    terms = []
    for yes, test in conditions:
        count = exp.Sum(this=exp.case().when(test, 1).else_(0))
        terms.append(count > 0 if yes else count.eq(0))
    q.set("where", exp.Where(this=active))
    q.set("having", exp.Having(this=exp.and_(*terms)))
    return q, "按未删除记录计算整组指标，在 HAVING 中逐项检查资格，避免先过滤掉用于排除整组的记录。"


def _peers(q, table, fields, plan):
    group, where = q.args.get("group"), q.args.get("where")
    if (
        not group
        or not where
        or not _plain(q, {"where", "group", "order"})
        or q.find(exp.Subquery, exp.Window)
    ):
        return
    dims = [_field(fields, d) for d in plan.shared_dimensions]
    kind, key, flag = _field(fields, "账户类型"), _field(fields, "账户"), _deleted(fields)
    if (
        not all([key, kind, flag, *dims])
        or not _unique_key(fields, key)
        or fields[key].get("is_nullable") is not False
    ):
        return
    code = _enum(fields[kind], plan.peer_type)
    if not code:
        return
    a, b = table.alias_or_name, "matched_peer"
    if a.lower() == b or not all(isinstance(c, exp.Column) for c in group.expressions):
        return
    if set(group.expressions) != {exp.column(k, table=a) for k in (key, *dims)}:
        return
    kind_col = exp.column(kind, table=a)
    if set(_conjuncts(where.this)) != {kind_col.neq(int(code)), exp.column(flag, table=a).eq(0)}:
        return
    metrics = [item.unalias() for item in q.selects if item.unalias() not in group.expressions]
    if len(metrics) != 1 or _condition(metrics[0]) != kind_col.eq(int(code)):
        return
    # 类型相互排斥，当前行上的条件计数恒为零。由另一侧贡献匹配数。
    on = [exp.column(d, table=a).eq(exp.column(d, table=b)) for d in dims]
    on.extend((exp.column(kind, table=b).eq(int(code)), exp.column(flag, table=b).eq(0)))
    q.join(exp.alias_(table, b, table=True), on=exp.and_(*on), join_type="LEFT", copy=False)
    metrics[0].replace(exp.Count(this=exp.column(key, table=b), big_int=True))
    return q, "对照对象和清单主体类型相斥，按共同维度左连对照对象，未匹配时计零。"


def _role_matches(ban, alias, predicates, path, plan):
    kinds = [k for k in ban if _enum(ban[k], "用户")]
    if len(kinds) != 1:
        return False
    kind = kinds[0]
    matches = [
        x for x in predicates if isinstance(x, exp.EQ) and x.this == exp.column(kind, table=alias)
    ]
    if len(matches) != 1 or not isinstance(matches[0].expression, exp.Literal):
        return False
    code = matches[0].expression.this
    if path == "account" and plan.second_role_code and code != plan.second_role_code:
        return False
    return code in _values(ban[kind]) and (code == _enum(ban[kind], "用户")) == (path == "owner")


def _either_exists(q, catalog, plan):
    """对互为备选的名单命中路径，账户有效性要覆盖整个 OR。"""
    where = q.args.get("where")
    if (
        not where
        or not _plain(q, {"where", "distinct", "order"})
        or not isinstance(where.this, exp.Or)
    ):
        return
    table = q.args["from_"].this
    cols = catalog[table.name.lower()]
    outer = table.alias_or_name
    keys = {_field(cols, "账户"): "account", _field(cols, "持有人"): "owner"}
    if None in keys or len(keys) != 2:
        return
    branches = [list(_conjuncts(node)) for node in (where.this.this, where.this.expression)]
    active = exp.column(_deleted(cols), table=outer).eq(0)
    if sorted(map(len, branches)) != [1, 2] or sum(row.count(active) for row in branches) != 1:
        return
    options = [node for branch in branches for node in branch if node != active]
    matched = set()
    for option in options:
        if not isinstance(option, exp.Exists) or not isinstance(option.this, exp.Select):
            return
        inner = option.this
        if (
            not _plain(inner, {"where"})
            or not inner.args.get("where")
            or not inner.args.get("from_")
        ):
            return
        source = inner.args["from_"].this
        right = source.alias_or_name
        fields = catalog[source.name.lower()]
        obj = _field(fields, "对象")
        predicates = set(_conjuncts(inner.args["where"].this))
        if (
            not obj
            or right.lower() == outer.lower()
            or exp.column(_deleted(fields), table=right).eq(0) not in predicates
        ):
            return
        used = []
        for key in keys:
            left_col, target = exp.column(key, table=outer), exp.column(obj, table=right)
            if left_col.eq(target) in predicates or target.eq(left_col) in predicates:
                used.append(key)
        if len(used) != 1 or not _role_matches(fields, right, predicates, keys[used[0]], plan):
            return
        matched.add(used[0])
    if matched == set(keys):
        q.set("where", exp.Where(this=exp.and_(active, exp.or_(*options))))
        return q, "账户未删除条件约束整个命中集合，避免 OR 仅在一条路径上过滤已删账户。"


def _both_roles(q, catalog, plan):
    """两个命中分支允许采用不同关联键，输出持有人始终来自账户。"""
    if isinstance(q, exp.Select):
        return _either_exists(q, catalog, plan)
    if (
        not isinstance(q, exp.Union)
        or not isinstance(q.this, exp.Select)
        or not isinstance(q.expression, exp.Select)
        or q.find(exp.Subquery)
        or any(v and k not in ("this", "expression", "distinct") for k, v in q.args.items())
    ):
        return
    paths = set()
    owner_slot = None
    owner_named = False
    changed = not q.args.get("distinct")
    for branch in (q.this, q.expression):
        joins = branch.args.get("joins") or ()
        if (
            len(joins) != 1
            or not _plain(branch, {"where", "joins", "distinct"})
            or not branch.args.get("where")
        ):
            return
        left, right = branch.args["from_"].this, joins[0].this
        cols, ban = catalog[left.name.lower()], catalog[right.name.lower()]
        a, b = left.alias_or_name, right.alias_or_name
        account, owner = _field(cols, "账户"), _field(cols, "持有人")
        obj = _field(ban, "对象")
        if (
            not all([account, owner, obj])
            or not _unique_key(cols, account)
            or joins[0].side
            or a.lower() == b.lower()
            or owner in ban
        ):
            return
        on = joins[0].args["on"]
        if not isinstance(on, exp.EQ) or not isinstance(on.this, exp.Column):
            return
        link = on.expression
        if (
            isinstance(link, exp.Cast)
            and link.to.is_type(exp.DataType.Type.VARCHAR)
            and not link.to.expressions
        ):
            if not _kind(ban, obj).startswith(("VARCHAR", "CHAR")) or _kind(ban, obj) != _kind(
                cols, on.this.name
            ):
                return
            # 无长度转换仅用于字符键，避免原方言不接受 CAST AS VARCHAR。
            link.replace(link.this.copy())
            link = on.expression
            changed = True
        if (
            link != exp.column(obj, table=b)
            or on.this.table != a
            or on.this.name not in (account, owner)
        ):
            return
        if not _kind(cols, on.this.name).startswith(("VARCHAR", "CHAR")):
            return
        path = "owner" if on.this.name == owner else "account"
        paths.add(path)
        predicates = set(_conjuncts(branch.args["where"].this))
        if not _role_matches(ban, b, predicates, path, plan):
            return
        active = {
            exp.column(_deleted(col), table=alias).eq(0) for alias, col in [(a, cols), (b, ban)]
        }
        if not active.issubset(predicates):
            return
        slots = []
        fields = []
        for index, sel in enumerate(branch.selects):
            item = sel.unalias()
            if isinstance(item, exp.Null) or (
                isinstance(item, exp.Column) and item.name == owner and item.table in (a, b)
            ):
                slots.append(index)
                if isinstance(item, exp.Column):
                    owner_named = True
                if item != exp.column(owner, table=a):
                    item.replace(exp.column(owner, table=a))
                    changed = True
                fields.append(owner)
            elif isinstance(item, exp.Column) and item.table == a and item.name in cols:
                fields.append(item.name)
            else:
                return
        if (
            len(slots) != 1
            or account not in fields
            or owner_slot
            and owner_slot != (left.name, right.name, fields)
        ):
            return
        owner_slot = (left.name, right.name, fields)
    if len(paths) == 2 and owner_named and changed:
        q.set("distinct", True)
        return q, "名单命中路径不同，持有人均取自账户表。按相同投影去重合并两条路径。"


def _exclude(q, table, catalog, plan):
    joins = q.args.get("joins") or []
    if (
        len(joins) != 1
        or joins[0].side != "LEFT"
        or not isinstance(joins[0].this, exp.Table)
        or not q.args.get("where")
        or not _plain(q, {"where", "joins", "group", "having", "order"})
        or q.find(exp.Window, exp.Subquery, exp.Exists)
    ):
        return
    join = joins[0]
    ban, cols = catalog[table.name.lower()], catalog[join.this.name.lower()]
    a, b = table.alias_or_name, join.this.alias_or_name
    obj, owner = _field(ban, "对象"), _field(cols, "持有人")
    currency, amount = _field(cols, "币种"), _field(cols, "可用余额")
    kinds = [k for k in ban if _enum(ban[k], "用户")]
    if not all([obj, owner, currency, amount]) or len(kinds) != 1 or a.lower() == b.lower():
        return
    if _kind(cols, owner) != _kind(ban, obj) or not _kind(cols, amount).startswith(
        ("DECIMAL", "NUMERIC", "INT")
    ):
        return
    units = [
        (code, label)
        for code, label in re.findall(r"([A-Z]{3})\s*([一-鿿]+)", _meta(cols, currency))
        if plan.currency in (code.lower(), label)
    ]
    if len(units) != 1:
        return
    projected = [item.unalias() for item in q.selects]
    if exp.column(obj, table=a) not in projected or any(
        not isinstance(c, exp.Column) or c.table != a or c.name not in ban for c in projected
    ):
        return
    group = q.args.get("group")
    if (
        group
        and set(group.expressions) != set(projected)
        or q.args.get("order")
        and any(c not in projected for c in q.args["order"].find_all(exp.Column))
    ):
        return
    link = exp.column(obj, table=a).eq(exp.column(owner, table=b))
    role = exp.column(kinds[0], table=a).eq(exp.Literal.number(_enum(ban[kinds[0]], "用户")))
    listed = exp.column(_deleted(ban), table=a).eq(0)
    active = exp.column(_deleted(cols), table=b).eq(0)
    unit = exp.column(currency, table=b).eq(exp.Literal.string(units[0][0]))
    balance = exp.column(amount, table=b) > exp.Literal.number(plan.minimum_exclusive)
    missing = exp.column(owner, table=b).is_(exp.Null())
    edges = set(_conjuncts(join.args["on"]))
    tests = set(_atoms(q.args["where"].this))
    allowed = {
        link,
        role,
        listed,
        active,
        unit,
        balance,
        missing,
    }
    if link not in edges or not (edges | tests).issubset(allowed):
        return
    if not {role, listed, balance, missing}.issubset(edges | tests):
        return
    # 原始 HAVING 中唯一允许的额外条件是“不存在相符账户”的条件计数。
    if having := q.args.get("having"):
        for term in _conjuncts(having.this):
            if term in {listed, role}:
                continue
            if not isinstance(term, exp.EQ) or term.expression != exp.Literal.number(0):
                return
            test = _condition(term.this)
            if test is None or set(_conjuncts(test)) not in (
                {balance},
                {exp.not_(missing), balance},
            ):
                return
    # 保留名单行的重复次数，未命中的用户不应被右表条件排除。
    join.set("on", exp.and_(link, active, unit, balance))
    q.set("where", exp.Where(this=exp.and_(listed, role, missing)))
    q.set("group", None)
    q.set("having", None)
    return q, "按持有人排除存在匹配账户的名单行，在关联时限定余额、币种和有效性，保留未开户者。"


def _apply(q, plan, dialect, schema):
    if (
        not isinstance(q, (exp.Select, exp.Union))
        or q.find(exp.CTE, exp.Hint, exp.Into, exp.Limit, exp.Offset, exp.Lateral, exp.Lock)
        or any(
            n.comments
            or isinstance(n, exp.Identifier)
            and (n.quoted or not _NAME.fullmatch(n.name))
            for n in q.walk()
        )
        or any(c.db or c.catalog for c in q.find_all(exp.Column))
    ):
        return
    tables, catalog = _catalog(schema)
    refs = list(q.find_all(exp.Table))
    names = {t.name.lower() for t in refs}
    if (
        not names
        or names & internal_tables(dialect)
        or any(
            not isinstance(t.this, exp.Identifier)
            or not catalog.get(t.name.lower())
            or t.alias_column_names
            or any(v and k not in ("this", "alias") for k, v in t.args.items())
            for t in refs
        )
        or any(
            _SCOPE.search(k) or col.get("type_discriminator")
            for n in names
            for k, col in catalog[n].items()
        )
        or not _same_namespace(
            [schema, *(row for n in names for row in (tables[n], *catalog[n].values()))]
        )
        or any(
            not j.args.get("on")
            or j.kind not in ("", "INNER", "OUTER")
            or any(v and k not in ("this", "on", "side", "kind") for k, v in j.args.items())
            for j in q.find_all(exp.Join)
        )
        or any(v and k != "expressions" for g in q.find_all(exp.Group) for k, v in g.args.items())
    ):
        return
    if plan.require_active and not all(
        _deleted(catalog[n]) == "is_deleted" and _active_filter(schema, tables, catalog, n)
        for n in names
    ):
        return
    if plan.single_row_difference:
        return _scalar_metrics(q, catalog) or _single_row(q)
    if plan.match_either_role:
        return _both_roles(q, catalog, plan)
    if (
        not isinstance(q, exp.Select)
        or not q.args.get("from_")
        or not isinstance(q.args["from_"].this, exp.Table)
    ):
        return
    table = q.args["from_"].this
    fields = catalog[table.name.lower()]
    if plan.cumulative_day:
        return _running(q, table, fields)
    if plan.qualifications:
        return _group(q, fields, plan)
    if plan.peer_type and plan.preserve_missing:
        return _peers(q, table, fields, plan)
    if plan.exclude_owner and plan.preserve_missing:
        return _exclude(q, table, catalog, plan)


def repair_account(
    sql: str, question: str, dialect: str, schema_info: dict
) -> tuple[str, list[str]]:
    """没有明确的矛盾、目录不完整或候选字段无法绑定时，原样返回。"""
    if not sql or not schema_info or dialect not in {"mysql", "sqlite", "hive"}:
        return sql, []
    plan = account_intent(question)
    if plan == AccountIntent():
        return sql, []
    try:
        queries = parse(sql, read=dialect)
        if len(queries) != 1:
            return sql, []
        source = queries[0]
        result = _apply(source.copy(), plan, dialect, schema_info)
        if not result:
            return sql, []
        candidate, note = result
        if candidate == source:
            return sql, []
        fixed = candidate.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse(fixed, read=dialect) == [candidate] and not validate_column_bindings(
            fixed, schema_info, dialect
        ):
            return fixed, [note]
    except (ValueError, SqlglotError, RecursionError, TypeError, AttributeError, KeyError):
        pass
    return sql, []
