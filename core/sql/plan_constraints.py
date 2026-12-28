"""检查可由问句和 SQL 本身证实的约束。无法证明的业务规则不作为替换依据。"""

from __future__ import annotations

import re

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from ..chain.query_plan import QueryPlan

GRAIN_ADVICE = {
    "keep_ties": "每组需保留并列极值。按组分区，只按指标排名，外层筛选首档。全局 LIMIT 或逐行编号会截掉记录。",
    "day_output": "按自然日分组时，结果列也要返回对应的日期，避免取出组内任一条记录的时间戳。",
}


def _group_extrema(plan, query):
    """只判断明确要求的各组并列极值，保留复杂等价写法的未知状态。"""
    if not (
        any(w.operation == "rank" and w.ties == "all" for w in plan.windows)
        and plan.has("每[个类种户款组]|各[个类组]|按.{1,12}(?:最[高低大小]|第一)")
        and plan.has("最[高低大小]|并列第一")
        and not plan.has("不保留|不含并列|不考虑并列|不包括并列|不需要并列|最终只|全局|最后只|只选|只取|前[一二三四五六七八九十0-9]")
    ):
        return
    limit = query.args.get("limit")
    if isinstance(limit, exp.Limit) and limit.expression == exp.Literal.number(1):
        return False
    windows = list(query.find_all(exp.Window))
    if not windows:
        # 明细仅排序，或先把全部非聚合投影列分组再排序，都没有选取组内极值。
        if (query.args.get("order") and all(isinstance(item.unalias(), exp.Column) for item in query.selects)
                and not query.find(exp.AggFunc, exp.Subquery, exp.CTE, exp.Having, exp.Exists, exp.Anonymous)
                and len(list(query.find_all(exp.Select))) == 1):
            return False
        return
    if len(windows) != 1 or not isinstance(windows[0].parent, exp.Alias):
        return
    rank = windows[0]
    order = rank.args.get("order")
    if not order or len(order.expressions) != 1:
        return
    # 只认直接派生表且在外层筛选首名，不能借同名窗口或未参与筛选的排序作证。
    source = query.args.get("from_")
    where = query.args.get("where")
    if (not source or not isinstance(source.this, exp.Subquery)
            or rank.find_ancestor(exp.Select) is not source.this.this
            or query.args.get("joins") or not where):
        return
    term = where.this
    if (not isinstance(term, (exp.EQ, exp.LTE)) or term.expression != exp.Literal.number(1)
            or not isinstance(term.this, exp.Column) or term.this.name.casefold() != rank.parent.alias.casefold()
            or (term.this.table and term.this.table.casefold() != source.this.alias.casefold())):
        return
    if isinstance(rank.this, exp.RowNumber):
        return False
    if isinstance(rank.this, (exp.Rank, exp.DenseRank)):
        return bool(rank.args.get("partition_by"))


def grain_evidence(plan, query):
    if not isinstance(query, exp.Select):
        return
    if (ties := _group_extrema(plan, query)) is not None:
        yield "keep_ties", ties
    group = query.args.get("group")
    if not group or not plan.has("日期|当天|当日|按日|按天|每天|每日|自然日|忽略时分秒"):
        return
    days = [
        item for item in group.expressions
        if (isinstance(item, (exp.Date, exp.TsOrDsToDate))
            or (isinstance(item, exp.Cast) and item.is_type("DATE")))
        and isinstance(item.this, exp.Column)
    ]
    outputs = [item.unalias() for item in query.selects]
    # 只比较同一作用域、同一归属的表达式。不猜测别名、粒度和时区转换。
    for day in days:
        if day.this in outputs and day.this not in group.expressions:
            yield "day_output", False
            return
    if days and all(day in outputs for day in days):
        yield "day_output", True


def _scope_conflicts(query):
    for window in query.find_all(exp.Window):
        parent = window.find_ancestor(
            exp.Where, exp.Having, exp.Join, exp.Select, exp.Window, exp.AggFunc
        )
        if isinstance(parent, (exp.Where, exp.Having, exp.Join, exp.Window, exp.AggFunc)):
            yield "同层筛选或聚合不能直接引用窗口表达式，请先计算窗口值再交给外层。"
    for agg in query.find_all(exp.AggFunc):
        parent = agg.find_ancestor(exp.Select, exp.AggFunc, exp.Window)
        if isinstance(parent, exp.AggFunc) and not isinstance(parent.parent, exp.Window):
            yield "同一层嵌套了聚合函数，请先按内层粒度汇总，再在外层计算。"


def _requested_columns(plan):
    if plan.has("额外|另外|至少|至多|前几列|排除|除去|不含|不只|再加|再给"):
        return
    counts = set(
        re.findall(
            r"(?:共|总共|一共|只需|仅要|仅需|只要|只返回|只输出)([一二两三四五六七八九十]|[1-9]\d?)(?:个)?(?:字段|列)",
            plan.text,
        )
    )
    if len(counts) == 1:
        n = counts.pop()
        return int(n) if n.isdigit() else "零一二三四五六七八九十".index(n.replace("两", "二"))


def _conflicts(plan, query):
    yield from _scope_conflicts(query)
    if not isinstance(query, exp.Select):
        return
    for key, valid in grain_evidence(plan, query):
        if not valid:
            yield GRAIN_ADVICE[key]
    if (n := _requested_columns(plan)) and not any(c.is_star for c in query.selects):
        if len(query.selects) != n:
            yield f"要求返回 {n} 列，最外层实际选择了 {len(query.selects)} 列，请核对中间量。"
    if any(w.ties == "dense" for w in plan.windows) and plan.has("不跳号|连续编号|密集排名"):
        if query.find(exp.Rank, exp.RowNumber) and not query.find(
            exp.DenseRank, exp.Distinct, exp.Union
        ):
            yield "要求并列同档且名次连续，请核对排序窗口是否需要 DENSE_RANK。"
    if (
        {"付款", "收款", "本方", "对方"} <= set(plan.roles)
        and plan.has("转账")
        and plan.has("转出|支出")
        and plan.has("转入|收入")
        and not plan.has("不看|不计|不用|仅看|只用|不算|只看|不包括|除外|排除收入|排除支出")
        and not query.find(exp.Case, exp.If, exp.Union, exp.Or, exp.Subquery, exp.CTE)
    ):
        cols = {c.name.lower() for c in query.find_all(exp.Column)}
        if {"account_no", "opposite_account_no", "trans_type"} <= cols:
            yield "双向转账的付款方和收款方随方向互换，请核对是否固定使用了本方和对方账号。"


def plan_conflicts(question, sql, dialect):
    if not question or not sql or len(question) > 2000:
        return []
    try:
        plan = QueryPlan.from_question(question)
        query = parse_one(sql, read=dialect)
        return list(dict.fromkeys(_conflicts(plan, query)))
    except (SqlglotError, ValueError, RecursionError, TypeError, AttributeError):
        return []
