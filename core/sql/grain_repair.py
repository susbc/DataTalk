"""修复已校验的单层主体、明细聚合。只在问句和 SQL 均明确统计粒度时生效。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse_one
from sqlglot.errors import SqlglotError

from ..chain.aggregation_plan import AggregationPlan
from .aggregate_repair import _unique_key
from .business_conditions import _AMOUNT, _conjuncts


def _shape(query, schema):
    """单个内连接、一个等值键、一个直接聚合；不解析任意派生列或跨层引用。"""
    allowed = {"from_", "joins", "where", "group", "having", "order", "expressions"}
    if not isinstance(query, exp.Select) or any(
        k not in allowed and v for k, v in query.args.items()
    ):
        return None
    if len(query.args.get("joins") or []) != 1 or not query.args.get("from_"):
        return None
    join = query.args["joins"][0]
    if join.side or join.kind not in ("", "INNER") or not isinstance(join.args.get("on"), exp.EQ):
        return None
    left, right = query.args["from_"].this, join.this
    if not all(
        isinstance(t, exp.Table)
        and isinstance(t.this, exp.Identifier)
        and all(k in {"this", "alias"} or not v for k, v in t.args.items())
        and not t.alias_column_names
        for t in (left, right)
    ):
        return None
    if (
        left.name.lower() == right.name.lower()
        or left.alias_or_name.lower() == right.alias_or_name.lower()
    ):
        return None
    if query.find(exp.Subquery, exp.Window, exp.Hint, exp.Exists, exp.Or, exp.Distinct) or any(
        node.comments or (isinstance(node, exp.Identifier) and node.quoted) for node in query.walk()
    ):
        return None
    keys = {
        c.table: c
        for c in (join.args["on"].this, join.args["on"].expression)
        if isinstance(c, exp.Column)
    }
    if keys.keys() != {left.alias_or_name, right.alias_or_name}:
        return None
    parent, child = keys[left.alias_or_name], keys[right.alias_or_name]
    fields = {
        t.alias_or_name: {
            c["column_name"].lower(): c
            for c in schema.get("columns") or ()
            if c.get("table_name") == t.name and c.get("column_name")
        }
        for t in (left, right)
    }
    if not _unique_key(fields[parent.table], parent.name.lower()):
        return None
    child_key = fields[child.table].get(child.name.lower())
    if (
        not child_key
        or child_key.get("type_discriminator")
        or _unique_key(fields[child.table], child.name.lower())
    ):
        return None
    if any(
        col.table and (col.db or col.catalog or col.name.lower() not in fields.get(col.table, {}))
        for col in query.find_all(exp.Column)
    ):
        return None

    group = query.args.get("group") or exp.Group()
    if any(k != "expressions" and v for k, v in group.args.items()):
        return None
    if any(not isinstance(c, exp.Column) or c.table != parent.table for c in group.expressions):
        return None
    metrics = [item for item in query.selects if item.unalias() not in group.expressions]
    if len(metrics) != 1 or not isinstance(metrics[0].unalias(), (exp.Sum, exp.Count)):
        return None
    aliases = {p.alias for p in query.selects if p.alias}
    order = query.args.get("order")
    if order and any(
        item.this not in group.expressions
        and not (
            isinstance(item.this, exp.Column) and not item.this.table and item.this.name in aliases
        )
        for item in order.expressions
    ):
        return None
    where = query.args.get("where")
    filters = list(_conjuncts(where.this)) if where else []
    if not filters or any(
        not isinstance(t, exp.EQ)
        or not isinstance(t.this, exp.Column)
        or t.this.table not in keys
        or not isinstance(t.expression, exp.Literal)
        for t in filters
    ):
        return None
    return metrics[0].unalias(), parent, child, fields, filters


def _once(query, metric, parent, child, fields, filters):
    """只判断是否存在合格明细，不按金额去重，也不改变其他主体条件。"""
    if (
        query.args.get("having")
        or not isinstance(metric.this, exp.Column)
        or metric.this.table != parent.table
    ):
        return None
    column = fields[parent.table].get(metric.this.name.lower())
    if not column or not (
        _AMOUNT.search(metric.this.name) or _AMOUNT.search(column.get("column_comment") or "")
    ):
        return None
    detail = [f for f in filters if f.this.table == child.table]
    if not detail:
        return None
    keep = [f for f in filters if f.this.table == parent.table]
    join = query.args["joins"][0]
    subquery = exp.select("1").from_(join.this).where(exp.and_(join.args["on"], *detail))
    query.set("joins", None)
    query.set("where", exp.Where(this=exp.and_(*keep, exp.Exists(this=subquery))))
    return f"已用 EXISTS 判断是否有符合条件的明细，按 {parent.sql()} 每个主体只汇总一次。"


def _all(query, metric, parent, child, fields, filters):
    """只有 WHERE 的等值条件恰好抵消 HAVING 的反例计数时才移除它。"""
    if (
        not query.args.get("group")
        or parent not in query.args["group"].expressions
        or not query.args.get("having")
    ):
        return None
    arg = metric.this
    if isinstance(arg, exp.Column) and arg.table == child.table:
        info = fields[child.table].get(arg.name.lower()) or {}
        if not info.get("is_primary_key") and info.get("is_nullable") not in (False, 0):
            return None
    elif not isinstance(arg, exp.Star):
        return None
    test = query.args["having"].this.unnest()
    if (
        not isinstance(test, exp.EQ)
        or test.expression != exp.Literal.number(0)
        or not isinstance(test.this, exp.Count)
    ):
        return None
    case = test.this.this
    if (
        not isinstance(case, exp.Case)
        or case.this
        or case.args.get("default")
        or len(case.args["ifs"]) != 1
    ):
        return None
    branch = case.args["ifs"][0]
    negative = branch.this.unnest()
    if (
        branch.args.get("true") != exp.Literal.number(1)
        or not isinstance(negative, exp.NEQ)
        or not isinstance(negative.this, exp.Column)
        or negative.this.table != child.table
        or negative.this == child
        or not isinstance(negative.expression, exp.Literal)
    ):
        return None
    matching = [f for f in filters if f.this == negative.this]
    if len(matching) != 1 or matching[0].expression != negative.expression:
        return None

    # INNER JOIN 和主体键分组保证至少有一条明细。只有真值会被 CASE 计入，
    # 因而 NULL 和明确的反例都不能使“所有明细均满足”成立。
    keep = [f for f in filters if f is not matching[0]]
    query.set("where", exp.Where(this=exp.and_(*keep)) if keep else None)
    branch.set("this", matching[0].copy())
    total = test.this.copy()
    total.set("this", exp.Star())
    test.set("expression", total)
    return f"已将 {negative.this.sql()} 的条件移到 HAVING，逐组核实每条明细都满足，空值不算满足。"


def repair_grain(
    sql: str, dialect: str, schema: dict, question: str
) -> tuple[str, list[str]] | None:
    """仅返回可由同一方言无损重解析的候选；由生成链再次核验范围与字段。"""
    if (
        dialect not in ("mysql", "sqlite")
        or not question
        or re.search(r"已有 SQL|\bselect\b", question, re.I)
    ):
        return None
    plan = AggregationPlan.from_question(question)
    if plan.keep_unmatched or re.search(
        r"(?:无|没有).{0,8}也.{0,3}(?:保留|列出|算)|空值|NULL", question, re.I
    ):
        return None
    once = (
        plan.aggregate_before_join
        and re.search(
            r"(?:每个|每位|每家|每名|同一|各个|按[^，。；]{1,8}(?:编号|主键|标识))[^，。；]{1,24}"
            r"(?:只(?:能)?(?:算|计|汇总|累计).{0,4}一次|不能重复|不可重复)",
            question,
        )
        and not re.search(
            r"[每逐按][笔次条行]|每个明细|按(?:金额|余额)去重|相同[^，。；、！？,;.!?]{0,6}只(?:能)?(?:计|算|累计|汇总)"
            r"|允许重复|需要重复|减去|扣除|不要求|并非",
            question,
        )
    )
    universal = (
        plan.exclusive
        and re.search(r"只有|均为|全是|全部|仅有", question)
        and not re.search(r"并非|不只|不是只有|不要求|不限|或者|至少一", question)
    )
    if not once and not universal:
        return None
    try:
        query = parse_one(sql, read=dialect)
        shape = _shape(query, schema)
        if not shape:
            return None
        metric = shape[0]
        if once and isinstance(metric, exp.Sum):
            note = _once(query, *shape)
        elif universal and isinstance(metric, exp.Count):
            note = _all(query, *shape)
        else:
            return None
        if note:
            candidate = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse_one(candidate, read=dialect) == query:
                return candidate, [note]
    except (SqlglotError, ValueError):
        pass
    return None
