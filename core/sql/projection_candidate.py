"""仅删除有明确用途、且不在用户完整输出清单中的一项中间结果。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse, tokenize
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType

from ..chain.query_plan import QueryPlan
from ..chain.semantic_terms import transaction_text
from .business_conditions import _conjuncts
from .candidate_plan import Candidate
from .validator import _parse_dialect, is_safe_read_query


def _requested(plan: QueryPlan) -> list[str]:
    # QueryPlan 在逗号处截断展示短语。要求整份清单位于句末，拒绝补充项或多处要求。
    cues = list(re.finditer("列出|给出|返回|展示|输出|给我|显示|只给", plan.text))
    if (
        len(cues) != 1
        or not plan.projections
        or plan.has(
            "已有SQL|示例|例如|不要|不需要|无需|不用|不必|并非|不只|不仅|禁止|另外|还要|包括|改为|忽略"
        )
        or re.search("(?:不|别|勿|免|不要再|不再|不应|不能|不可)$", plan.text[: cues[0].start()])
    ):
        return []
    tail = plan.text[cues[0].end() :].rstrip("。;!?")
    if tail != "、".join(plan.projections) or re.search(
        "等(?:等|字段|列)?$|其他|之类|以及|或", tail
    ):
        return []
    labels = tail.lstrip(":").casefold().split("、")
    if len(set(labels)) != len(labels) or not all(re.fullmatch(r"\w+", s) for s in labels):
        return []
    return labels


def _numerator(item: exp.Expr) -> exp.Expr | None:
    ratio = item.unalias().unnest()
    if not isinstance(ratio, exp.Div):
        return None
    value = ratio.this.unnest()
    if isinstance(value, exp.Mul):
        if value.this == exp.Literal.number("1.0"):
            value = value.expression.unnest()
        elif value.expression == exp.Literal.number("1.0"):
            value = value.this.unnest()
    if isinstance(value, (exp.Sum, exp.Count, exp.Column)) and value != ratio.expression.unnest():
        return value
    return None


def _rank_filter(query: exp.Select, value: exp.Expr) -> bool:
    """确认序号来自唯一上游的有序窗口，且在当前层用作名次条件。"""
    source = query.args["from_"].this
    where = query.args.get("where")
    if (
        not isinstance(value, exp.Column)
        or not where
        or source.alias_column_names
        or value.table
        and value.table.lower() != source.alias_or_name.lower()
    ):
        return False
    if isinstance(source, exp.Subquery):
        upstream = source.this
    elif isinstance(source, exp.Table) and not source.db and not source.catalog:
        matches = [c for c in query.ctes if c.alias.lower() == source.name.lower()]
        if len(matches) != 1 or matches[0].alias_column_names:
            return False
        upstream = matches[0].this
    else:
        return False
    if not isinstance(upstream, exp.Select) or any(p.is_star for p in upstream.selects):
        return False
    values = [
        p.unalias().unnest()
        for p in upstream.selects
        if p.alias_or_name.lower() == value.name.lower()
    ]
    if (
        len(values) != 1
        or not isinstance(values[0], exp.Window)
        or not isinstance(values[0].this, (exp.RowNumber, exp.Rank, exp.DenseRank))
        or not values[0].args.get("order")
    ):
        return False
    return any(
        isinstance(t, (exp.EQ, exp.LTE, exp.LT))
        and t.this == value
        and isinstance(t.expression, exp.Literal)
        and t.expression.is_int
        for t in _conjuncts(where.this)
    )


def _without_item(sql, dialect, index, query):
    # 保留其余 SQL 的原始文本，尤其是 SQLite 的类型转换和无别名表达式。
    depth = 0
    bounds = []
    for token in tokenize(sql, read=dialect):
        kind = token.token_type
        if kind == TokenType.L_PAREN:
            depth += 1
        elif kind == TokenType.R_PAREN:
            depth -= 1
        elif not depth:
            if kind == TokenType.SELECT or bounds and kind == TokenType.COMMA:
                bounds.append(token)
            elif kind == TokenType.FROM:
                bounds.append(token)
                break
    if len(bounds) != len(query.selects) + 1:
        return None
    if index == 0:
        start, end = bounds[0].end + 1, bounds[1].end + 1
    else:
        start, end = bounds[index].start, bounds[index + 1].start
    separator = "" if sql[end] == "," else " "
    fixed = sql[:start].rstrip() + separator + sql[end:].lstrip()
    query.selects[index].pop()
    if parse(fixed, read=dialect) == [query] and is_safe_read_query(fixed, dialect):
        return fixed
    return None


def _daily_projection(sql, dialect, plan):
    """只有日期和同日不变的全站指标可以在投影后按完整行去重。"""
    if not plan.has(
        "每天只.{0,4}一行|每天一行|每日一行|同一天.{0,5}一行|每个统计日.{0,5}一条"
    ) or plan.has(
        "不去重|不要去重|保留重复|按月|每月|各城市|按城市|分城市|类目|各用户|按用户|逐行|不合并"
    ):
        return
    try:
        if not is_safe_read_query(sql, dialect):
            return
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(q := statements[0], exp.Select):
            return
        if any(
            value
            for k, value in q.args.items()
            if k not in {"from_", "expressions", "order", "where"}
        ):
            return
        if not q.args.get("from_") or not isinstance(q.args["from_"].this, exp.Table):
            return
        allowed = {"stat_date", "global_order_cnt", "global_buyer_cnt", "global_net_sales"}
        if (
            not any(
                isinstance(c.unalias(), exp.Column) and c.unalias().name.lower() == "stat_date"
                for c in q.selects
            )
            or not any(c.name.lower() in allowed - {"stat_date"} for c in q.find_all(exp.Column))
            or any(c.name.lower() not in allowed for c in q.find_all(exp.Column))
            or q.find(
                exp.Func,
                exp.Star,
                exp.Subquery,
                exp.Hint,
                exp.Parameter,
                exp.Placeholder,
                exp.Window,
            )
            or any(n.comments for n in q.walk())
        ):
            return
        out = q.distinct()
        text = out.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse(text, read=dialect) == [out]:
            return Candidate(
                text,
                "按统计日保留一份全站指标，保留原有行筛选和排序。",
                len(q.selects),
                ("核对日粒度投影", "按日期和全站值消重"),
            )
    except (SqlglotError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return


def trim_intermediate(sql: str, dialect: str, plan: QueryPlan) -> Candidate | None:
    if (
        isinstance(sql, str)
        and dialect in ("hive", "mysql", "sqlite")
        and "deduplicate_daily" in plan.ir.operations
    ):
        if daily := _daily_projection(sql, dialect, plan):
            return daily
    labels = _requested(plan)
    if not labels or not isinstance(dialect, str) or not isinstance(sql, str):
        return None
    dialect = _parse_dialect(dialect)
    if dialect not in {"sqlite", "mysql", "hive"}:
        return None
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(q := statements[0], exp.Select):
            return None
        allowed = {
            "with_",
            "expressions",
            "from_",
            "where",
            "group",
            "having",
            "order",
            "limit",
            "offset",
        }
        if (
            len(q.selects) != len(labels) + 1
            or not q.args.get("from_")
            or any(v for k, v in q.args.items() if k not in allowed)
            or any(p.is_star for p in q.selects)
            or q.find(exp.Hint, exp.Anonymous, exp.Placeholder, exp.Parameter)
            or any(n.comments for n in q.walk())
            or not is_safe_read_query(sql, dialect)
        ):
            return None
        # 不改动按序号引用投影的语句，也不改变 GROUP BY ALL 的隐式粒度。
        group, order = q.args.get("group"), q.args.get("order")
        if group and (
            any(v for k, v in group.args.items() if k != "expressions")
            or any(not isinstance(k, exp.Column) for k in group.expressions)
        ):
            return None
        if order and any(not isinstance(k.this, exp.Column) for k in order.expressions):
            return None
        names = [transaction_text(p.output_name).casefold() for p in q.selects]
        if len(set(names)) != len(names):
            return None
        extra = [i for i, name in enumerate(names) if name not in labels]
        if len(extra) != 1:
            return None
        index = extra[0]
        if names[:index] + names[index + 1 :] != labels:
            return None
        item = q.selects[index]
        value = item.unalias().unnest()
        if item.alias and any(
            not c.table and c.name.lower() == item.alias.lower()
            for c in q.find_all(exp.Column)
            if c.find_ancestor(exp.Select) is q
        ):
            return None
        if any(
            (plan.ratio or re.search(r"(?:^|_)(?:ratio|share|rate)$", name))
            and _numerator(p) == value
            for p, name in zip(q.selects, names)
            if p is not item
        ):
            role = "比值分子"
        elif _rank_filter(q, value):
            role = "筛选名次"
        else:
            return None
        if fixed := _without_item(sql, dialect, index, q):
            return Candidate(
                fixed,
                f"按明确的输出清单隐藏{role}，保留原计算和筛选条件。",
                len(labels),
                stages=(f"核对{role}", "保留指定输出列"),
            )
    except (SqlglotError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        pass
    return None
