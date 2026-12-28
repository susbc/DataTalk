"""按明确的小数要求校正除法。逐笔比值和合计比值分开核对。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse

from ..chain.metric_plan import metric_plan
from ..chain.output_plan import output_plan
from .business_conditions import _conjuncts
from .join_repair import _catalog


def _row_ratio(query, schema):
    """分母已限定为正，且同一明细行的投影及阈值比较使用相同的两个数值列。"""
    where = query.args.get("where")
    if not where or query.find(exp.Group, exp.Or, exp.AggFunc, exp.Distinct):
        return
    refs = list(query.find_all(exp.Table))
    if not refs or any(t.db or t.catalog or t.alias_column_names for t in refs):
        return
    projections = [s.unalias() for s in query.selects if isinstance(s.unalias(), exp.Div)]
    if len(projections) != 1:
        return
    ratio = projections[0]
    left, right = ratio.this, ratio.expression
    if not all(
        isinstance(c, exp.Column) and c.table and not c.db and not c.catalog for c in (left, right)
    ):
        return
    if left.table != right.table or left.name.lower() == right.name.lower():
        return
    owners = [t for t in refs if t.alias_or_name == left.table]
    if len(owners) != 1:
        return
    _, catalog = _catalog(schema)
    columns = catalog.get(owners[0].name.lower(), {})
    for col in (left, right):
        dtype = columns.get(col.name.lower(), {}).get("column_type") or ""
        if not re.match(
            r"^(?:(?:tiny|small|medium|big)?int(?:eger)?|decimal|numeric)\b", dtype, re.I
        ):
            return
    conditions = list(_conjuncts(where.this))
    if exp.GT(this=right.copy(), expression=exp.Literal.number(0)) not in conditions:
        return
    occurrences = list(query.find_all(exp.Div))
    if any(d != ratio or d.find_ancestor(exp.Join) for d in occurrences):
        return
    for d in occurrences:
        d.set("this", exp.Mul(this=exp.Literal.number("1.0"), expression=d.this.copy()))
    return "对相同的逐笔比值统一使用小数除法，使阈值、返回值和排序采用同一口径。"


def repair_ratio(sql, dialect, schema, question):
    if not schema or not sql or "/" not in sql:
        return None
    row_rate = output_plan(question).per_row_rate
    if not row_rate and not metric_plan(question).decimal_ratio:
        return None
    statements = parse(sql, read=dialect)
    if len(statements) != 1 or not isinstance(query := statements[0], exp.Select):
        return None
    if (
        not query.args.get("from_")
        or not isinstance(table := query.args["from_"].this, exp.Table)
        or table.db
        or table.catalog
        or table.alias_column_names
        or any(n.comments for n in query.walk())
        or query.find(exp.Subquery, exp.Window, exp.CTE, exp.Hint, exp.Having)
        or len(list(query.find_all(exp.Select))) != 1
    ):
        return None
    if row_rate:
        if note := _row_ratio(query, schema):
            candidate = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse(candidate, read=dialect) == [query]:
                return candidate, [note]
        return None
    if query.find(exp.Join):
        return None
    divisions = list(query.find_all(exp.Div))
    if len(divisions) != 1 or divisions[0] not in [x.unalias() for x in query.selects]:
        return None
    ratio = divisions[0]
    left, right = ratio.this, ratio.expression
    if isinstance(right, exp.Nullif) and right.expression == exp.Literal.number(0):
        right = right.this
    _, catalog = _catalog(schema)
    columns = catalog.get(table.name.lower(), {})
    for agg in (left, right):
        if not (isinstance(agg, exp.Sum) and isinstance(agg.this, exp.Column)):
            return None
        col = agg.this
        dtype = columns.get(col.name.lower(), {}).get("column_type") or ""
        if (
            col.db
            or col.catalog
            or col.table
            and col.table != table.alias_or_name
            or not re.match(
                r"^(?:(?:tiny|small|medium|big)?int(?:eger)?|decimal|numeric)\b", dtype, re.I
            )
        ):
            return None
    if left.this.name.lower() == right.this.name.lower():
        return None
    ratio.set("this", exp.Mul(this=exp.Literal.number("1.0"), expression=left.copy()))
    candidate = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
    if parse(candidate, read=dialect) == [query]:
        return candidate, ["先将分子合计转为小数再相除，避免整数除法截断比率。"]
    return None
