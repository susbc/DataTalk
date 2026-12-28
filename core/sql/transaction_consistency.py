"""依据交易语义槽核对物理表、条件所属层和结果列，保留原 SQL 的业务限制。

仅在列注释、枚举和原语法树提供一致证据时提交候选。候选仍由生成器执行
常规权限、只读和字段校验。这里不执行 SQL，也不向外补充新的物理表。
"""

from __future__ import annotations

from dataclasses import dataclass
from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from ..chain.transaction_intent import transaction_check
from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .column_binding import validate_column_bindings
from .flow_repair import _account_key, _code, _field, _stamp, _unit
from .group_scope_repair import _active_filter
from .join_repair import _NAME, _SCOPE, _catalog, _same_namespace
from .path_repair import _table
from .role_scope_repair import _deleted
from .series_repair import _plain
from .validator import internal_tables


def _key(fields):
    return _field(fields, r"(?:平台)?交易单号")


def _holder(fields):
    return _field(fields, r"(?:平台)?用户(?:唯一)?(?:ID|编号)")


@dataclass(frozen=True, slots=True)
class _Source:
    table: exp.Table
    fields: dict
    role: str

    @property
    def alias(self):
        return self.table.alias_or_name

    def col(self, key):
        if not key or key not in self.fields:
            raise ValueError("列定义不唯一")
        return exp.column(self.fields[key]["column_name"], table=self.alias)

    def field(self, pattern):
        return self.col(_field(self.fields, pattern))

    def enum(self, label):
        name, code = _code(self.fields, label) or (None, None)
        return self.col(name).eq(code)

    @property
    def fee(self):
        return self.field(r"手续费(?:金额)?")

    @property
    def principal(self):
        return self.field(r"(?:交易)?本金(?:金额)?")

    @property
    def account(self):
        return self.col(_account_key(self.fields))

    @property
    def unit(self):
        return self.col(_unit(self.fields))

    @property
    def active(self):
        return self.col(_deleted(self.fields)).eq(0)

    def count(self, item):
        if not isinstance(item, exp.Count) or item.expressions:
            return False
        term = item.this
        return isinstance(term, exp.Star) or (
            isinstance(term, exp.Column)
            and term.table in ("", self.alias)
            and self.fields[term.name].get("is_nullable") is False
        )


def _sources(q, schema, dialect):
    tables, fields = _catalog(schema)
    sources = []
    for t in q.find_all(exp.Table):
        if q.ctes and t.name == q.ctes[0].alias and t.find_ancestor(exp.CTE) is None and _table(t):
            continue
        if not _table(t) or t.name.lower() in internal_tables(dialect):
            return []
        name = t.name.lower()
        cols = fields.get(name)
        if (
            not cols
            or any(_SCOPE.search(k) or c.get("type_discriminator") for k, c in cols.items())
            or not _active_filter(schema, tables, fields, name)
            or _deleted(cols) != "is_deleted"
        ):
            return []
        if _key(cols) and _account_key(cols) and _code(cols, "成功"):
            role = "event"
        elif _holder(cols) and _account_key(cols) and _unique_key(cols, _account_key(cols)):
            role = "owner"
        elif _code(cols, "用户") and _field(cols, r"(?:拉黑|名单)对象(?:ID|编号)?"):
            role = "listing"
        else:
            return []
        sources.append(_Source(t, cols, role))
    if not _same_namespace(
        [
            schema,
            *(
                row
                for src in sources
                for row in (tables[src.table.name.lower()], *src.fields.values())
            ),
        ]
    ):
        return []
    return sources


def _direct(query, sources):
    result = [s for s in sources if s.table.find_ancestor(exp.Select) is query]
    if len({s.alias.lower() for s in result}) != len(result):
        return []
    return result


def _outer_predicates(q):
    if where := q.args.get("where"):
        return list(_conjuncts(where.this))
    return []


def _active_roles(q, sources, plan):
    """按别名独立核对删除条件，外连接右侧只在 ON 中添加。"""
    changes = []
    for scope in q.find_all(exp.Select):
        entries = _direct(scope, sources)
        if not entries or not _table(scope.args["from_"].this):
            continue
        joins = scope.args.get("joins") or []
        if len(entries) != len(joins) + 1 or any(
            j.side not in ("", "LEFT")
            or j.kind not in ("", "INNER", "OUTER")
            or j.method
            or not j.args.get("on")
            for j in joins
        ):
            continue
        for entry in entries:
            if (len(sources) > 1 or plan.active_roles) and entry.role not in plan.active_roles:
                continue
            flag = entry.active.this
            references = [
                x
                for x in scope.find_all(exp.Column)
                if x.find_ancestor(exp.Select) is scope
                and x.name.lower() == flag.name.lower()
                and (not x.table or x.table.lower() == entry.alias.lower())
            ]
            if references:
                continue
            join = entry.table.parent
            if isinstance(join, exp.Join) and join.side == "LEFT":
                join.set("on", exp.and_(join.args["on"], entry.active))
            else:
                scope.where(entry.active, copy=False)
            changes.append(flag.sql())
    if changes:
        return (
            "根据有效记录范围，在各自的查询层或外连接条件补齐逻辑删除过滤 "
            + "、".join(changes)
            + "。"
        )


def _extremum(q, event, plan):
    """正值限制只参与极值计算，保留未收费记录的计数贡献。"""
    cls = exp.Min if plan.fee_extremum == "min" else exp.Max
    matches = [p.unalias() for p in q.selects if isinstance(p.unalias(), cls)]
    if len(matches) != 1 or not any(event.count(p.unalias()) for p in q.selects):
        return
    agg = matches[0]
    fee = agg.this
    if (
        not isinstance(fee, exp.Column)
        or fee.name != event.fee.name
        or fee.table not in ("", event.alias)
    ):
        return
    predicate = exp.GT(this=fee.copy(), expression=exp.Literal.number(0))
    tests = _outer_predicates(q)
    if any(c.name == fee.name for p in tests for c in p.find_all(exp.Column)):
        if predicate not in tests or any(
            t != predicate and any(c.name == fee.name for c in t.find_all(exp.Column))
            for t in tests
        ):
            return
        tests = [t for t in tests if t != predicate]
        q.set("where", exp.Where(this=exp.and_(*tests)) if tests else None)
    agg.set("this", exp.Case().when(predicate, fee.copy()))
    return "仅对正手续费求极值，零手续费流水仍参与整组计数。"


def _channel_code(q, event, plan):
    """只允许替换已有的单个等值条件，列与中文名必须与元数据及问句一致。"""
    key = _field(event.fields, r"(?:支付|交易)(?:渠道|通道)(?:编码)?")
    if not key or not plan.channel_code:
        return
    info = event.fields[key]
    if (
        not (info.get("column_type") or "")
        .lower()
        .startswith(("char", "varchar", "text", "string"))
    ):
        return
    tests = [t for t in _outer_predicates(q) if any(c.name == key for c in t.find_all(exp.Column))]
    if len(tests) != 1 or not isinstance(test := tests[0], exp.EQ):
        return
    col, value = test.this, test.expression
    if (
        isinstance(col, exp.Column)
        and col.table in ("", event.alias)
        and value == exp.Literal.string(plan.channel_label)
    ):
        test.set("expression", exp.Literal.string(plan.channel_code))
        return "支付渠道使用问题中与展示名配对的明确编码。"


def _lift_rank(q, event, limit):
    """把对名次的同层过滤外移，分组、其他 HAVING 条件和排序保留在相应的层。"""
    if not limit or not q.args.get("group") or not _plain(q, {"where", "group", "having", "order"}):
        return
    ranks = [p for p in q.selects if isinstance(p.unalias(), exp.Window)]
    if len(ranks) != 1 or not isinstance(ranks[0].unalias().this, exp.DenseRank):
        return
    names = [p.alias_or_name for p in q.selects]
    alias = ranks[0].alias
    if (
        not alias
        or alias.lower() in event.fields
        or any(not _NAME.fullmatch(n) for n in names)
        or len(set(n.casefold() for n in names)) != len(names)
        or q.find(exp.Subquery, exp.CTE)
    ):
        return
    tests = [
        (key, term)
        for key in ("where", "having")
        if q.args.get(key)
        for term in _conjuncts(q.args[key].this)
        if term.find(exp.Window) or any(c.name == alias for c in term.find_all(exp.Column))
    ]
    if len(tests) != 1:
        return
    key, test = tests[0]
    if test != (exp.column(alias) <= limit) and test != (ranks[0].unalias().copy() <= limit):
        return
    ordered = q.args.get("order")
    if ordered:
        ordered = ordered.copy()
        for term in ordered.expressions:
            value = term.this
            if not isinstance(value, exp.Column):
                return
            projected = [p for p in q.selects if p.unalias() == value]
            if not value.table and value.name in names:
                continue
            if len(projected) != 1:
                return
            term.set("this", exp.column(projected[0].alias_or_name))
    inner = q.copy()
    remaining = [p for p in _conjuncts(inner.args[key].this) if p != test]
    inner.set(key, type(q.args[key])(this=exp.and_(*remaining)) if remaining else None)
    inner.set("order", None)
    # AST 先完成所有结构检查再整体替换。外层不继承物理表的限定名。
    outer = (
        exp.select(*(exp.column(n) for n in names))
        .from_(inner.subquery("ranked_rows"))
        .where(exp.column(alias) <= limit)
    )
    outer.set("order", ordered)
    for k in list(q.args):
        q.set(k, None)
    for k, v in outer.args.items():
        q.set(k, v)
    return "在分组后计算连续排名，再于外层筛选名次，保留边界并列项。"


def _principal_share(q, event, types):
    """对照类型枚举验证分子、分母和零值判断。仅支持全局限定成功的一层聚合。"""
    if q.args.get("having") or not q.args.get("group") or q.find(exp.Window, exp.Subquery):
        return
    enums = [event.enum(label) for label in types]
    kind = enums[0].this
    if not all(t.this == kind for t in enums):
        return
    codes = {t.expression for t in enums}
    success = event.enum("成功")
    predicates = _outer_predicates(q)

    def normal(node):
        node = node.copy()
        for c in node.find_all(exp.Column):
            if c.table and c.table != event.alias:
                raise ValueError("不是同一流水来源")
            c.set("table", None)
        return node

    status = normal(success)
    if status not in [normal(p) for p in predicates] or any(
        c.name == kind.name for t in predicates for c in t.find_all(exp.Column)
    ):
        return
    amount = event.principal

    def scope(node):
        if not isinstance(node, exp.Sum):
            return
        arg = normal(node.this)
        if arg == normal(amount):
            return "all"
        if (
            not isinstance(arg, exp.Case)
            or arg.this
            or len(arg.args["ifs"]) != 1
            or arg.args.get("default") != exp.Literal.number(0)
        ):
            return
        branch = arg.args["ifs"][0]
        if branch.args["true"] != normal(amount):
            return
        tests = [p for p in _conjuncts(branch.this) if p != status]
        if not tests:
            return "all"
        if (
            len(tests) == 1
            and isinstance(tests[0], exp.In)
            and tests[0].this == normal(kind)
            and set(tests[0].expressions) == codes
        ):
            return "subset"

    metrics = [p.unalias() for p in q.selects if p.find(exp.AggFunc)]
    if len(metrics) != 2:
        return
    total = next((m for m in metrics if isinstance(m, exp.Sum)), None)
    if not scope(total):
        return
    ratio = next(m for m in metrics if m is not total)
    div = ratio
    if isinstance(ratio, exp.Case):
        if ratio.this or len(ratio.args["ifs"]) != 1:
            return
        branch = ratio.args["ifs"][0]
        cmp = branch.this
        if (
            not isinstance(cmp, exp.EQ)
            or not scope(cmp.this)
            or cmp.expression != exp.Literal.number(0)
            or not isinstance(branch.args["true"], exp.Null)
        ):
            return
        div = ratio.args.get("default")
    if not isinstance(div, exp.Div):
        return
    top, den = div.this.unnest(), div.expression.unnest()
    if isinstance(den, exp.Nullif) and den.expression == exp.Literal.number(0):
        den = den.this
    if isinstance(top, exp.Cast) and top.to.this in (
        exp.DataType.Type.DECIMAL,
        exp.DataType.Type.DOUBLE,
    ):
        top = top.this
    elif isinstance(top, exp.Mul):
        if top.this == exp.Literal.number("1.0"):
            top = top.expression
        elif top.expression == exp.Literal.number("1.0"):
            top = top.this
    if scope(top) != "subset" or scope(den) != "all":
        return
    if (
        scope(total) == "all"
        and ratio is div
        and isinstance(div.expression, exp.Nullif)
        and isinstance(div.this, exp.Mul)
    ):
        return
    if not event.table.alias:
        amount.set("table", None)
    full = exp.Sum(this=amount)
    total.replace(full.copy())
    ratio.replace(
        exp.Div(
            this=exp.Mul(this=exp.Literal.number("1.0"), expression=top.copy()),
            expression=exp.Nullif(this=full, expression=exp.Literal.number(0)),
        )
    )
    return "类型限制只用于占比分子。全部成功本金同时用于总额、分母和零值判断。"


def _ratio(q, event, plan):
    """核对分子枚举、分母粒度、小数运算和是否单列中间值。"""
    ratios = [p.unalias() for p in q.selects if isinstance(p.unalias(), exp.Div)]
    guarded = None
    if not ratios and plan.ratio_basis == "charged":
        # 直接按流水分组时每组至少一行，对非空键的计数不可能为零。
        guards = [p.unalias() for p in q.selects if isinstance(p.unalias(), exp.If)]
        if len(guards) == 1:
            check = guards[0].this
            other = guards[0].args.get("false")
            if (
                isinstance(check, exp.EQ)
                and event.count(check.this)
                and check.expression == exp.Literal.number(0)
                and guards[0].args["true"] in (exp.Literal.number(0), exp.Literal.number("0.0"))
                and isinstance(other, exp.Div)
                and check.this == other.expression
            ):
                guarded = guards[0]
                ratios.append(other)
    if len(ratios) != 1:
        return
    div = ratios[0]
    charged = plan.ratio_basis == "charged"
    label = plan.ratio_status or "失败"
    indicator = event.fee if charged else event.enum(label).this
    if any(c.name == indicator.name for t in _outer_predicates(q) for c in t.find_all(exp.Column)):
        return
    top, bottom = div.this.unnest(), div.expression.unnest()
    if isinstance(bottom, exp.Nullif) and bottom.expression == exp.Literal.number(0):
        bottom = bottom.this
    decimal = isinstance(top, exp.Mul) and top.this == exp.Literal.number("1.0")
    if decimal:
        top = top.expression.unnest()
    if isinstance(top, exp.Cast) and top.to.this in {
        exp.DataType.Type.DECIMAL,
        exp.DataType.Type.DOUBLE,
        exp.DataType.Type.FLOAT,
    }:
        decimal = decimal or top.to.this != exp.DataType.Type.DECIMAL
        top = top.this
    if not isinstance(top, exp.Sum) or not isinstance(top.this, exp.Case):
        return
    case = top.this
    if case.this or len(case.args["ifs"]) != 1 or case.args.get("default") != exp.Literal.number(0):
        return
    branch = case.args["ifs"][0]
    value = branch.args["true"]
    if plan.ratio_basis in {"count", "charged"}:
        if not event.count(bottom) or value != exp.Literal.number(1):
            return
    elif (
        not isinstance(bottom, exp.Sum)
        or not isinstance(value, exp.Column)
        or value.name != event.principal.name
        or value.table not in ("", event.alias)
        or bottom.this != value
    ):
        return
    condition = branch.this
    if (
        not isinstance(condition.this, exp.Column)
        or condition.this.name != indicator.name
        or condition.this.table not in ("", event.alias)
    ):
        return
    col = condition.this
    if charged:
        correct = _positive(col)
        if condition != correct:
            return
    else:
        correct = col.eq(event.enum(label).expression)
        if condition != correct and (
            label != "失败" or condition != col.neq(event.enum("成功").expression)
        ):
            return
    changed = False
    # 重复的分子若在分组、排序等被引用，或用户需要单独展示，保留该项。
    extra = [p for p in q.selects if p.unalias() == top]
    if (
        not plan.separate_numerator
        and len(extra) == 1
        and any(p.unalias() == bottom for p in q.selects)
        and not any(c.name == extra[0].alias for c in q.find_all(exp.Column) if not c.table)
        and not any(isinstance(t.this, exp.Literal) for t in q.find_all(exp.Ordered))
        and not any(isinstance(k, exp.Literal) for k in q.args["group"].expressions)
    ):
        extra[0].pop()
        changed = True
    if condition != correct:
        if extra and not changed:
            return
        branch.set("this", correct)
        changed = True
    if not decimal:
        div.set("this", exp.Mul(this=exp.Literal.number("1.0"), expression=top.copy()))
        changed = True
    if guarded is not None:
        guarded.replace(div.copy())
        changed = True
    if changed:
        if charged:
            return "保留收费笔数作为比例分子，用全组笔数作分母并按小数相除，仅投影要求的指标。"
        return f"只把明确{label}的交易计入分子，按相同口径的全状态总额或总笔数计算小数占比，并核对是否要求单列分子。"


def _order(window, src, function=exp.RowNumber):
    """流水时间与唯一单号共同构成稳定顺序。"""
    out = window.args.get("order")
    if (
        not isinstance(window.this, function)
        or window.args.get("spec")
        or window.args.get("alias")
        or not out
        or any(t.args.get("desc") for t in out.expressions)
    ):
        return False
    keys = window.args.get("partition_by") or []
    order = [t.this for t in out.expressions]
    seq = _key(src.fields)
    return (
        _unique_key(src.fields, seq)
        and src.fields[seq].get("is_nullable") is False
        and all(isinstance(c, exp.Column) and c.table in ("", src.alias) for c in keys + order)
        and [c.name for c in keys] == [src.account.name, src.unit.name]
        and [c.name for c in order] == [_stamp(src.fields), seq]
    )


def _adjacent(q, event, plan):
    """只有实际相邻的两笔才可比较。缺少前笔时窗口必须返回 NULL。"""
    source = q.args["from_"].this
    if q.ctes:
        if (
            len(q.ctes) != 1
            or q.ctes[0].alias != source.name
            or q.args["with_"].args.get("recursive")
            or q.ctes[0].alias_column_names
        ):
            return
        inner = q.ctes[0].this
    elif isinstance(source, exp.Subquery) and source.alias and not source.alias_column_names:
        inner = source.this
    else:
        return
    if (
        not isinstance(inner, exp.Select)
        or event.table.find_ancestor(exp.Select) is not inner
        or not _plain(inner, {"where"})
        or not _plain(q, {"with_", "where", "order"})
        or not q.args.get("where")
        or q.find(exp.Exists)
    ):
        return
    measurement = event.fee if plan.prior_measure == "fee" else event.principal
    current = [
        p
        for p in inner.selects
        if isinstance(p.unalias(), exp.Column) and p.unalias().name == measurement.name
    ]
    lags = [
        p
        for p in inner.selects
        if isinstance(p.unalias(), exp.Window) and isinstance(p.unalias().this, exp.Lag)
    ]
    if (
        len(current) != 1
        or len(lags) != 1
        or not lags[0].alias
        or len({p.alias_or_name.lower() for p in inner.selects}) != len(inner.selects)
    ):
        return
    window = lags[0].unalias()
    lag = window.this
    if (
        not _order(window, event, exp.Lag)
        or lag.this != current[0].unalias()
        or lag.args.get("offset") != exp.Literal.number(1)
        or lag.args.get("default") != exp.Literal.number(0)
    ):
        return
    now, prior = current[0].alias_or_name, lags[0].alias
    op = exp.GT if plan.comparison == "gt" else exp.LT
    inverse = exp.LT if plan.comparison == "gt" else exp.GT
    for condition in _outer_predicates(q):
        if not isinstance(condition, (exp.GT, exp.LT)) or any(
            not isinstance(t, exp.Column) or t.table not in ("", source.alias_or_name)
            for t in (condition.this, condition.expression)
        ):
            continue
        expected = (
            (now, prior)
            if isinstance(condition, op)
            else (prior, now)
            if isinstance(condition, inverse)
            else ()
        )
        if (condition.this.name, condition.expression.name) == expected:
            lag.set("default", None)
            return "窗口首笔没有上一笔可比较，去掉 LAG 的零值默认参数，避免首笔被当作上涨或下降。"


def _duplicate_fee_filter(q, event, plan):
    """内层编号，次层对已收费的流水取首尾。相同的正值条件不能提前应用两次。"""
    if len(q.ctes) != 1 or q.args["with_"].args.get("recursive") or q.ctes[0].alias_column_names:
        return
    wrapper = q.args["from_"].this
    if not isinstance(wrapper, exp.Subquery) or not wrapper.alias or wrapper.alias_column_names:
        return
    first, second = q.ctes[0].this, wrapper.this
    if not all(
        isinstance(layer, exp.Select) and _plain(layer, {"where"}) for layer in (first, second)
    ):
        return
    if (
        not _plain(q, {"with_", "where", "order"})
        or not _table(second.args["from_"].this)
        or second.args["from_"].this.name != q.ctes[0].alias
        or event.table.find_ancestor(exp.Select) is not first
    ):
        return
    windows = []
    for layer in (first, second):
        cols = [p for p in layer.selects if isinstance(p.unalias(), exp.Window)]
        if (
            len(cols) != 1
            or not cols[0].alias
            or not isinstance(cols[0].unalias().this, exp.RowNumber)
        ):
            return
        windows.append(cols[0])
    source, rnk = windows
    window = rnk.unalias()
    if not _order(source.unalias(), event) or not window.args.get("order"):
        return
    order = window.args["order"].expressions
    partitions = window.args.get("partition_by") or []
    keys = [event.account.name, event.unit.name]
    if (
        len(order) != 1
        or order[0].this != exp.column(source.alias)
        or bool(order[0].args.get("desc")) != (plan.fee_ordinal == "last")
        or partitions != [exp.column(k) for k in keys]
        or source.alias.lower() in event.fields
        or source.alias.lower() == rnk.alias.lower()
        or any(not isinstance(p, exp.Column) for p in first.selects if p is not source)
        or not {*keys, event.fee.name} <= {p.name for p in first.selects}
        or not {*keys, source.alias}
        <= {p.name for p in second.selects if isinstance(p, exp.Column)}
        or not any(p.unalias() == exp.column(source.alias) for p in q.selects)
        or _outer_predicates(q) != [exp.column(rnk.alias).eq(1)]
    ):
        return
    tests = _outer_predicates(first)
    charge = _positive(event.fee)
    if (
        charge not in tests
        or event.enum("成功") not in tests
        or event.active not in tests
        or _outer_predicates(second) != [_positive(exp.column(event.fee.name))]
    ):
        return
    first.set("where", exp.Where(this=exp.and_(*(p for p in tests if p != charge))))
    return "首层对全部成功流水编号，仅在下一层按正手续费筛选，避免遗漏之前的免费交易。"


def _ordinal(q, src, plan):
    if len(q.selects) != 3 or not _plain(q, {"where", "group", "having", "order"}):
        return
    dims = [p.unalias() for p in q.selects[:2]]
    last = q.selects[-1]
    window = last.unalias()
    if (
        not isinstance(window, exp.Window)
        or not _order(window, src)
        or dims != window.args["partition_by"]
    ):
        return
    if (
        any(p.alias and p.alias != p.unalias().name for p in q.selects[:2])
        or not last.alias
        or last.alias.lower() in src.fields
    ):
        return
    tests = _outer_predicates(q)
    fee = src.fee
    if not dims[0].table:
        fee.set("table", None)
    positive = exp.GT(this=fee.copy(), expression=exp.Literal.number(0))
    if any(c.name == fee.name for t in tests if t != positive for c in t.find_all(exp.Column)):
        return
    if q.args.get("having") and q.args["having"].this != exp.GT(
        this=exp.Min(this=fee.copy()), expression=exp.Literal.number(0)
    ):
        return
    if q.args.get("group") and any(
        x not in [*dims, exp.column(last.alias)] for x in q.args["group"].expressions
    ):
        return
    if plan.status == "成功" and not any(
        t == src.enum("成功")
        or t == exp.column(src.enum("成功").this.name).eq(src.enum("成功").expression)
        for t in tests
    ):
        return
    if q.args.get("order") and any(t.this not in dims for t in q.args["order"].expressions):
        return
    inner = q.copy()
    for arg in ("order", "group", "having"):
        inner.set(arg, None)
    inner.set("expressions", [*(p.copy() for p in dims), fee.copy(), last.copy()])
    inner.set("where", exp.Where(this=exp.and_(*(p for p in tests if p != positive))))
    agg = exp.Min if plan.fee_ordinal == "first" else exp.Max
    q.set("from_", exp.From(this=inner.subquery(src.alias)))
    q.set(
        "expressions",
        [p.copy() for p in q.selects[:2]]
        + [agg(this=exp.column(last.alias, table=src.alias)).as_(last.alias)],
    )
    q.set("where", exp.Where(this=positive))
    q.set("group", exp.Group(expressions=[d.copy() for d in dims]))
    q.set("having", None)
    return "先对全部符合范围的交易按时间和单号编号，再筛选正手续费，取每个账号与币种所需的序号。"


def _grouped_ordinal(q, event, plan):
    """向外移动收费条件。提前筛掉免费交易，会把首笔收费的序号恒定为一。"""
    source = q.args["from_"].this
    if q.ctes:
        if (
            len(q.ctes) != 1
            or q.args["with_"].args.get("recursive")
            or not _table(source)
            or q.ctes[0].alias != source.name
            or source.name.lower() == event.table.name.lower()
            or q.ctes[0].alias_column_names
        ):
            return
        inner = q.ctes[0].this
    elif isinstance(source, exp.Subquery) and source.alias and not source.alias_column_names:
        inner = source.this
    else:
        return
    if (
        not isinstance(inner, exp.Select)
        or event.table.find_ancestor(exp.Select) is not inner
        or not _plain(inner, {"where"})
        or not _plain(q, {"with_", "where", "group", "having", "order"})
        or not q.args.get("group")
        or len(q.selects) != 3
        or not inner.args.get("where")
        or inner.find(exp.Subquery, exp.Exists)
    ):
        return
    wins = [p for p in inner.selects if isinstance(p.unalias(), exp.Window)]
    if len(wins) != 1 or not wins[0].alias or not _order(wins[0].unalias(), event):
        return
    win = wins[0]
    projected = {
        p.name for p in inner.selects if isinstance(p, exp.Column) and p.table in ("", event.alias)
    }
    if (
        len(projected) != len(inner.selects) - 1
        or win.alias.lower() in event.fields
        or not {event.account.name, event.unit.name} <= projected
    ):
        return
    aggregate = q.selects[-1].unalias()
    dimensions = [p.unalias() for p in q.selects[:2]]
    cls = exp.Min if plan.fee_ordinal == "first" else exp.Max
    if (
        not isinstance(aggregate, cls)
        or not isinstance(aggregate.this, exp.Column)
        or aggregate.this.name != win.alias
        or dimensions != q.args["group"].expressions
        or any(
            not isinstance(c, exp.Column) or c.table not in ("", source.alias_or_name)
            for c in [*dimensions, aggregate.this]
        )
        or [d.name for d in dimensions] != [event.account.name, event.unit.name]
    ):
        return
    tests = _outer_predicates(inner)
    fee = event.fee
    success = event.enum("成功")
    if not win.unalias().args["partition_by"][0].table:
        fee.set("table", None)
        success.this.set("table", None)
    positive = _positive(fee)
    if (
        success not in tests
        or positive not in tests
        or any(c.name == fee.name for t in tests if t != positive for c in t.find_all(exp.Column))
    ):
        return
    outer = _positive(exp.column(fee.name, table=source.alias_or_name))
    if q.args.get("where") and q.args["where"].this not in (outer, _positive(exp.column(fee.name))):
        return
    if fee.name not in projected:
        inner.append("expressions", fee.copy())
    inner.set("where", exp.Where(this=exp.and_(*(p for p in tests if p != positive))))
    if not q.args.get("where"):
        q.where(outer, copy=False)
    return "先按全部成功流水排序编号，收费条件移到外层，保留免费交易对序号的贡献。"


def _linked(a, b):
    return a.eq(b), b.eq(a)


def _positive(expr):
    return exp.GT(this=expr.copy(), expression=exp.Literal.number(0))


def _exclusion(q, event, owner, plan):
    """将主体的全历史资格与本期指标范围分离，负例按账号相关。"""
    if (
        not _plain(q, {"where", "group", "joins", "having", "order"})
        or len(q.args.get("joins", [])) != 1
        or q.find(exp.Subquery, exp.Exists, exp.Window)
        or not q.args.get("group")
    ):
        return
    join = q.args["joins"][0]
    status, kind = event.enum("成功"), event.enum(plan.excluded_success)
    tests = _outer_predicates(q)
    if (
        join.side
        or join.kind not in ("", "INNER")
        or join.args["on"] not in _linked(event.account, owner.account)
        or event.fields[event.account.name].get("column_type")
        != owner.fields[owner.account.name].get("column_type")
        or status not in tests
        or kind not in tests
        or set(tests) - {kind, status, event.active, owner.active}
        or plan.restrict_totals
        or event.fields[event.account.name].get("is_nullable") is not False
        or owner.fields[owner.account.name].get("is_nullable") is not False
        or "event" not in plan.active_roles
        or "owner" not in plan.active_roles
    ):
        return
    if having := q.args.get("having"):
        allowed = {
            _positive(p.unalias())
            for p in q.selects
            if isinstance(p.unalias(), exp.Count) or p.unalias() == exp.Sum(this=event.fee)
        }
        if not set(_conjuncts(having.this)) <= allowed:
            return
    alias = "prior_event"
    if alias in {event.alias.lower(), owner.alias.lower()}:
        return
    history = _Source(
        exp.alias_(exp.to_table(event.table.name), alias, table=True), event.fields, "event"
    )
    sub = (
        exp.select(exp.Literal.number(1))
        .from_(history.table)
        .where(
            history.account.eq(event.account),
            history.enum(plan.excluded_success),
            history.enum("成功"),
            history.active,
        )
    )
    absent = exp.Not(this=exp.Exists(this=sub))
    q.set("where", exp.Where(this=exp.and_(*(x for x in tests if x != kind), absent)))
    q.set("having", None)
    return f"在账号范围排除有过成功{plan.excluded_success}的主体。按全部成功交易汇总，不把外层渠道、币种和手续费金额作为资格条件。"


def _previous(q, sources, plan):
    """窗口已有正确的分区和顺序，但外层错误地用全局偏移量定位邻居。"""
    if (
        len(sources) != 3
        or len({s.table.name.lower() for s in sources}) != 1
        or len(q.selects) != 3
        or not _plain(q, {"joins", "where", "order"})
        or len(q.args.get("joins", [])) != 1
    ):
        return
    first, previous, current = q.selects
    src = next(s for s in sources if s.table is q.args["from_"].this)
    if (
        first.unalias() != src.col(_key(src.fields))
        or current.unalias() != src.principal
        or previous.unalias() != current.unalias()
        or not previous.alias
        or previous.alias.lower() in src.fields
    ):
        return
    join = q.args["joins"][0]
    if (
        join.side
        or join.kind not in ("", "INNER")
        or not isinstance(join.this, exp.Subquery)
        or not join.this.alias
        or not join.args.get("on")
    ):
        return
    inner = join.this.this
    if not isinstance(inner, exp.Select) or not _plain(inner, {"where"}):
        return
    windows = list(inner.find_all(exp.Window))
    inner_src = next(s for s in sources if s.table is inner.args["from_"].this)
    if len(windows) != 1 or not _order(windows[0], inner_src):
        return
    expected = [src.account.name, src.unit.name, _key(src.fields)]
    if set(_conjuncts(join.args["on"])) != {
        src.col(k).eq(exp.column(k, table=join.this.alias)) for k in expected
    }:
        return
    tests = _outer_predicates(q)
    comparisons = [t for t in tests if isinstance(t, (exp.LT, exp.GT)) and t.this == src.principal]
    if len(comparisons) != 1 or not isinstance(comparisons[0].expression, exp.Subquery):
        return
    compare = comparisons[0]
    previous_row = compare.expression.this
    if not isinstance(previous_row, exp.Select) or not _plain(
        previous_row, {"where", "order", "limit", "offset"}
    ):
        return
    if (
        set(tests) - {compare} != {src.active, src.enum("成功")}
        or not previous_row.args.get("limit")
        or not previous_row.args.get("offset")
        or previous_row.args["limit"].expression != exp.Literal.number(1)
        or previous_row.args["offset"].expression != exp.Literal.number(1)
        or not previous_row.args.get("order")
        or previous_row.args["order"] != windows[0].args["order"]
        or previous_row.selects != [exp.column(src.principal.name)]
    ):
        return
    # 不允许移除任何额外的子查询约束。
    active = {exp.column(p.this.name).eq(p.expression) for p in (src.active, src.enum("成功"))}
    if set(_outer_predicates(inner)) != active or set(_outer_predicates(previous_row)) != active | {
        exp.column(key).eq(src.col(key)) for key in expected[:2]
    }:
        return
    if q.args.get("order") and any(
        t.this not in (src.account, src.unit, src.col(_stamp(src.fields)), first.unalias())
        for t in q.args["order"].expressions
    ):
        return
    lag = windows[0].copy()
    lag.set("this", exp.Lag(this=exp.column(src.principal.name)))
    projected = [exp.column(k) for k in (*expected, src.principal.name, _stamp(src.fields))]
    inner.set("expressions", [*projected, lag.as_(previous.alias)])
    prev = exp.column(previous.alias, table=src.alias)
    previous.set("this", prev.copy())
    op = exp.LT if plan.comparison == "lt" else exp.GT
    q.set("from_", exp.From(this=inner.subquery(src.alias)))
    q.set("joins", None)
    q.set("where", exp.Where(this=op(this=src.principal, expression=prev)))
    return "沿用已核对的账号、币种分区和时间顺序，以 LAG 取紧邻前笔，再过滤符合本金比较方向的流水。"


def _same_channel(q, entries):
    """付款与收款都是支出流水的账户角色。不能额外依赖一条转入流水。"""
    if (
        len(entries) != 4
        or [s.role for s in entries] != ["event", "event", "owner", "owner"]
        or len(q.selects) != 4
        or not _plain(q, {"joins", "where", "group", "order"})
        or not q.args.get("group")
    ):
        return
    event, other, payer, payee = entries
    joins = q.args.get("joins", [])
    if (
        event.table.name != other.table.name
        or payer.table.name != payee.table.name
        or len(joins) != 3
        or any(
            j.side or j.kind not in ("", "INNER") or j.method or not j.args.get("on") for j in joins
        )
        or not _unique_key(event.fields, _key(event.fields))
    ):
        return
    peer_pattern = r"(?:交易)?对方账号"
    pointer = other.field(peer_pattern)
    peer = event.field(peer_pattern)
    if any(
        e.fields[e.account.name].get("column_type")
        != payer.fields[payer.account.name].get("column_type")
        for e in (event, other)
    ) or event.fields[peer.name].get("column_type") != payer.fields[payer.account.name].get(
        "column_type"
    ):
        return
    tests = set(_outer_predicates(q))
    for j in joins:
        tests.update(_conjuncts(j.args["on"]))
    outgoing = [event.enum("转账支出"), event.enum("成功"), event.active]
    incoming = [other.enum("转账收入"), other.enum("成功"), other.active]
    expected = {
        *outgoing,
        *incoming,
        payer.active,
        payee.active,
        event.account.eq(pointer),
        event.account.eq(payer.account),
        pointer.eq(payee.account),
    }
    if tests != expected:
        return
    dim, flag, count, total = q.selects
    cond = flag.unalias()
    if (
        not isinstance(cond, exp.Case)
        or len(cond.args["ifs"]) != 1
        or not flag.alias
        or cond.this
        or cond.args.get("default") != exp.Literal.number(0)
        or cond.args["ifs"][0].args["true"] != exp.Literal.number(1)
        or dim.unalias() != event.unit
        or total.unalias() != exp.Sum(this=event.fee)
        or not (
            event.count(count.unalias())
            or isinstance(count.unalias(), exp.Count)
            and count.unalias().this == exp.Distinct(expressions=[event.col(_key(event.fields))])
        )
        or q.args["group"].expressions != [event.unit, exp.column(flag.alias)]
        or q.args.get("order")
        and any(t.this not in q.args["group"].expressions for t in q.args["order"].expressions)
    ):
        return
    predicate = cond.args["ifs"][0].this
    channel = r"支付渠道"
    equality = event.field(channel).eq(other.field(channel))
    condition_set = set(_conjuncts(predicate))
    if equality not in condition_set or condition_set - {
        equality,
        exp.Not(this=event.account.is_(exp.Null())),
        exp.Not(this=pointer.is_(exp.Null())),
    }:
        return
    cond.args["ifs"][0].set("this", payer.field(r"开户渠道").eq(payee.field(r"开户渠道")))
    q.set("joins", joins[1:])
    joins[1].set("on", event.account.eq(payer.account))
    joins[2].set("on", peer.eq(payee.account))
    q.set("where", exp.Where(this=exp.and_(*outgoing, payer.active, payee.active)))
    return (
        "以同一支出流水的本方和对方账号分别连接付款、收款账户，按两个账户的开户渠道是否相同汇总。"
    )


def _fix_holder(q, entries, plan):
    if (
        not q.args.get("group")
        or len(entries) != 2
        or {s.role for s in entries} != {"owner", "event"}
    ):
        return
    event = next(s for s in entries if s.role == "event")
    owner = next(s for s in entries if s.role == "owner")
    joins = q.args.get("joins", ())
    if (
        len(joins) != 1
        or joins[0].side
        or joins[0].kind not in ("", "INNER")
        or joins[0].args.get("on") not in _linked(event.account, owner.account)
        or owner.fields[owner.account.name].get("column_type")
        != event.fields[event.account.name].get("column_type")
    ):
        return
    user = owner.col(_holder(owner.fields))
    if user.name in event.fields:
        return
    invalid = [c for c in q.find_all(exp.Column) if c.table == event.alias and c.name == user.name]
    if not invalid or not q.find(exp.Exists) or q.find(exp.Subquery):
        return
    if any(
        c.find_ancestor(exp.Select) is not q
        and any(
            t.alias_or_name in {event.alias, owner.alias}
            for t in c.find_ancestor(exp.Select).find_all(exp.Table)
        )
        for c in invalid
    ):
        return
    if clause := q.args.get("having"):
        if plan.restrict_totals:
            return
        valid = set()
        for p in q.selects:
            if isinstance(p.unalias(), exp.Count):
                valid.add(_positive(p.unalias()))
            elif p.unalias() == exp.Sum(this=event.principal):
                valid.add(p.unalias().neq(0))
        if not set(_conjuncts(clause.this)) <= valid:
            return
        q.set("having", None)
    for c in invalid:
        c.replace(user.copy())
    return (
        "名单命中与持有人去重均按已匹配的本方账户用户判断，实际有流水的组不因金额合计为零而丢失。"
    )


def _listing_scope(q, entries, plan):
    """未命中的持有人仍参与分组。仅将明确的名单删除条件移回可空侧连接。"""
    if (
        len(entries) != 3
        or {e.role for e in entries} != {"owner", "event", "listing"}
        or not q.args.get("group")
    ):
        return
    owner = next(e for e in entries if e.role == "owner")
    event = next(e for e in entries if e.role == "event")
    listing = next(e for e in entries if e.role == "listing")
    join = listing.table.parent
    if (
        not isinstance(join, exp.Join)
        or join.side != "LEFT"
        or join.method
        or not join.args.get("on")
    ):
        return
    user = owner.col(_holder(owner.fields))
    target = listing.field(r"(?:拉黑|名单)对象(?:ID|编号)?")
    links = set(_conjuncts(join.args["on"]))
    tests = _outer_predicates(q)
    if not any(t in links for t in _linked(user, target)) or listing.enum("用户") not in links:
        return
    if any(
        t != listing.active and any(c.table == listing.alias for c in t.find_all(exp.Column))
        for t in tests
    ):
        return
    if any(
        t not in set(_linked(user, target)) | {listing.enum("用户"), listing.active} for t in links
    ):
        return
    changes = []
    if listing.active in tests and "listing" in plan.active_roles:
        if listing.active not in links:
            join.set("on", exp.and_(join.args["on"], listing.active))
        tests = [p for p in tests if p != listing.active]
        q.set("where", exp.Where(this=exp.and_(*tests)) if tests else None)
        changes.append("名单的未删除条件放入左连接，保留未命中的交易。")
    if plan.holder_flag and not plan.restrict_totals and q.args.get("having"):
        allowed = {_positive(exp.Sum(this=event.principal)), exp.Sum(this=event.principal).neq(0)}
        allowed.update(
            _positive(p.unalias()) for p in q.selects if isinstance(p.unalias(), exp.Count)
        )
        if set(_conjuncts(q.args["having"].this)) <= allowed:
            q.set("having", None)
            changes.append("去掉未要求的分组金额限制。")
    if note := _event_currency(q, entries):
        changes.append(note)
    return "".join(changes)


def _event_currency(q, entries):
    """币种同名不等于币种相同。只替换分组及其直接投影、排序。"""
    if (
        len(entries) < 2
        or not q.args.get("group")
        or not _plain(q, {"joins", "group", "order", "where"})
    ):
        return
    events = [e for e in entries if e.role == "event"]
    accounts = [e for e in entries if e.role == "owner"]
    if len(events) != 1 or len(accounts) != 1:
        return
    event, owner = events[0], accounts[0]
    if not any(
        j.args.get("on") in _linked(event.account, owner.account) and not j.side
        for j in q.args.get("joins", ())
    ):
        return
    if not any(
        event.count(p.unalias()) or p.unalias() == exp.Sum(this=event.principal) for p in q.selects
    ):
        return
    if owner.unit not in q.args["group"].expressions or event.unit in q.args["group"].expressions:
        return
    cols = [p.unalias() for p in q.selects if p.unalias() == owner.unit]
    if len(cols) != 1:
        return
    cols[0].replace(event.unit)
    for clause in ("group", "order"):
        if q.args.get(clause):
            for field in list(q.args[clause].find_all(exp.Column)):
                if field == owner.unit:
                    field.replace(event.unit)
    return "以交易本身的币种作为分组、投影和排序维度，不使用开户币种。"


def _owner_links(q, event, owner):
    """两张表必须已经由同类型资金账号相连，不能靠同名列猜测匹配关系。"""
    joins = q.args.get("joins", ())
    if len(joins) != 1 or joins[0].method or not joins[0].args.get("on"):
        return False
    if not event.fields[event.account.name].get("column_type") or event.fields[
        event.account.name
    ].get("column_type") != owner.fields[owner.account.name].get("column_type"):
        return False
    predicates = list(_conjuncts(joins[0].args["on"]))
    return any(link in predicates for link in _linked(event.account, owner.account))


def _preserve_accounts(q, event, owner, plan):
    """右侧专属列错误挂到了账户上时，只在条件计数内部校正归属。
    保留左侧账户的要求同时约束 ON 和 WHERE，必须一并处理。
    """
    if (
        not _owner_links(q, event, owner)
        or not _plain(q, {"joins", "group", "where", "order"})
        or not q.args.get("group")
        or q.args["group"].expressions != [owner.account]
        or q.find(exp.Subquery, exp.Window, exp.Exists)
    ):
        return
    join = event.table.parent
    if not isinstance(join, exp.Join) or join.side != "LEFT":
        return
    status, kind = event.enum("成功"), event.enum(plan.kind)
    allowed = {status, kind, event.active}
    on = list(_conjuncts(join.args["on"]))
    tests = _outer_predicates(q)
    if (
        set(on) - allowed - set(_linked(owner.account, event.account))
        or set(tests) - allowed - {owner.active}
        or owner.active not in tests
        or event.active not in tests + on
    ):
        return
    missing = []
    for p in q.selects:
        if p.unalias() == owner.account:
            continue
        agg = p.unalias()
        if not isinstance(agg, exp.Count) or agg.expressions:
            return
        # COUNT(*) 在无匹配时产生 1；非空常量也只能出现在有明确交易条件的分支。
        case = agg.this
        if (
            isinstance(case, exp.Column)
            and case.table == event.alias
            and event.count(agg)
            and {status, kind} <= set(tests + on)
        ):
            continue
        if isinstance(case, exp.Distinct) and len(case.expressions) == 1:
            case = case.expressions[0]
        if (
            not isinstance(case, exp.Case)
            or case.this
            or len(case.args["ifs"]) != 1
            or case.args.get("default") not in (None, exp.Null())
        ):
            return
        field_names = {status.this.name, kind.this.name, _field(event.fields, r"(?:交易)?对方账号")}
        for col in case.find_all(exp.Column):
            if (
                col.table == owner.alias
                and col.name not in owner.fields
                and col.name in field_names
            ):
                missing.append(col)
            elif col.table != event.alias or col.name not in event.fields:
                return
        probe = case.args["ifs"][0].this.copy()
        for col in probe.find_all(exp.Column):
            col.set("table", exp.to_identifier(event.alias))
        if not {status, kind} <= set(_conjuncts(probe)) | set(tests) | set(on):
            return
    move = [t for t in tests if t in allowed]
    if not move and not missing:
        return
    for col in missing:
        col.set("table", exp.to_identifier(event.alias))
    join.set("on", exp.and_(*dict.fromkeys(on + move)))
    q.set("where", exp.Where(this=owner.active))
    return "条件计数使用流水侧字段。匹配限制留在左连接中，无符合条件流水的资金账户仍显示为零。"


def _paired_dimension(q, event, owner, plan):
    """区分付款、收款两条指向同一账户表的边，不复用错误角色。"""
    if (
        not _plain(q, {"joins", "group", "order", "where"})
        or not q.args.get("group")
        or len(q.args.get("joins", ())) != 1
        or q.find(exp.Subquery, exp.Exists, exp.Window)
        or q.args["from_"].this is not event.table
        or not {"owner", "event"} <= set(plan.active_roles)
    ):
        return
    join = q.args["joins"][0]
    if join.method or join.side or join.kind not in ("", "INNER") or not join.args.get("on"):
        return
    peer = event.field(r"(?:交易)?对方账号")
    pattern = {"risk": r"(?:风险|风控)等级", "channel": "开户渠道", "type": "账户类型"}[
        plan.paired_attribute
    ]
    attr = owner.field(pattern)
    if (
        attr.name in event.fields
        or not owner.fields[owner.account.name].get("column_type")
        or any(
            event.fields[k.name].get("column_type")
            != owner.fields[owner.account.name].get("column_type")
            for k in (event.account, peer)
        )
    ):
        return
    existing = set(_conjuncts(join.args["on"])) | set(_outer_predicates(q))
    required = {event.active, owner.active, event.enum("成功"), event.enum("转账支出")}
    edges = existing - required
    if not required <= existing or len(edges) != 1:
        return
    present = next(iter(edges))
    if present in _linked(peer, owner.account):
        missing = event.account
    elif present in _linked(event.account, owner.account):
        missing = peer
    else:
        return

    # 现有账户列必须已绑定到问题中相同方向的一侧。另一侧投影为流水表缺失字段。
    other = exp.column(attr.name, table=event.alias)
    roles = [other, attr] if missing == event.account else [attr, other]
    if plan.receiver_first:
        roles.reverse()
    if [p.unalias() for p in q.selects if p.unalias() in roles] != roles:
        return
    if any(c == other and c.parent not in q.selects for c in q.find_all(exp.Column)):
        return
    alias = "payer_account" if missing == event.account else "recipient_account"
    if alias in {owner.alias.lower(), event.alias.lower()}:
        return
    second = _Source(
        exp.alias_(exp.to_table(owner.table.name), alias, table=True), owner.fields, "owner"
    )
    dimensions = {}
    for p in q.selects:
        term = p.unalias()
        if isinstance(term, exp.AggFunc):
            if any(c.table != event.alias for c in term.find_all(exp.Column)):
                return
            continue
        if term not in (*roles, event.unit) or not p.alias_or_name or p.alias_or_name in dimensions:
            return
        dimensions[p.alias_or_name] = second.col(attr.name) if term == other else term
    keys = q.args["group"].expressions
    if len(keys) != len(dimensions) or set(keys) != {exp.column(name) for name in dimensions}:
        return
    if q.args.get("order") and any(t.this not in keys for t in q.args["order"].expressions):
        return
    for p in q.selects:
        if p.unalias() == other:
            p.unalias().replace(second.col(attr.name))
    q.join(
        second.table,
        on=exp.and_(missing.eq(second.account), second.active),
        join_type="INNER",
        copy=False,
    )
    for section in ("group", "order"):
        if block := q.args.get(section):
            for c in list(block.find_all(exp.Column)):
                c.replace(dimensions[c.name].copy())
    return (
        "用流水的本方、对方账号分别匹配两侧账户。按各自账户属性和流水维度分组，避免误用另一侧字段。"
    )


def _absent_status(q, sources, event, owner, plan):
    """主体在全历史中不得出现某种状态，不能到汇总后才按任意一笔判定。"""
    if (
        not _owner_links(q, event, owner)
        or q.args["joins"][0].side
        or not _plain(q, {"joins", "group", "where", "order", "having"})
        or not q.args.get("group")
        or not q.args.get("having")
        or len(sources) != 3
    ):
        return
    tests = _outer_predicates(q)
    condition = event.enum(plan.absent_status)
    opposite = condition.this.neq(condition.expression)
    if (
        owner.active not in tests
        or event.active not in tests
        or set(tests) - {owner.active, event.active, opposite}
        or q.args["joins"][0].args["on"] not in _linked(event.account, owner.account)
    ):
        return
    qualifications = list(_conjuncts(q.args["having"].this))
    excluded = [t for t in qualifications if isinstance(t, exp.Not) and isinstance(t.this, exp.In)]
    if len(excluded) != 1 or excluded[0].this.this not in (owner.account, event.account):
        return
    query = excluded[0].this.args.get("query")
    if not isinstance(query, exp.Subquery) or not isinstance(query.this, exp.Select):
        return
    sub = query.this
    inner = _direct(sub, sources)
    if (
        len(inner) != 1
        or inner[0].table.name != event.table.name
        or not _plain(sub, {"where", "distinct"})
    ):
        return
    historical = inner[0]
    if (
        historical.alias.lower() in (event.alias.lower(), owner.alias.lower())
        or sub.selects != [historical.account]
        or set(_outer_predicates(sub)) != {historical.active, historical.enum(plan.absent_status)}
        or event.fields[event.account.name].get("is_nullable") is not False
    ):
        return
    # 原子查询限定全历史，仅补账号关联。保留其他真实的分组阈值。
    sub.where(historical.account.eq(owner.account), copy=False)
    sub.set("expressions", [exp.Literal.number(1)])
    sub.set("distinct", None)
    negative = exp.Not(this=exp.Exists(this=sub.copy()))
    q.set("where", exp.Where(this=exp.and_(*(p for p in tests if p != opposite), negative)))
    remaining = [p for p in qualifications if p not in (opposite, excluded[0])]
    q.set("having", exp.Having(this=exp.and_(*remaining)) if remaining else None)
    return f"按账号先排除出现过{plan.absent_status}流水的主体，再按要求的维度统计全部状态，不在 HAVING 读取组内单笔。"


def _detail_kind(q, event, kind):
    """只有单表逐笔查询能补这一筛选。已有类型限制或类型列参与排序时不猜。"""
    if (
        not _plain(q, {"where", "order", "limit"})
        or not all(isinstance(p.unalias(), exp.Column) for p in q.selects)
        or not any(p.unalias().name == _key(event.fields) for p in q.selects)
    ):
        return
    condition = event.enum(kind)
    if any(c.name.lower() == condition.this.name.lower() for c in q.find_all(exp.Column)):
        return
    q.where(condition, copy=False)
    return f"按清单限定的{kind}类型筛选流水，交易状态仍不限。"


def _repair(q, sources, plan):
    if plan.prior_measure and len(sources) == 1 and sources[0].role == "event":
        if note := _adjacent(q, sources[0], plan):
            return [note]
    if (
        plan.fee_ordinal
        and len(sources) == 1
        and sources[0].role == "event"
        and (q.ctes or isinstance(q.args["from_"].this, exp.Subquery))
    ):
        if note := _duplicate_fee_filter(q, sources[0], plan):
            return [note]
        if note := _grouped_ordinal(q, sources[0], plan):
            return [note]
        return []
    if q.ctes:
        return []
    entries = _direct(q, sources)
    if not entries or not any(s.role == "event" for s in entries):
        return []
    notes = []
    # 先按原查询范围补齐有效性。后续调整若需要删除原过滤，必须逐条识别。
    if note := _active_roles(q, sources, plan):
        notes.append(note)
    note = None
    if len(sources) == 1 and entries[0].role == "event":
        event = entries[0]
        if (
            plan.channel_code
            and not q.find(exp.Subquery)
            and (channel := _channel_code(q, event, plan))
        ):
            notes.append(channel)
        if plan.detail_kind and not q.find(exp.Subquery, exp.Window, exp.AggFunc):
            note = _detail_kind(q, event, plan.detail_kind)
        elif plan.rank_limit:
            note = _lift_rank(q, event, plan.rank_limit)
        elif plan.fee_ordinal:
            note = _ordinal(q, event, plan)
        elif (
            _plain(q, {"where", "group", "order", "having"})
            and q.args.get("group")
            and not q.find(exp.Window, exp.Subquery)
        ):
            if plan.principal_types:
                note = _principal_share(q, event, plan.principal_types)
            elif plan.fee_extremum:
                note = _extremum(q, event, plan)
            elif plan.ratio_basis:
                note = _ratio(q, event, plan)
    elif (
        plan.explicit_count_share
        and len(entries) == len(sources) == 2
        and {e.role for e in entries} == {"owner", "event"}
        and _plain(q, {"joins", "where", "group", "order"})
        and q.args.get("group")
        and not q.find(exp.Window, exp.Subquery)
        and len(q.args.get("joins") or []) == 1
    ):
        event, owner = sorted(entries, key=lambda e: e.role)
        join = q.args["joins"][0]
        # 不把外连接补出来的空行算作交易，也不能删去被排序引用的分子。
        if (
            not join.side
            and join.kind in ("", "INNER")
            and not join.method
            and join.args.get("on") in _linked(event.account, owner.account)
        ):
            note = _ratio(q, event, plan)
    elif (
        (plan.absent_status or plan.keep_accounts or plan.paired_attribute)
        and len(entries) == 2
        and {e.role for e in entries} == {"owner", "event"}
    ):
        event, owner = sorted(entries, key=lambda e: e.role)
        if plan.absent_status:
            note = _absent_status(q, sources, event, owner, plan)
        elif plan.keep_accounts:
            note = _preserve_accounts(q, event, owner, plan)
        else:
            note = _paired_dimension(q, event, owner, plan)
    elif plan.comparison:
        note = _previous(q, sources, plan)
    elif (
        plan.excluded_success
        and len(entries) == 2
        and {e.role for e in entries} == {"owner", "event"}
    ):
        event, owner = sorted(entries, key=lambda e: e.role)
        note = _exclusion(q, event, owner, plan)
    elif plan.paired_channels:
        note = _same_channel(q, entries)
    elif plan.holder_flag or plan.since_listing:
        if plan.holder_flag and len(entries) == 2:
            note = _fix_holder(q, entries, plan)
        else:
            note = _listing_scope(q, entries, plan)
    if note:
        notes.append(note)
    # 单独缺少删除条件时，只兜底多角色内连接或单一流水。
    # 子查询、外连接和限行还可能需要修复主从粒度，交由后续完整规则处理。
    elif (
        len(sources) != 1
        and not (plan.holder_flag or plan.since_listing)
        and (
            len(entries) != len(sources)
            or q.find(exp.Subquery, exp.Exists, exp.Limit)
            or any(j.side for j in q.args.get("joins", ()))
            or len({s.role for s in entries}) == len(entries)
        )
    ):
        return []
    return notes


def repair_transaction(
    sql: str, question: str, dialect: str, schema_info: dict
) -> tuple[str, list[str]]:
    """无充分证据或原语义已满足时不动 SQL，由调用方继续执行其他校验。"""
    if not sql or not schema_info or dialect not in {"mysql", "sqlite"}:
        return sql, []
    plan = transaction_check(question)
    if not plan.active:
        return sql, []
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            return sql, []
        q = statements[0]
        if (
            not q.args.get("from_")
            or (q.ctes and not (plan.fee_ordinal or plan.prior_measure))
            or q.find(exp.Hint, exp.SetOperation, exp.Or, exp.Lock, exp.Into)
            or any(
                node.comments
                or isinstance(node, exp.Identifier)
                and (node.quoted or not _NAME.fullmatch(node.name))
                or isinstance(node, exp.Column)
                and (node.db or node.catalog)
                for node in q.walk()
            )
        ):
            return sql, []
        sources = _sources(q, schema_info, dialect)
        if not sources or any(
            any(v for key, v in g.args.items() if key != "expressions")
            for g in q.find_all(exp.Group)
        ):
            return sql, []
        names = {t.name.lower() for t in q.find_all(exp.Table)}
        notes = _repair(q, sources, plan)
        if not notes or names != {t.name.lower() for t in q.find_all(exp.Table)}:
            return sql, []
        rendered = q.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        reparsed = parse(rendered, read=dialect)
        if (
            len(reparsed) == 1
            and isinstance(reparsed[0], exp.Select)
            and reparsed[0].sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE) == rendered
            and not validate_column_bindings(rendered, schema_info, dialect)
        ):
            return rendered, notes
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
        pass
    return sql, []
