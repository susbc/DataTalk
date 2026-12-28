"""核对可观测的必要条件。接受等价写法，证据不足时仅保留核对提示。"""

from __future__ import annotations

import re
from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

from ..chain.relational_intent import relational_intent


def quote_ranking_alias(sql: str, question: str):
    """只在输出别名及同层排序引用上补 MySQL 标识符引号，保持其余字节不变。"""
    if not re.search("名次|排行|排名|并列|排位", question) or re.search(
        r"已有\s*SQL|\b(select|with)\b", question, re.I
    ):
        return None
    try:
        statements = parse(sql, read="mysql")
        if (
            len(statements) != 1
            or not isinstance(q := statements[0], exp.Select)
            or not q.find(exp.Window)
        ):
            return None
        if q.find(exp.Into, exp.Hint, exp.Lock, exp.SetOperation) or any(
            n.comments for n in q.walk()
        ):
            return None
        aliases = [
            p
            for p in q.selects
            if p.alias.lower() in {"rank", "dense_rank", "row_number", "percent_rank"}
        ]
        if len(aliases) != 1 or not isinstance(aliases[0], exp.Alias):
            return None
        alias = aliases[0].args["alias"]
        edits = []
        for node in q.find_all(exp.Identifier):
            if node.name.casefold() != alias.name.casefold():
                continue
            ref = node.parent
            if node is not alias and not (
                isinstance(ref, exp.Column)
                and not ref.table
                and isinstance(ref.parent, exp.Ordered)
                and ref.parent.parent is q.args.get("order")
            ):
                return None
            if node.quoted or "start" not in node.meta or "end" not in node.meta:
                return None
            i, j = node.meta["start"], node.meta["end"] + 1
            if sql[i:j] != node.name:
                return None
            node.set("quoted", True)
            edits.append((i, j))
        for i, j in sorted(edits, reverse=True):
            sql = sql[:i] + chr(96) + sql[i:j] + chr(96) + sql[j:]
        if edits and parse(sql, read="mysql") == statements:
            return sql, ["为排名输出别名及其排序引用补充 MySQL 标识符引号。"]
    except (ValueError, SqlglotError, RecursionError):
        return None
    return None


def equivalence_warnings(sql, dialect, question):
    plan = relational_intent(question)
    if not (plan.guidance() or plan.keep_ties):
        return []
    try:
        stmts = parse(sql, read=dialect)
        if len(stmts) != 1 or not isinstance(q := stmts[0], exp.Query):
            return []
        notes = []
        if plan.single_row and isinstance(q, exp.Union) and q.args.get("distinct") is False:
            notes.append("要求同一行并列展示各项指标，UNION ALL 会纵向追加结果。")
        if (
            plan.keep_ties
            and q.args.get("limit")
            and q.find(exp.Order)
            and not q.find(exp.Rank, exp.DenseRank)
        ):
            notes.append("要求保留并列项，请核对 LIMIT 是否截断最后一个名次。")
        if plan.eligibility == "without_category" and not q.find(
            exp.Having, exp.Subquery, exp.Exists, exp.CTE, exp.Is, exp.Window
        ):
            notes.append("请按买家核对全部购买记录，过滤单行不能证明从未买过目标类目。")
        if plan.measure == "orders_by_frequency" and not q.find(
            exp.Subquery, exp.CTE, exp.Window, exp.Exists
        ):
            notes.append("应按订单先判断退款笔数，再按商品统计符合条件的订单。")
        if plan.sequence in ("last_day", "first_day") and not q.find(
            exp.Subquery, exp.Window, exp.CTE
        ):
            notes.append("请先逐单确定退款归属日，核对是否漏掉该单其他日期的退款。")
        if (
            plan.sequence == "first_ordinal"
            and q.find(exp.RowNumber)
            and not q.find(exp.Subquery, exp.CTE, exp.Qualify)
        ):
            notes.append("编号前排除免费交易会改变首次收费的序号，请核对编号与筛选顺序。")
        if (
            plan.measure == "conditional_extreme"
            and q.find(exp.Min, exp.Max)
            and not q.find(
                exp.Case, exp.If, exp.Filter, exp.Nullif, exp.Subquery, exp.CTE, exp.Join
            )
        ):
            notes.append("请核对极值是否仅取正数，同时在总笔数中保留免费交易。")
        if (
            plan.measure == "status_ratio"
            and plan.all_states
            and q.find(exp.NEQ)
            and not q.find(exp.EQ, exp.In, exp.Is)
        ):
            notes.append("请按失败枚举计算分子，不同于成功的状态也可能包含处理中。")
        return notes
    except (ValueError, SqlglotError, RecursionError):
        return []
