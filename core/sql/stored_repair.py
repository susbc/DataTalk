"""只在同一已知来源、明确的数量合计和单层分组中校正预统计指标。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse

from ..chain.stored_counts import stored_totals
from .business_conditions import _conjuncts
from .join_repair import _catalog, _NAME, _same_namespace, _SIMPLE
from .series_repair import _plain


def repair_stored(sql, dialect, schema, question):
    """没有行为明细或额外来源时才处理。原有日期和行过滤条件不会被删除。"""
    if not schema or not sql:
        return None
    totals = stored_totals(question, schema.get("columns") or ())
    if not totals:
        return None
    statements = parse(sql, read=dialect)
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return None
    query = statements[0]
    group = query.args.get("group")
    if (
        not _plain(query, {"group", "where", "order"})
        or not group
        or not query.args.get("from_")
        or any(v for k, v in group.args.items() if k != "expressions")
        or not all(isinstance(c, exp.Column) for c in group.expressions)
        or any(
            not isinstance(n, (*_SIMPLE, exp.Sub))
            or n.comments
            or isinstance(n, exp.Identifier)
            and (n.quoted or not _NAME.fullmatch(n.name))
            for n in query.walk()
        )
    ):
        return None
    table = query.args["from_"].this
    if (
        not isinstance(table, exp.Table)
        or table.db
        or table.catalog
        or table.alias_column_names
        or len(list(query.find_all(exp.Table))) != 1
        or query.find(exp.Distinct, exp.Join)
    ):
        return None
    names, catalog = _catalog(schema)
    owner = table.name.lower()
    fields = catalog.get(owner)
    if (
        not fields
        or any(t.lower() != owner for t, _ in totals)
        or not _same_namespace([schema, names[owner], *fields.values()])
    ):
        return None

    # 模型有时仅在 SELECT 和 GROUP BY 使用了未声明的别名。需逐列证明唯一来源。
    order = query.args.get("order")
    if order and any(not isinstance(term.this, exp.Column) for term in order.expressions):
        # 避免投影已改为 SUM 而排序仍按原 COUNT 取值。
        return None
    aliases = [p.alias.lower() for p in query.selects if p.alias]
    cols = [
        c
        for c in query.find_all(exp.Column)
        if not (
            isinstance(c.parent, exp.Ordered)
            and not c.table
            and c.name.lower() not in fields
            and aliases.count(c.name.lower()) == 1
        )
    ]
    if any(c.db or c.catalog or c.name.lower() not in fields for c in cols):
        return None
    foreign = {c.table for c in cols if c.table and c.table != table.alias_or_name}
    notes = []
    if foreign:
        if (
            table.alias
            or len(foreign) != 1
            or next(iter(foreign)).lower() in names
            or any(c.table in foreign for c in cols if c.find_ancestor(exp.Where))
            or any(c.table not in foreign for c in cols if not c.find_ancestor(exp.Where))
        ):
            return None
        for c in cols:
            if c.table in foreign:
                c.set("table", table.this.copy())
        notes.append(f"已核对全部列的归属，将未声明的别名统一到唯一来源 {table.name}。")
    if not all(c in [p.unalias() for p in query.selects] for c in group.expressions):
        return None

    where = query.args.get("where")
    tests = list(_conjuncts(where.this)) if where else []
    if any(
        not isinstance(t, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE))
        or not isinstance(t.this, exp.Column)
        or not isinstance(t.expression, exp.Literal)
        for t in tests
    ):
        return None
    for (_, name), metric in totals.items():
        aggregates = [
            item.unalias()
            for item in query.selects
            if isinstance(item.unalias(), (exp.Sum, exp.Count))
            and isinstance(item.unalias().this, exp.Column)
            and item.unalias().this.name == name
        ]
        if len(aggregates) != 1 or aggregates[0].expressions:
            return None
        agg = aggregates[0]
        column = agg.this
        if isinstance(agg, exp.Count):
            if re.search(
                r"人数|多少人|记录数|非空|有值|行数|个数|(?:实体|主体|用户|客户|会员|账户|账号)数",
                question,
            ):
                return None
            agg.replace(exp.Sum(this=column.copy()))
            notes.append(f"已按组累加 {name} 中的{metric.label}数，避免只统计非空行数。")
        if not metric.positive:
            continue
        existing = [t for t in tests if t.this.name == name]
        if existing:
            if not all(
                t.expression.is_int
                and (
                    isinstance(t, exp.GT)
                    and int(t.expression.this) >= 0
                    or isinstance(t, (exp.GTE, exp.EQ))
                    and int(t.expression.this) >= 1
                )
                for t in existing
            ):
                return None
        else:
            query = query.where(
                exp.GT(this=column.copy(), expression=exp.Literal.number(0)), copy=False
            )
            notes.append(f"按明确的人群条件筛选 {name} > 0。")
    if notes:
        candidate = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse(candidate, read=dialect) == [query]:
            return candidate, notes
    return None
