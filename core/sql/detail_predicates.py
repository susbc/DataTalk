"""用明确的行级约束补全单表明细筛选，不改变聚合、分组或子查询。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse_one
from sqlglot.errors import SqlglotError

from ..chain.query_plan import QueryPlan
from .series_repair import _label
from .join_repair import _NAME
from .candidate_plan import Candidate, Catalog
from .account_candidates import _flag


def _churn(plan):
    if not plan.has("流失") or plan.has(
        "其中|各自|是否|按流失|分开|分别|所有|全部|排除|剔除|除了|名单|不是|只举例|不看|示例|不要|不用|忽略|不算|不计|对比|比较|不论|无论|不区分|没有流失|不包括|包含|除外|以外|以及|或者|而非|也要|比例|占比|流失率"
    ):
        return
    if (
        plan.has("联系|查看|查询|找到|查找|找出|筛出|列出")
        and plan.has("(?:一批|一组|这些|已)?流失的?(?:用户|客户)")
        and not plan.has(
            "不联系|不查看|不查|不找|不筛|不列|不想|不必|不需要|无须|分为|两组|名单|每种|都要|连同|包括"
        )
    ):
        if condition := plan.ir.condition("is_churned"):
            return condition.value
    positive = plan.has(
        "已(?:经)?流失的?(?:用户|客户)|只(?:看|列|查|计|选)(?:已)?流失的?(?:用户|客户)"
    )
    negative = plan.has("未流失的?(?:用户|客户)|还没流失的?(?:用户|客户)")
    if positive == negative:
        return
    return int(positive)


_OPERATORS = {"=": exp.EQ, "<": exp.LT, ">": exp.GT, "<=": exp.LTE, ">=": exp.GTE}


def _numeric(t, label):
    matches = [
        col for key, col in t.fields.items() if label.casefold() in {key, _label(col).casefold()}
    ]
    if len(matches) != 1:
        raise ValueError("无法唯一定位数量字段")
    col = matches[0]
    if not re.fullmatch(
        r"(?:tinyint|smallint|bigint|integer|int|numeric|decimal|float|double)(?:\([\d, ]+\))?",
        col.get("column_type") or "",
        re.I,
    ):
        raise ValueError("列类型不是数值")
    if not _NAME.fullmatch(col["column_name"]):
        raise ValueError("列名无法安全引用")
    return col["column_name"]


def fill_detail_conditions(sql: str, dialect: str, plan: QueryPlan, schema: dict):
    if dialect not in ("mysql", "sqlite"):
        return
    status = _churn(plan)
    if status is None and not plan.numeric_filters:
        return
    try:
        stmt = parse_one(sql, read=dialect)
        if (
            not isinstance(stmt, exp.Select)
            or stmt.find(
                exp.Join,
                exp.AggFunc,
                exp.Window,
                exp.Subquery,
                exp.With,
                exp.Group,
                exp.Having,
                exp.Or,
                exp.Union,
                exp.Distinct,
                exp.Hint,
                exp.Placeholder,
                exp.Anonymous,
            )
            or any(n.comments for n in stmt.walk())
            or not all(isinstance(p.unalias(), exp.Column) for p in stmt.selects)
        ):
            return
        sources = list(stmt.find_all(exp.Table))
        if len(sources) != 1 or sources[0].db or sources[0].catalog:
            return
        source = sources[0]
        cat = Catalog(schema, dialect)
        # 限定为本查询中唯一的表。保留目录的内部表、租户字段和命名空间检查。
        t = cat.table(source=source.name)
        requested = []
        if status is not None:
            if not any(p.unalias().name.lower() == t["user_id"].lower() for p in stmt.selects):
                return
            requested.append((_flag(t, "is_churned"), "=", str(status)))
        for pred in plan.numeric_filters:
            requested.append((_numeric(t, pred.field), pred.comparison, pred.value))
        existing = set()
        if where := stmt.args.get("where"):
            existing = {c.name.lower() for c in where.find_all(exp.Column)}
        if len(set(k for k, _, _ in requested)) != len(requested):
            return
        additions = [
            _OPERATORS[op](
                this=exp.column(k, table=source.alias_or_name), expression=exp.Literal.number(value)
            )
            for k, op, value in requested
            if k.lower() not in existing
        ]
        if not additions:
            return
        corrected = stmt.where(*additions)
        rendered = corrected.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(rendered, read=dialect) == corrected:
            return Candidate(
                rendered,
                "按明确的单行条件补齐遗漏的明细过滤。",
                len(stmt.selects),
                ("核对明细谓词", "保留原明细与顺序"),
            )
    except (ValueError, TypeError, KeyError, SqlglotError, AttributeError, RecursionError):
        return
