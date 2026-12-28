"""数仓候选修复：保留原聚合列、输出别名和限定范围，业务键与分组层次须能独立确认。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse, parse_one
from sqlglot.errors import SqlglotError

from ..chain.semantic_terms import semantic_text
from ..chain.relational_intent import relational_intent
from ..chain.warehouse_plan import WarehousePlan, warehouse_plan
from .business_conditions import _conjuncts
from .column_binding import validate_column_bindings
from .entity_repair import _both, _field, _refund
from .join_repair import _NAME, _SCOPE, _catalog, _same_namespace
from .metric_repair import _distinct_arg
from .path_repair import _base, _link, _owns, _table, _valid_path
from .role_scope_repair import _kind, _meta
from .series_repair import _plain
from .validator import internal_tables


def _group(q, columns):
    group = q.args.get("group")
    return (
        group
        and group.expressions == columns
        and not any(v for k, v in group.args.items() if k != "expressions")
    )


def _direct_table(node):
    return _table(node) and not any(v for k, v in node.args.items() if k not in {"this", "alias"})


def _ordered(q, columns):
    order = q.args.get("order")
    return not order or all(x.this in columns for x in order.expressions)


def _named(node, expression):
    return expression.as_(node.alias) if node.alias else expression


def _belongs(c, cols, label):
    return isinstance(c, exp.Column) and bool(re.fullmatch(label, _meta(cols, c.name), re.I))


_PERSON = r"(?:买家|会员|用户|客户)(?:ID|编号)"
_ITEM = r"(?:商品|产品|物品)(?:ID|编号)"
_ORDER = r"订单(?:ID|编号|号)"
_CATEGORY = r"(?:类目|品类|分类)(?:ID|编号|编码)"


def _cohort(q, cols, text):
    """按已存首日分组时，首日所在分区可不在当前快照内。"""
    if (
        not _plain(q, {"group", "order"})
        or len(q.selects) != 3
        or re.search(r"首日(?:当天|需有)|不含首日|按天去重|当天有订单", text)
    ):
        return None
    first, base, again = [s.unalias() for s in q.selects]
    if (
        not _belongs(first, cols, r"(?:首单|首次下单|首购)日期?")
        or not _group(q, [first])
        or not _ordered(q, [first])
    ):
        return None
    args = []
    for metric, cmp in ((base, exp.EQ), (again, exp.GT)):
        case = _distinct_arg(metric)
        if (
            not isinstance(case, exp.Case)
            or case.this
            or len(case.args["ifs"]) != 1
            or not isinstance(case.args.get("default"), (exp.Null, type(None)))
        ):
            return None
        branch = case.args["ifs"][0]
        person = branch.args["true"]
        if (
            not isinstance(branch.this, cmp)
            or branch.this.expression != first
            or not isinstance(branch.this.this, exp.Column)
            or not _belongs(person, cols, _PERSON)
        ):
            return None
        args.append((branch.this.this, person))
    day, person = args[0]
    if (
        args[0] != args[1]
        or day == first
        or not (_kind(cols, day.name) and _kind(cols, first.name))
        or not (
            day.name.lower() in {"dt", "ds"}
            and not _meta(cols, day.name)
            or re.fullmatch(r"统计日期|下单日(?:期)?|业务日期", _meta(cols, day.name))
        )
    ):
        return None
    base.this.set("expressions", [person.copy()])
    return q, "按已有首单日期归组，整组用户去重计人数，只有回购人数要求观察日期晚于首日。"


def _pairs(q, cols, plan):
    if (
        not _plain(q, {"joins", "group", "order"})
        or len(q.selects) != 3
        or len(q.args.get("joins") or ()) != 1
        or not plan.date_field
    ):
        return None
    source = q.args["from_"].this
    join = q.args["joins"][0]
    a, b = source.alias_or_name, join.this.alias_or_name
    one, two, count = [s.unalias() for s in q.selects]
    buyer = _distinct_arg(count)
    if (
        join.side
        or not _base(source.name.lower(), cols)
        or not _belongs(buyer, cols, _PERSON)
        or buyer.table not in {a, b}
        or not _field(cols, f"^{_ORDER}$")
        or _meta(cols, plan.date_field) not in ("", "下单日", "下单日期", "订单日期", "业务日期")
        or not join.args.get("on")
    ):
        return None
    parts = list(_conjuncts(join.args["on"]))
    lt = next((t for t in parts if isinstance(t, exp.LT)), None)
    if (
        not lt
        or len(parts) != 3
        or not _belongs(lt.this, cols, _ITEM)
        or lt != _both(a, b, lt.this.name, exp.LT)
        or _both(a, b, buyer.name) not in parts
        or _both(a, b, plan.date_field) not in parts
        or not re.match("STRING|CHAR|VARCHAR|TEXT", _kind(cols, lt.this.name))
    ):
        return None
    pair = [lt.this, lt.expression]
    if [one, two] != pair and not (
        isinstance(one, exp.Min)
        and isinstance(two, exp.Max)
        and one.this in pair
        and two.this in pair
    ):
        return None
    dates = [exp.column(plan.date_field, table=t) for t in (a, b)]
    group = q.args.get("group")
    aliases = [exp.column(c.alias) for c in q.selects[:2] if c.alias]
    if (
        len(aliases) != 2
        or aliases[0] == aliases[1]
        or any(c.name.lower() in cols for c in aliases)
    ):
        aliases = []
    if (
        not group
        or not _group(q, group.expressions)
        or not _ordered(q, [*pair, *dates, one, two, *aliases])
    ):
        return None
    dims = [c for c in group.expressions if c not in dates]
    if (
        not dims
        or dims not in (pair, [one, two], aliases)
        or (group.expressions == dims and [one, two] == pair)
    ):
        return None
    q.set(
        "expressions", [_named(s, c.copy()) for s, c in zip(q.selects[:2], pair)] + [q.selects[2]]
    )
    group.set("expressions", [c.copy() for c in pair])
    order = q.args.get("order")
    if order:
        preserved = []
        for sort in order.expressions:
            if sort.this not in dates:
                sort.set("this", pair[0 if sort.this in (one, pair[0], *aliases[:1]) else 1].copy())
                preserved.append(sort)
        if preserved:
            order.set("expressions", preserved)
        else:
            q.set("order", None)
    return q, "同日只用于判断是否搭配，按左右商品键分组，跨日重复搭配的买家只计一次。"


def _qualify(q, cols, plan):
    if (
        not _plain(q, {"group", "having", "order"})
        or len(q.selects) != 3
        or not q.args.get("having")
    ):
        return None
    dim, n, total = [s.unalias() for s in q.selects]
    who = _distinct_arg(n)
    threshold = q.args["having"].this
    if (
        not _belongs(dim, cols, _CATEGORY)
        or not _belongs(who, cols, _PERSON)
        or not isinstance(total, exp.Sum)
        or not _belongs(total.this, cols, r"净销售额(?:=.*)?")
        or not _group(q, [dim])
        or not _ordered(q, [dim])
        or not isinstance(threshold, exp.GTE)
        or threshold.this != n
        or threshold.expression != exp.Literal.number(plan.threshold)
    ):
        return None
    key = _field(cols, f"^{_ORDER}$")
    if not key or any(c.table != dim.table for c in (who, total.this)):
        return None
    # 交易明细按维度、主体共同判断资格；金额包含该主体的每一笔交易。
    subtotal = total.copy().as_(total.this.name)
    events = n.copy()
    events.this.set("expressions", [exp.column(key, table=who.table or None)])
    inner = exp.select(dim.copy(), who.copy(), subtotal).from_(q.args["from_"].this.copy())
    inner = inner.group_by(dim.copy(), who.copy()).having(
        exp.GTE(this=events, expression=threshold.expression.copy())
    )
    q.set("from_", exp.From(this=inner.subquery(dim.table or "qualified_rows")))
    q.set("having", None)
    return q, "先按类目和买家共同去重统计订单数，达标后再按类目统计人数和全部订单的净销售额。"


def _frequency(q, aliases, fields, dialect):
    if (
        len(aliases) != 4
        or len(set(aliases.values())) != 4
        or len(q.selects) != 4
        or not _plain(q, {"joins", "group", "having", "order"})
    ):
        return None
    gender, category, n, ratio = [s.unalias() for s in q.selects]
    buyer = _distinct_arg(n)
    if (
        not all(isinstance(c, exp.Column) and c.table in aliases for c in (gender, category, buyer))
        or gender.table != buyer.table
        or not _group(q, [gender, category])
        or not _ordered(q, [gender, category])
        or not isinstance(ratio, exp.Div)
        or not _belongs(gender, fields[aliases[gender.table]], "性别")
        or not _belongs(category, fields[aliases[category.table]], _CATEGORY)
        or not _belongs(buyer, fields[aliases[buyer.table]], _PERSON)
    ):
        return None
    numerator = ratio.this
    denom = ratio.expression
    if isinstance(denom, exp.Nullif) and denom.expression == exp.Literal.number(0):
        denom = denom.this
    if (
        denom != n
        or not isinstance(numerator, exp.Cast)
        or numerator.args["to"].this not in (exp.DataType.Type.DOUBLE, exp.DataType.Type.FLOAT)
        or not isinstance(numerator.this, exp.Sum)
        or not isinstance(numerator.this.this, exp.Column)
    ):
        return None
    amount = numerator.this.this
    refunds = amount.table
    if (
        refunds not in aliases
        or not _belongs(amount, fields[aliases[refunds]], "退款金额")
        or len({refunds, gender.table, category.table}) != 3
    ):
        return None
    fact = next(a for a in aliases if a not in (refunds, gender.table, category.table))
    seen = {q.args["from_"].this.alias_or_name}
    if refunds in seen:
        return None
    event = None
    for join in q.args["joins"]:
        new = join.this.alias_or_name
        other = join.args.get("on")
        if (
            not isinstance(other, exp.EQ)
            or not all(isinstance(c, exp.Column) for c in (other.this, other.expression))
            or other.this.name != other.expression.name
        ):
            return None
        a, b = other.this.table, other.expression.table
        if a == new:
            a, b = b, a
        if a not in seen or b != new or fact not in (a, b):
            return None
        peer = b if a == fact else a
        name = other.this.name.lower()
        if name != _link(aliases[a], aliases[b], fields):
            return None
        if peer == refunds:
            if (
                join.side != "LEFT"
                or new != refunds
                or not _belongs(other.this, fields[aliases[fact]], _ORDER)
            ):
                return None
            event = exp.column(name, table=refunds)
        elif (
            join.side
            or not _owns(aliases[peer], fields[aliases[peer]], name)
            or (peer == gender.table and name != buyer.name.lower())
            or (peer == category.table and not _belongs(other.this, fields[aliases[fact]], _ITEM))
        ):
            return None
        seen.add(new)
    if not event:
        return None
    having = q.args.get("having")
    if having and having.this != exp.GT(this=n.copy(), expression=exp.Literal.number(0)):
        return None
    numerator.set("this", exp.Count(this=event, big_int=True))
    if dialect == "sqlite":
        # SQLite 渲染浮点转换统一使用 REAL，转回语法树时对应 FLOAT。
        numerator.set("to", exp.DataType.build("REAL", dialect=dialect))
    return q, "按右侧已匹配的订单键逐笔计退款流水，不统计空的右侧行；分母仍包括未退款的买家。"


def _refund_day(cols, plan):
    day = plan.date_field
    return day and _kind(cols, day) and _meta(cols, day) in ("", "退款日期", "退款日", "业务日期")


def _last_day(q, cols, plan):
    """日期和金额在同一批流水上做两个独立聚合，外层才按日期分组。"""
    if (
        len(q.selects) != 3
        or not _plain(q, {"group", "order", "having"})
        or not _refund_day(cols, plan)
    ):
        return None
    last, n, total = [s.unalias() for s in q.selects]
    key = _distinct_arg(n)
    if (
        not _belongs(key, cols, _ORDER)
        or not isinstance(last, exp.Max)
        or not isinstance(last.this, exp.Column)
        or last.this.name.lower() != plan.date_field
        and not _belongs(last.this, cols, "退款时间|退款日期")
        or not isinstance(total, exp.Sum)
        or not _belongs(total.this, cols, "退款金额")
        or not (key.table == total.this.table == last.this.table)
        or not q.selects[0].alias
    ):
        return None
    alias = exp.column(q.selects[0].alias)
    if alias.name.lower() in cols or not _group(q, [alias]) or not _ordered(q, [alias]):
        return None
    having = q.args.get("having")
    if having:
        cond = having.this
        if (
            not isinstance(cond, exp.GT)
            or cond.expression != exp.Literal.number(0)
            or cond.this != n
            and (
                not q.selects[1].alias
                or q.selects[1].alias.lower() in cols
                or cond.this != exp.column(q.selects[1].alias)
            )
        ):
            return None
        cond.set("this", n.copy())
    last.set("this", exp.column(plan.date_field, table=key.table or None))
    inner = exp.select(key.copy(), q.selects[0].copy(), total.copy().as_(total.this.name))
    inner = inner.from_(q.args["from_"].this.copy()).group_by(key.copy())
    q.set("from_", exp.From(this=inner.subquery(key.table or "per_order")))
    q.selects[0].replace(alias.copy())
    return q, "先逐单汇总全部退款，并用指定日期字段取末次退款日，再按归属日汇总。"


def _previous(q, cols):
    """直接复用投影中的 LAG，外层仅比较两个已经命名的输出。"""
    if len(q.selects) != 4 or not _plain(q, {"where"}) or not q.args.get("where"):
        return None
    day, category, prev, current = [s.unalias() for s in q.selects]
    if (
        not _belongs(day, cols, "统计日期|排名日期")
        or not _belongs(category, cols, _CATEGORY)
        or not _belongs(current, cols, r".*(?:排名|名次)")
        or not isinstance(prev, exp.Window)
        or not isinstance(prev.this, exp.Lag)
        or prev.this.this != current
        or prev.this.args.get("default")
        or prev.this.args.get("offset") not in (None, exp.Literal.number(1))
        or prev.args.get("partition_by") != [category]
        or not prev.args.get("order")
        or prev.args.get("spec")
        or prev.args.get("alias")
    ):
        return None
    order = prev.args["order"].expressions
    names = [s.alias_or_name for s in q.selects]
    if (
        len(order) != 1
        or order[0].this != day
        or order[0].args.get("desc")
        or not all(names)
        or len(set(n.lower() for n in names)) != 4
        or q.args["where"].this != exp.LT(this=current.copy(), expression=prev.copy())
    ):
        return None
    q.set("where", None)
    output = [exp.column(name) for name in names]
    outer = exp.select(*output).from_(q.subquery("rank_history"))
    return outer.where(
        exp.LT(this=output[3].copy(), expression=output[2].copy())
    ), "在内层按类目和日期取上一次有记录的名次，外层仅保留本次名次更小的行。"


def _inline_projection(q, fields, plan):
    """只展开单表直接列投影，拒绝带条件、聚合、重名或嵌套的 CTE。"""
    block = q.args["with_"]
    if block.args.get("recursive") or len(block.expressions) != 1 or not q.args.get("from_"):
        return False
    cte = block.expressions[0]
    source = q.args["from_"].this
    inner = cte.this
    if (
        not _direct_table(source)
        or cte.alias_column_names
        or cte.alias.lower() in fields
        or source.name.lower() != cte.alias.lower()
        or not isinstance(inner, exp.Select)
        or not _plain(inner, set())
        or not inner.args.get("from_")
        or not q.selects
    ):
        return False
    base = inner.args["from_"].this
    day = q.selects[0].unalias()
    if (
        not _direct_table(base)
        or not isinstance(day, exp.Column)
        or day.table != source.alias_or_name
        or not _refund_day(fields.get(base.name.lower(), {}), plan)
    ):
        return False
    cols = fields[base.name.lower()]
    mapping = {}
    for sel in inner.selects:
        col = sel.unalias()
        if (
            not isinstance(col, exp.Column)
            or col.table not in ("", base.alias_or_name)
            or col.name.lower() not in cols
            or sel.alias_or_name.lower() in mapping
        ):
            return False
        mapping[sel.alias_or_name.lower()] = col
    original = mapping.get(day.name.lower())
    if (
        not original
        or original.name.lower() != plan.date_field
        and not _belongs(original, cols, "退款时间|退款日期")
    ):
        return False
    mapping[day.name.lower()] = exp.column(plan.date_field)
    day_alias = day.name if not q.selects[0].alias and day.name.lower() != plan.date_field else None
    q.set("with_", None)
    source.set("this", base.this.copy())
    if not source.alias:
        source.set("alias", exp.TableAlias(this=exp.to_identifier(cte.alias)))
    for ref in q.find_all(exp.Column):
        if ref.table == source.alias_or_name:
            mapped = mapping.get(ref.name.lower())
            if not mapped:
                return False
            ref.set("this", mapped.this.copy())
    if day_alias:
        day.replace(day.copy().as_(day_alias))
    return True


def _region(q, aliases, tables, fields, schema, dialect, text):
    if (
        len(aliases) != 3
        or len(q.selects) != 4
        or not _plain(q, {"joins", "where", "group", "order"})
        or not _group(q, [s.unalias() for s in q.selects[:2]])
    ):
        return None
    _, order, location = aliases
    where = q.args.get("where")
    region = q.selects[1].unalias()
    if where:
        if where.this != exp.Not(this=exp.Is(this=region.copy(), expression=exp.Null())):
            return None
        q.set("where", None)
    # 左右键语义分别为买家和城市的错误直连。仅在原城市实体确属此键时复用路径证明。
    for cond in _conjuncts(q.args["joins"][1].args["on"]):
        if not isinstance(cond, exp.EQ) or not all(
            isinstance(c, exp.Column) for c in (cond.this, cond.expression)
        ):
            return None
        left, right = cond.this, cond.expression
        if left.name != right.name:
            loc = aliases[location]
            if (
                left.table != order
                or right.table != location
                or not _belongs(left, fields[aliases[order]], _PERSON)
                or not _belongs(right, fields[loc], "城市编码|城市代码")
                or not re.fullmatch(r"[a-z]+(?:_[a-z]+)*_(?:code|id|key)", right.name)
                or not _owns(loc, fields[loc], right.name)
            ):
                return None
            right.set("this", left.this.copy())
    note = _refund(q, aliases, tables, fields, schema, dialect, text)
    if not note:
        return None
    if where:
        # 省份是买家注册城市的属性，缺少这个维度不代表没有退款。
        # 仅在确认是模型附加的单一非空检查、且需求没有限定省份时保留 NULL 分组。
        scoped = re.search(
            r"(?:仅|只)(?:看|含|要|保留|统计|取).{0,6}(?:已知|有效|有省|可识别|有编码|存在编码)"
            r"|(?<!不)(?<!不要)(?<!无需)(?<!不能)(?:过滤|排除|忽略|去掉|剔除|不含|不计).{0,10}(?:空|缺失|未知|null|无省)"
            r"|省(?:份)?(?:编码|代码)?(?:必须|要求|需|要|均)?(?:非空|不为空|不能为空|不能为null|不为null|有值|必须有|不可为空|必填|已知|有效|存在)",
            text,
            re.I,
        )
        if scoped:
            q.set("where", where)
        else:
            note += "省份作为分组键，问句未限定非空，保留缺失省份的退款。"
    return q, note


def _repair(q, plan, schema, dialect, text):
    tables, fields = _catalog(schema)
    if any(
        n.comments
        or isinstance(n, exp.Identifier)
        and (n.quoted or not _NAME.fullmatch(n.name))
        or isinstance(n, exp.Column)
        and (n.db or n.catalog)
        for n in q.walk()
    ):
        return None
    if (
        q.args.get("with_")
        and plan.event_scope == "refund_date"
        and not _inline_projection(q, fields, plan)
    ):
        return None
    physical = list(q.find_all(exp.Table))
    if not physical or not all(_direct_table(t) for t in physical):
        return None
    names = {t.name.lower() for t in physical}
    if (
        names & internal_tables(dialect)
        or not all(fields.get(name) for name in names)
        or any(
            _SCOPE.search(k) or col.get("type_discriminator")
            for name in names
            for k, col in fields[name].items()
        )
        or not _same_namespace(
            [schema, *(row for n in names for row in (tables[n], *fields[n].values()))]
        )
    ):
        return None
    if (
        q.find(exp.CTE, exp.Subquery, exp.Hint, exp.SetOperation)
        or plan.event_scope != "previous_record"
        and q.find(exp.Window)
        or len(list(q.find_all(exp.Select))) != 1
        or not q.args.get("from_")
    ):
        return None
    joins = q.args.get("joins") or []
    if len(physical) != len(joins) + 1 or any(
        j.kind not in ("", "INNER", "OUTER")
        or (j.kind == "OUTER" and j.side != "LEFT")
        or not j.args.get("on")
        or any(v for k, v in j.args.items() if k not in {"this", "on", "kind", "side"})
        for j in joins
    ):
        return None
    aliases = {t.alias_or_name: t.name.lower() for t in physical}
    if len({a.lower() for a in aliases}) != len(physical):
        return None
    cols = fields[next(iter(names))]
    if plan.event_scope == "all_at_last" and len(aliases) == 1:
        return _last_day(q, cols, plan)
    if plan.event_scope == "previous_record" and len(aliases) == 1:
        return _previous(q, cols)
    if plan.event_scope == "after_first" and len(aliases) == 1:
        return _cohort(q, cols, text)
    if plan.event_scope == "buyer_category" and len(aliases) == 1:
        return _qualify(q, cols, plan)
    if plan.event_scope == "buyer_day" and len(names) == 1 and len(aliases) == 2:
        return _pairs(q, cols, plan)
    if plan.event_scope == "rows_per_buyer" and _valid_path(schema, tables, fields, names, dialect):
        return _frequency(q, aliases, fields, dialect)
    if plan.event_scope == "refund_date" and plan.date_field:
        return _region(q, aliases, tables, fields, schema, dialect, text)
    return None


def _category_absence(q, fields, text):
    """把错误提前的否定条件还原成组资格，保留所有其他行过滤与维度。"""
    if (
        not _plain(q, {"where", "group", "order", "joins"})
        or not q.args.get("where")
        or not q.args.get("group")
        or not q.args.get("joins")
        or any(
            j.side or j.kind not in ("", "INNER") or j.method or not j.args.get("on")
            for j in q.args["joins"]
        )
    ):
        return
    refs = [q.args["from_"].this, *(j.this for j in q.args["joins"])]
    if not all(_direct_table(t) for t in refs):
        return
    owners = {t.alias_or_name: fields[t.name.lower()] for t in refs}
    if len(owners) != len(refs):
        return
    clauses = list(_conjuncts(q.args["where"].this))
    terms = [
        t
        for t in clauses
        if isinstance(t, exp.NEQ)
        and isinstance(t.this, exp.Column)
        and isinstance(t.expression, exp.Literal)
        and t.expression.is_string
    ]
    if len(terms) != 1:
        return
    term = terms[0]
    name, literal = term.this, term.expression
    if (
        not _belongs(name, owners.get(name.table, {}), r"(?:商品)?(?:类目|分类|品类)名称")
        or not re.fullmatch(r"[一-鿿A-Za-z0-9]{2,30}", literal.this)
        or not re.search(
            r"(?:从(?:来)?没(?:有)?|从未|未曾|不曾|一次(?:也|都)没).{0,4}(?:购买|买|购入)(?:过|了)?[『「“'\"]?"
            + re.escape(literal.this)
            + r"(?:类目|类商品|[』」”'\"?？,，。;；]|$)",
            text,
        )
        or any(name in list(x.find_all(exp.Column)) for x in clauses if x is not term)
    ):
        return
    dims = q.args["group"].expressions
    if not all(
        isinstance(c, exp.Column)
        and _belongs(c, owners.get(c.table, {}), _PERSON + "|用户名|用户姓名|买家姓名")
        for c in dims
    ):
        return
    if not any(_belongs(c, owners[c.table], _PERSON) for c in dims):
        return
    if not any(
        _belongs(key := _distinct_arg(s.unalias()), owners[name.table], _CATEGORY)
        and key.table == name.table
        for s in q.selects
    ):
        return
    keep = [t for t in clauses if t is not term]
    q.set("where", exp.Where(this=exp.and_(*keep)) if keep else None)
    hit = (
        exp.case()
        .when(name.copy().eq(literal.copy()), exp.Literal.number(1))
        .else_(exp.Literal.number(0))
    )
    q.having(exp.Sum(this=hit).eq(0), copy=False)
    return q, "按买家对全部订单验证目标类目命中数为零，保留原有买家范围。"


def _both_frequencies(q, minimum, fields):
    """两种数量都已投影，仅补充明确要求的整组资格，不改变计数或联表。"""
    if (
        not _plain(q, {"with_", "group", "order", "joins"})
        or not q.args.get("group")
        or not minimum
    ):
        return
    measures = []
    for p in q.selects:
        metric = p.unalias()
        if metric in q.args["group"].expressions:
            continue
        branch = _distinct_arg(metric)
        if not (
            isinstance(branch, exp.Case)
            and not branch.this
            and len(branch.args["ifs"]) == 1
            and isinstance(branch.args.get("default"), (exp.Null, type(None)))
        ):
            return
        expr = branch.args["ifs"][0]
        if not isinstance(expr.args.get("true"), exp.Column) or not isinstance(
            expr.this.this, exp.Column
        ):
            return
        measures.append((metric, expr.this, expr.args["true"]))
    if len(measures) != 2 or measures[0][2] != measures[1][2]:
        return
    missing = [
        pred
        for _, pred, _ in measures
        if isinstance(pred, exp.Is) and isinstance(pred.expression, exp.Null)
    ]
    multiple = [
        pred
        for _, pred, _ in measures
        if isinstance(pred, exp.GTE) and pred.expression == exp.Literal.number(minimum)
    ]
    if (
        not missing
        or not multiple
        or missing[0].this.table != multiple[0].this.table
        or not missing[0].this.table
    ):
        return
    if not any(
        j.side == "LEFT" and j.this.alias_or_name == missing[0].this.table
        for j in q.args.get("joins") or ()
    ):
        return
    # 校验比较的数量确实来自按订单键聚合的退款流水。不同的业务键或时间口径不互换。
    join = next(j for j in q.args["joins"] if j.this.alias_or_name == missing[0].this.table)
    source = join.this
    ctes = {c.alias.lower(): c.this for c in q.ctes}
    aggregate = (
        ctes.get(source.name.lower())
        if _direct_table(source)
        else source.this
        if isinstance(source, exp.Subquery)
        else None
    )
    if (
        not isinstance(aggregate, exp.Select)
        or not _plain(aggregate, {"group"})
        or not aggregate.args.get("from_")
    ):
        return
    events = aggregate.args["from_"].this
    if not _direct_table(events) or not (cols := fields.get(events.name.lower())):
        return
    projection = {c.alias_or_name: c.unalias() for c in aggregate.selects}
    key = projection.get(missing[0].this.name)
    count = projection.get(multiple[0].this.name)
    if not (
        _belongs(key, cols, _ORDER)
        and _group(aggregate, [key])
        and isinstance(count, exp.Count)
        and (
            _belongs(count.this, cols, r"退款(?:单|流水)?(?:ID|编号|号)")
            or (
                isinstance(count.this, exp.Star)
                and _field(cols, r"^退款(?:单|流水)?(?:ID|编号|号)$")
            )
        )
    ):
        return
    on = join.args.get("on")
    if not isinstance(on, exp.EQ) or {on.this, on.expression} != {missing[0].this, measures[0][2]}:
        return
    q.having(
        *(exp.GT(this=m.copy(), expression=exp.Literal.number(0)) for m, _, _ in measures),
        copy=False,
    )
    return q, "按分组同时要求无匹配订单数和多次匹配订单数大于零。"


def _check_grain(q, plan, schema, text, dialect):
    if (
        not q.args.get("from_")
        or q.find(exp.Hint, exp.Into, exp.SetOperation, exp.Window)
        or any(n.comments for n in q.walk())
    ):
        return
    tables, fields = _catalog(schema)
    aliases = {c.alias.lower() for c in q.find_all(exp.CTE)}
    if set(tables) & aliases:
        return
    sources = list(q.find_all(exp.Table))
    if not sources or not all(_direct_table(t) for t in sources):
        return
    names = {t.name.lower() for t in sources} - aliases
    if not names or not _valid_path(schema, tables, fields, names, dialect):
        return
    if plan.eligibility == "without_category":
        return _category_absence(q, fields, text)
    if plan.eligibility == "both" and plan.measure == "orders_by_frequency":
        return _both_frequencies(q, plan.minimum, fields)


def repair_warehouse(
    sql: str, dialect: str, schema: dict, question: str
) -> tuple[str, list[str]] | None:
    plan = warehouse_plan(question)
    intent = relational_intent(question)
    if not plan.guidance():
        if intent.sequence == "last_day":
            plan = WarehousePlan("day", "all_at_last", date_field="dt")
        elif intent.sequence == "previous_rank":
            plan = WarehousePlan("category_date", "previous_record")
        elif intent.measure == "refunds_per_buyer":
            plan = WarehousePlan("buyer_category", "rows_per_buyer")
    if (
        not sql
        or not schema
        or (not plan.guidance() and intent.eligibility not in {"both", "without_category"})
        or dialect not in {"hive", "sqlite", "mysql", "spark"}
    ):
        return None
    text = semantic_text(question)
    if re.search(
        r"已有|历史快照|跨库|租户|分区对齐|仅限|必须只|仅统计成功|排除失败|退款成功|成功退款|状态为|剔除|未删|仅已支付|仅付款|下单时间排序|按日期排序",
        text,
    ):
        return None
    try:
        stmts = parse(sql, read=dialect)
        if len(stmts) != 1 or not isinstance(stmts[0], exp.Select):
            return None
        if intent.eligibility in {"both", "without_category"}:
            result = _check_grain(stmts[0], intent, schema, text, dialect)
        else:
            result = _repair(stmts[0], plan, schema, dialect, text)
        if not result:
            return None
        q, note = result
        fixed = q.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(fixed, read=dialect) != q or validate_column_bindings(fixed, schema, dialect):
            return None
        return fixed, [note]
    except (SqlglotError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return None
