"""分层统计只改写可由单表投影、用户口径和元数据共同确认的表达式。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from ..chain.layer_plan import layer_plan
from ..chain.semantic_terms import semantic_text
from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .join_repair import _SCOPE, _catalog
from .metric_repair import _distinct_arg
from .series_repair import _label, _plain


def _gap(q, cols, text):
    # 窗口值在 WHERE 后产生。投影与阈值必须用相同差值表达式。
    where, group = q.args.get("where"), q.args.get("group")
    if (
        len(q.selects) != 3
        or not _plain(q, {"where", "group"})
        or not where
        or not isinstance(where.this, exp.LTE)
    ):
        return None
    dim, key, measure = q.selects
    gap = measure.unalias()
    limit = where.this.expression
    numbers = re.findall(r"(?:不超过|至多|小于等于)(\d+)(?![.\d])", text)
    if (
        not isinstance(dim, exp.Column)
        or not isinstance(key, exp.Column)
        or not _unique_key(cols, key.name)
        or not measure.alias
        or measure.alias.lower() in cols
        or not isinstance(gap, exp.Sub)
        or not isinstance(gap.expression, exp.Column)
        or where.this.this.unnest() != gap
        or not isinstance(limit, exp.Literal)
        or not limit.is_int
        or numbers != [limit.name]
    ):
        return None
    window = gap.this.unnest()
    if (
        not isinstance(window, exp.Window)
        or not isinstance(window.this, exp.Max)
        or window.this.this != gap.expression
        or window.args.get("partition_by") != [dim]
        or window.args.get("order")
        or window.args.get("spec")
        or group
        and group.expressions != [dim, key, exp.column(measure.alias)]
    ):
        return None
    q.set("group", None)
    q.set("where", None)
    outer = exp.select(*(exp.column(p.output_name) for p in q.selects)).from_(q.subquery("scored"))
    outer.where(exp.LTE(this=exp.column(measure.alias), expression=limit.copy()), copy=False)
    return outer, "先计算每行与所在组最高值的差距，再在外层筛选差值，保留最高值所在行。"


def _peak(q, cols, text):
    group, order = q.args.get("group"), q.args.get("order")
    if (
        len(q.selects) != 3
        or not group
        or not order
        or len(order.expressions) != 2
        or not _plain(q, {"where", "group", "order"})
        or q.find(exp.Window)
    ):
        return None
    dim, category, metric = q.selects
    total = metric.unalias()
    first, second = order.expressions
    if (
        not isinstance(dim, exp.Column)
        or not isinstance(category, exp.Column)
        or group.expressions != [dim, category]
        or not metric.alias
        or metric.alias.lower() in cols
        or not isinstance(total, exp.Sum)
        or not isinstance(total.this, exp.Column)
        or first.this != dim
        or not second.args.get("desc")
        or second.this != exp.column(metric.alias)
        or "layer_rank" in cols
        or metric.alias.lower() == "layer_rank"
    ):
        return None
    partition, candidate, value = (_label(cols[c.name]) for c in (dim, category, total.this))
    # 问句省略 ID 后缀时，仍须能在本表唯一定位这个维度，不能与另一展示字段混用。
    if partition not in text and partition.upper().endswith("ID"):
        stem = partition[:-2].strip()
        if len(stem) >= 2 and sum(_label(c).startswith(stem) for c in cols.values()) == 1:
            partition = stem
    if (
        not all((partition, candidate, value))
        or candidate not in text
        or not re.search(r"每[个种类]?[^，。；,;]{0,4}" + re.escape(partition), text)
        or not re.search(re.escape(value) + r"(?:合计|总额|总和)(?:值)?(?:最大|最高|第一)", text)
        or re.search(r"各列|前[一二三四五六七八九十0-9]|倒数|最低|最少|并列时取", text)
    ):
        return None
    if where := q.args.get("where"):
        if not all(
            isinstance(t, exp.EQ)
            and isinstance(t.this, exp.Column)
            and isinstance(t.expression, exp.Literal)
            for t in _conjuncts(where.this)
        ):
            return None
    q.set("order", None)
    names = [p.output_name for p in q.selects]
    term = second.copy()
    term.set("this", total.copy())
    rank = exp.Window(
        this=exp.DenseRank(),
        over="OVER",
        partition_by=[dim.copy()],
        order=exp.Order(expressions=[term]),
    )
    q.append("expressions", rank.as_("layer_rank"))
    outer = exp.select(*(exp.column(n) for n in names)).from_(q.subquery("ranked"))
    outer.where(exp.column("layer_rank").eq(1), copy=False)
    order.expressions[0].set("this", exp.column(dim.name))
    outer.set("order", order)
    return outer, "按分组后的合计值在各组内降序排名，外层只取第一名及其全部并列项。"


def _repeated(q, cols, text):
    if (
        not _plain(q, {"where"})
        or not q.args.get("where")
        or not all(isinstance(c, exp.Column) for c in q.selects)
        or re.search(r"不同指标|分别|逐笔|逐条|不要|允许重复|保留所有|只要第一|任选", text)
    ):
        return None
    # 要求问句明确指定可识别的展示键，所有数值列都来自已有指标。
    labels = [_label(cols[c.name]) for c in q.selects]
    dims = [label for label in labels if label.endswith(("ID", "编号", "编码", "日期", "日"))]
    if (
        not dims
        or not all(labels)
        or len(dims) == len(labels)
        or not all(label in text for label in dims)
        or not all(label in dims or re.search(r"额|数|率|金额", label) for label in labels)
        or not all(
            isinstance(t, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE))
            and all(c in q.selects for c in t.find_all(exp.Column))
            for t in _conjuncts(q.args["where"].this)
        )
    ):
        return None
    q.set("distinct", exp.Distinct())
    return q, "按要求对展示的完整指标行去重，避免重复展示同一组已汇总值。"


def _qualified(q, catalog, text):
    """外层对内层分组中漏聚合的金额直接求和时，按同一主体先求小计。"""
    ctes = q.ctes
    if (
        len(ctes) != 1
        or q.args["with_"].args.get("recursive")
        or ctes[0].alias_column_names
        or not _plain(q, {"with_", "group", "order"})
        or not q.args.get("group")
        or len(q.selects) != 3
        or not q.args.get("from_")
    ):
        return None
    inner = ctes[0].this
    source = q.args["from_"].this
    if (
        not isinstance(inner, exp.Select)
        or not _plain(inner, {"group", "having"})
        or len(inner.selects) != 3
        or not all(isinstance(p, exp.Column) for p in inner.selects)
        or not inner.args.get("from_")
        or not inner.args.get("having")
        or not inner.args.get("group")
        or not isinstance(source, exp.Table)
        or source.name != ctes[0].alias
    ):
        return None
    table = inner.args["from_"].this
    if not all(
        isinstance(t, exp.Table)
        and isinstance(t.this, exp.Identifier)
        and not t.db
        and not t.catalog
        and not t.alias_column_names
        for t in (table, source)
    ):
        return None
    fields = catalog.get(table.name.lower())
    if (
        not fields
        or table.name.lower() == source.name.lower()
        or any(_SCOPE.search(k) or c.get("type_discriminator") for k, c in fields.items())
        or any(
            c.db or c.catalog or c.name not in fields or c.table not in ("", table.alias_or_name)
            for c in inner.find_all(exp.Column)
        )
    ):
        return None
    dim, entity, metric = inner.selects
    out, key, amount = [p.unalias() for p in q.selects]
    if (
        not isinstance(amount, exp.Sum)
        or amount.expressions
        or not all(
            isinstance(c, exp.Column)
            and not c.db
            and not c.catalog
            and c.table in ("", source.alias_or_name)
            and c.name == expected.name
            for c, expected in ((out, dim), (_distinct_arg(key), entity), (amount.this, metric))
        )
        or q.args["group"].expressions != [out]
        or inner.args["group"].expressions != [dim, entity]
        or any(
            v for obj in (q, inner) for k, v in obj.args["group"].args.items() if k != "expressions"
        )
        or len({dim.name, entity.name, metric.name}) != 3
        or q.args.get("order")
        and any(o.this != out for o in q.args["order"].expressions)
    ):
        return None
    test = inner.args["having"].this
    if (
        not isinstance(test, exp.GTE)
        or not isinstance(test.this, exp.Count)
        or not isinstance(test.this.this, exp.Column)
        or test.this.expressions
        or not isinstance(test.expression, exp.Literal)
        or not test.expression.is_int
    ):
        return None
    title, person, measure, record = (
        _label(fields[c.name]).split("=")[0] for c in (dim, entity, metric, test.this.this)
    )

    def stem(s):
        return re.sub(r"(?:ID|编号|编码|号)$", "", s, flags=re.I)

    threshold = test.expression.name
    if threshold == "2":
        threshold = "[2两二]"
    if (
        not all((stem(title), stem(person), measure, stem(record)))
        or not re.search(
            r"同一"
            + re.escape(stem(title))
            + r"(?:中|内)至少(?:有)?"
            + threshold
            + r"[笔条次]"
            + re.escape(stem(record)),
            text,
        )
        or not (
            stem(person) in text
            or stem(person) in ("用户", "客户")
            and re.search(r"买家|购买者", text)
        )
        or measure not in text
        or not re.match(
            r"^(?:decimal|numeric|(?:big|small)?int|double|real|float)\b",
            fields[metric.name].get("column_type") or "",
            re.I,
        )
        or re.search(r"只算|最后一|首笔|均值|不同金额|不含|排除|去重金额", text)
    ):
        return None
    metric.replace(exp.Sum(this=metric.copy()).as_(metric.name))
    return q, "先汇总每个入选主体在组内的全部金额，再按统计维度合计，避免分组时只取一条明细。"


def repair_layer(sql, dialect, schema, question):
    plan = layer_plan(question)
    if not plan.guidance() or dialect not in {"hive", "sqlite", "mysql"} or not sql or not schema:
        return None
    try:
        stmts = parse(sql, read=dialect)
        if len(stmts) != 1 or not isinstance(stmts[0], exp.Select):
            return None
        q = stmts[0]
        if (
            not q.args.get("from_")
            or q.find(exp.Subquery, exp.Join, exp.Hint, exp.Or, exp.Exists)
            or any(n.comments or isinstance(n, exp.Identifier) and n.quoted for n in q.walk())
            or len({p.output_name.lower() for p in q.selects}) != len(q.selects)
        ):
            return None
        _, catalog = _catalog(schema)
        if plan.qualified_entities:
            result = _qualified(q, catalog, semantic_text(question))
        else:
            table = q.args["from_"].this
            if (
                not isinstance(table, exp.Table)
                or not isinstance(table.this, exp.Identifier)
                or table.db
                or table.catalog
                or table.alias_column_names
            ):
                return None
            cols = catalog.get(table.name.lower())
            aliases = {p.alias for p in q.selects if p.alias}
            if (
                not cols
                or any(_SCOPE.search(k) or c.get("type_discriminator") for k, c in cols.items())
                or any(
                    c.db
                    or c.catalog
                    or c.table not in ("", table.alias_or_name)
                    or c.name not in cols
                    and not (
                        not c.table
                        and c.name in aliases
                        and isinstance(c.parent, (exp.Group, exp.Ordered))
                    )
                    for c in q.find_all(exp.Column)
                )
            ):
                return None
            if group := q.args.get("group"):
                if any(v for k, v in group.args.items() if k != "expressions"):
                    return None
            method = (
                _gap
                if plan.peak_gap
                else _peak
                if plan.top_totals
                else _repeated
                if plan.repeated_metrics
                else None
            )
            if not method:
                return None
            result = method(q, cols, semantic_text(question))
        if result:
            candidate, note = result
            rendered = candidate.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse(rendered, read=dialect) == [candidate]:
                return rendered, [note]
    except (SqlglotError, ValueError, TypeError, AttributeError, KeyError):
        pass
    return None
