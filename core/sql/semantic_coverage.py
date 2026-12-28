"""从最终 SQL 收集约束证据。未知表达式不能当作已覆盖，也不能单独触发改写。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from ..chain.query_plan import QueryPlan
from .candidate_feedback import probe
from .field_candidates import field_evidence
from . import output_goal
from .relation_proof import trace, conflicts
from .candidate_plan import Catalog
from .candidate_selection import authorized_draft
from .metric_contract import bind_contract, source_evidence, source_advice, structural_evidence
from .plan_constraints import GRAIN_ADVICE, _requested_columns, _scope_conflicts, grain_evidence

# 诊断文字固定，不把字段值、数据库错误、结果行或用户输入拼进高优先级提示。
_ADVICE = {
    **GRAIN_ADVICE,
    "lineage": "核对最终聚合值的来源，条件、排序和中间列不算作最终指标。",
    "day_limit": "如果包含全天，时间戳应小于次日零点，保留原有下限。",
    "ordered_history": "累计或历史极值要在明细粒度的有序窗口上计算，不能按单号分组后再取极值。",
    "fraction": "问题要求占比，先算分子与分母，分母用 NULLIF 保护。",
    "population": "保留未匹配主体，用外连接，注意右侧筛选的位置。",
    "per_group": "每组各选一条或所有并列项，不能全表 LIMIT 1。",
    "calendar_day": "按自然日截断时间后聚合，不能把每个时刻当作一天。",
    "reverse_roles": "转出与转入时付款和收款角色互换，按交易类型分别映射。",
    "sum_existing": "一行中已经有工单数量，工单总数要对数量求和。",
    "binding": "逐个核对字段归属及别名，外层只能引用内层 SELECT 明确输出的列。不能用未定义的别名。",
    "validation": "从头重写为一条完整只读查询，逐项检查字段所属的表、别名和每层投影，移除不合法的语法。",
    "window_scope": "窗口函数放在内层 SELECT 生成别名，筛选、再聚合及另一窗口计算放外层，避免 QUALIFY。",
    "aggregate_scope": "先按内层实体汇总，再对汇总结果进行外层统计。不要在同一层嵌套聚合。",
    "rank": "核对每组前几名的上限。在分区窗口后用外层 WHERE 筛选名次，保留要求的并列。",
    "dense": "并列计为同一档且连续编号，用 DENSE_RANK，窗口排序不能带唯一键。",
    "month": "按指定日期来源归到年月，显示 YYYY-MM，按同一月份键聚合，不按完整日期分组。",
    "previous_delta": "题目要相邻项之差。按完整排序键分区取 LAG 前值，再按指定方向相减。",
    "remaining": "同一分区求总次数和行号，后续次数等于总次数减行号。",
    "group_baseline": "在总体先计算加权基准，再按分组求均值并和基准比较。",
    "universal": "分组时保留全部基础记录，按组验证所有行都符合条件，不能在 WHERE 提前排除反例。",
    "unique_group": "在主体组内用 HAVING COUNT(DISTINCT 目标字段)=1 验证唯一性，不能把该字段作为额外分组。",
    "frequency": "先按目标主体计数，再在外层按次数门槛统计符合条件的人数或金额。",
    "width": "最终 SELECT 只返回明确要求的列，移除中间指标，补全缺列。",
    "is_deleted": "分别排除已逻辑删除的记录，保留未匹配主体时右表限制放在 ON 或子查询。",
    "trans_status": "对要求成功的流水使用交易状态的成功编码，不能用交易类型代替成功状态。",
    "is_churned": "按用户流失标志限定目标人群，核对是否存在否定。",
    "support_tickets": "核对工单数量的上下界及排除语义。",
    "running": "按分区和完整顺序计算窗口累计值，区分本笔与截至本笔累计量。",
    "rfm_score": "核对用户画像中 RFM 评分的比较方向和边界。",
    "mode": "先按分组和取值统计频数，再分组取最大频数，并列的取值全部保留。",
    "share": "先按要求分组汇总，再按分母范围计算窗口总和。分母为零时返回 NULL。",
    "roles": "不同对象类型对应不同关联键，账户持有人和账号分别关联。先按账户去重。",
    "metric": "最终指标漏用了指定的来源字段。分档指标与被汇总的字段可以不同，核对累计支付与累计净额。",
    "distinct": "按题目指定的主体键去重。区分用户数、账户数和事件笔数，不能只统计明细行数。",
    "deduplicate_daily": "按统计日期和指标所属的维度去重，全站指标只按日期去重，然后再跨日汇总。",
    "shape": "计算使用的粒度与最终输出不同，需要把中间结果显式投影后再汇总。",
}


@dataclass(frozen=True, slots=True)
class Coverage:
    covered: tuple[str, ...]
    missing: tuple[str, ...]
    unknown: tuple[str, ...]
    outcome: str
    width: int

    def record(self):
        return dict(
            covered=list(self.covered),
            missing=list(self.missing),
            unknown=list(self.unknown),
            probe=self.outcome,
            columns=self.width,
        )

    def guidance(self):
        return tuple(
            _ADVICE.get(k) or output_goal.advice(k) or source_advice(k) for k in self.missing[:4]
        )

    def improves(self, prior: Coverage):
        return (
            bool(prior.missing)
            and self.outcome == "ok"
            and not self.missing
            and set(prior.covered) <= set(self.covered)
            and set(prior.missing) - {"validation", "binding", "window_scope", "aggregate_scope"}
            <= set(self.covered)
            and (not prior.width or self.width == prior.width or "width" in prior.missing)
        )


def _predicates(node):
    # 一层 WHERE 不能借内层谓词作证，右表的 ON 只为该连接的来源作证。
    if isinstance(node, exp.And):
        yield from _predicates(node.this)
        yield from _predicates(node.expression)
    elif isinstance(node, exp.Paren):
        yield from _predicates(node.this)
    else:
        yield node


def _relation_evidence(query, cat, requirement, *, all_sources=False):
    states = []
    for scope in traverse_scope(query):
        node = scope.expression
        if not isinstance(node, exp.Select):
            continue
        sources = scope.selected_sources
        for alias, (_, source) in sources.items():
            if not isinstance(source, exp.Table) or source.db or source.catalog:
                continue
            if source.name.lower() not in cat.columns:
                continue
            table = cat.table(source=source.name)
            key = requirement.field
            if not table.matching(key):
                continue
            field = table[key].lower()
            value = str(requirement.value)
            if key == "trans_status":
                value = table.code(key, "成功")
            elif key in ("is_deleted", "is_churned"):
                from .account_candidates import _flag

                _flag(table, key)

            def matches(c):
                return (
                    isinstance(c, exp.Column)
                    and c.name.lower() == field
                    and (c.table.lower() == alias.lower() if c.table else len(sources) == 1)
                )

            terms = []
            if where := node.args.get("where"):
                terms.extend(_predicates(where.this))
            for j in node.args.get("joins") or ():
                if j.this.alias_or_name == alias and j.args.get("on"):
                    terms.extend(_predicates(j.args["on"]))
            confirmed = False
            conflicts = False
            for term in terms:
                op = {
                    exp.EQ: "=",
                    exp.LT: "<",
                    exp.GT: ">",
                    exp.LTE: "<=",
                    exp.GTE: ">=",
                    exp.NEQ: "<>",
                }.get(type(term))
                if not op:
                    continue
                a, b = term.this, term.expression
                if matches(b):
                    a, b = b, a
                    op = {"<": ">", ">": "<", "<=": ">=", ">=": "<="}.get(op, op)
                if (
                    matches(a)
                    and isinstance(b, exp.Literal)
                    and b.this == value
                    and op == requirement.op
                ):
                    confirmed = True
                elif matches(a) and isinstance(b, exp.Literal):
                    conflicts = True
            if confirmed:
                states.append(None if conflicts else True)
            elif all_sources and not any(
                matches(c) or (not c.table and c.name.lower() == field)
                for part in (
                    node.args.get("where"),
                    *(j.args.get("on") for j in node.args.get("joins", ())),
                )
                if part
                for c in part.find_all(exp.Column)
            ):
                states.append(False)
            elif (
                any(
                    matches(c) or ((not all_sources or not c.table) and c.name.lower() == field)
                    for c in scope.columns
                )
                or node.is_star
            ):
                states.append(None)
            else:
                states.append(False)
    if not states:
        return None
    if all(s is True for s in states):
        return True
    if any(s is None for s in states) or (any(states) and requirement.field != "is_deleted"):
        return None
    return False


def _rank_evidence(query, n):
    ranks = [
        w
        for w in query.find_all(exp.Window)
        if isinstance(w.this, (exp.DenseRank, exp.Rank, exp.RowNumber))
    ]
    if len(ranks) != 1 or not ranks[0].args.get("partition_by"):
        return None
    alias = ranks[0].parent
    if not isinstance(alias, exp.Alias):
        return None
    owner = alias.find_ancestor(exp.Select)
    if owner is query and not query.args.get("qualify"):
        return None if query.args.get("limit") else False
    if not isinstance(owner.parent, (exp.Subquery, exp.CTE)):
        return None
    parents = [
        s
        for s in traverse_scope(query)
        if any(getattr(src, "expression", None) is owner for src in s.sources.values())
    ]
    for scope in parents:
        for key in ("where", "qualify"):
            clause = scope.expression.args.get(key)
            if not clause:
                continue
            for term in _predicates(clause.this):
                if (
                    isinstance(term, (exp.LT, exp.LTE, exp.EQ))
                    and isinstance(term.this, exp.Column)
                    and term.this.name.lower() == alias.alias.lower()
                ):
                    val = term.expression
                    if isinstance(val, exp.Literal) and val.is_int:
                        return int(val.this) == n + int(isinstance(term, exp.LT)) and (
                            not isinstance(term, exp.EQ) or n == 1
                        )
    return None


def plain_feedback_sql(sql, dialect):
    """只去掉独占一行的普通说明。原文及结果必须解析为同一棵查询树。"""
    if not isinstance(sql, str) or "--" not in sql or len(sql) > 4096:
        return sql
    if re.search(r"/\*|#|[;\r\x00]|--[ \t]*[!+]|(?i:sqlglot)", sql):
        return sql
    candidate = re.sub(r"(?m)^[ \t]*--[ \t]+[^\n]*(?:\n|$)", "", sql)
    if candidate == sql or "--" in candidate:
        return sql
    try:
        old = parse_one(sql, read=dialect)
        new = parse_one(candidate, read=dialect)
        if isinstance(old, exp.Select) and old == new and not any(n.comments for n in new.walk()):
            return candidate
    except (SqlglotError, ValueError, TypeError, RecursionError):
        pass
    return sql


def _one_row_per_day(inner, outer, link):
    """按日期与维度 ROW_NUMBER 后严格选第 1 行。排序不影响同一业务日重复的快照值。"""
    if not outer.args.get("where") or inner.find(exp.Join, exp.Group):
        return None
    for column in inner.selects:
        window = column.unalias()
        if (
            not column.alias
            or not isinstance(window, exp.Window)
            or not isinstance(window.this, exp.RowNumber)
        ):
            continue
        if sum(x.alias_or_name.lower() == column.alias.lower() for x in inner.selects) != 1:
            continue
        keys = window.args.get("partition_by") or []
        if not all(isinstance(x, exp.Column) for x in keys):
            continue
        fields = {c.name.lower() for c in keys}
        if len(fields & {"dt", "stat_date", "event_date"}) != 1:
            continue
        actual = fields - {"dt", "stat_date", "event_date"}
        referenced = {c.name.lower() for c in inner.find_all(exp.Column)}
        used = {c.name.lower() for c in outer.find_all(exp.Column)}
        expected = []
        for prefix, dim in (("city_", "city_code"), ("category_", "category_id"), ("global_", "")):
            if any(k.startswith(prefix) and k != dim for k in referenced | used):
                expected.append({dim} if dim else set())
        if not expected or any(actual != dim for dim in expected):
            continue
        for pred in _predicates(outer.args["where"].this):
            if not isinstance(pred, (exp.EQ, exp.LTE)):
                continue
            if (
                isinstance(pred.this, exp.Column)
                and pred.this.name.lower() == column.alias.lower()
                and (not pred.this.table or pred.this.table.lower() == link.lower())
                and isinstance(pred.expression, exp.Literal)
                and pred.expression.this == "1"
            ):
                return True
    return None


def _daily(query):
    dates = {"stat_date", "dt", "event_date"}
    if any(isinstance(x.this, exp.Distinct) for x in query.find_all(exp.Sum)):
        return False
    scopes = traverse_scope(query)
    if not scopes or len(scopes[-1].selected_sources) != 1:
        return None
    src = next(iter(scopes[-1].selected_sources.values()))[1]
    if isinstance(src, exp.Table):
        return None if query.find(exp.Window) else False
    inner = src.expression
    if not isinstance(inner, exp.Select):
        return None
    # 允许单独的投影层做行号筛选，但不能引入第二个来源或重新分组。
    if (
        len(src.selected_sources) == 1
        and inner.args.get("where")
        and all(isinstance(x.unalias(), exp.Column) for x in inner.selects)
        and not inner.args.get("group")
        and not inner.args.get("limit")
    ):
        alias, (_, prior) = next(iter(src.selected_sources.items()))
        if not isinstance(prior, exp.Table) and isinstance(prior.expression, exp.Select):
            if prior.expression.find(exp.RowNumber):
                return _one_row_per_day(prior.expression, inner, alias)
    if inner.find(exp.RowNumber):
        return _one_row_per_day(inner, query, next(iter(scopes[-1].selected_sources)))
    group = inner.args.get("group")
    if group:
        keys = group.expressions
    elif inner.args.get("distinct"):
        keys = [e.unalias() for e in inner.selects]
    else:
        return None
    if not all(isinstance(x, exp.Column) for x in keys):
        return None
    names = {x.name.lower() for x in keys}
    if len(names & dates) != 1:
        return None
    # 同城同日的重复值可以随维度一起去重。多带商品等无关键仍可能重复。
    columns = {c.name.lower() for c in inner.find_all(exp.Column)}
    remaining = names - dates
    for prefix, dim in (("city_", "city_code"), ("category_", "category_id"), ("global_", "")):
        if not any(c.startswith(prefix) and c != dim for c in columns):
            continue
        if dim and dim not in names:
            return None
        if not all(c.startswith(prefix) for c in remaining):
            return None
        if any(x.find(exp.Sum, exp.Count, exp.Window) for x in inner.selects):
            return None
        return True
    return None


def _metric_evidence(query, metric):
    fields = {c.name.lower() for c in query.find_all(exp.Column)}
    if metric.operation == "mode":
        if metric.field not in fields or not query.find(exp.Count):
            return False
        if not query.find(exp.Max, exp.Rank, exp.DenseRank):
            return None
        return True if query.find(exp.Group) and len(list(query.find_all(exp.Select))) > 1 else None
    if metric.operation == "share":
        if not {"balance", "frozen_balance"} <= fields:
            return False
        for division in query.find_all(exp.Div):
            denominator = division.expression
            if not denominator.find(exp.Nullif):
                continue
            for w in denominator.find_all(exp.Window):
                keys = w.args.get("partition_by") or []
                if (
                    isinstance(w.this, exp.Sum)
                    and not w.args.get("order")
                    and all(isinstance(k, exp.Column) for k in keys)
                ):
                    return {k.name.lower() for k in keys} == set(metric.partition)
        return None


def _mapped_roles(query, expected):
    """只在同一连接的同一合取分支内配对对象类型、对象编号和业务角色。"""
    seen = set()
    for scope in traverse_scope(query):
        node = scope.expression
        if not isinstance(node, exp.Select):
            continue
        for j in node.args.get("joins") or ():
            on = j.args.get("on")
            if not on:
                continue

            def branches(term):
                if isinstance(term, exp.Paren):
                    yield from branches(term.this)
                elif isinstance(term, exp.Or):
                    yield from branches(term.this)
                    yield from branches(term.expression)
                elif isinstance(term, exp.And):
                    yield term
                    for child in _predicates(term):
                        if isinstance(child, exp.Or):
                            yield from branches(child)

            for branch in branches(on):
                codes = {}
                links = []
                for part in _predicates(branch):
                    if not isinstance(part, exp.EQ):
                        continue
                    for a, b in ((part.this, part.expression), (part.expression, part.this)):
                        if not isinstance(a, exp.Column) or not a.table:
                            continue
                        source = a.table.lower()
                        if (
                            a.name.lower() == "target_type"
                            and isinstance(b, exp.Literal)
                            and b.this.isdecimal()
                        ):
                            codes.setdefault(source, set()).add(int(b.this))
                        if (
                            a.name.lower() == "target_id"
                            and isinstance(b, exp.Column)
                            and b.table
                            and b.table.lower() != source
                            and b.name.lower() in expected
                        ):
                            links.append((source, b.name.lower()))
                for source, key in links:
                    if source not in codes:
                        continue
                    if codes[source] != {expected[key]}:
                        return False
                    seen.add(key)
    return True if seen == set(expected) else None


def _evidence(q, plan, schema, dialect, contract=None, goal=None):
    ir = plan.ir
    ops = set(ir.operations)
    cat = Catalog(schema, dialect)
    contract = contract or bind_contract(plan, Catalog(schema, dialect))
    if (
        contract
        and contract.measures
        and (q.find(exp.CTE, exp.Join, exp.Subquery) or q.find(exp.Where))
    ):
        paths = trace(q, schema, dialect)
        if paths:
            bad = conflicts(paths, contract)
            if bad:
                yield "lineage", False
            elif any(
                m.operation != "value" and (m.source, m.column) in paths.outputs
                for m in contract.measures
            ):
                yield "lineage", True
    yield from source_evidence(q, contract)
    yield from field_evidence(q, plan, schema, dialect)
    yield from structural_evidence(q, plan, contract)
    yield from grain_evidence(plan, q)
    for pred in ir.predicates:
        if pred.scope == "row":
            try:
                yield (
                    pred.field,
                    _relation_evidence(
                        q,
                        cat,
                        pred,
                        all_sources=bool(
                            pred.field == "is_deleted" and goal and "all_active" in goal.checks
                        ),
                    ),
                )
            except (ValueError, KeyError):
                yield pred.field, None
        elif pred.field == "rank":
            yield "rank", _rank_evidence(q, pred.value)
        elif pred.field == "frequency":
            yield "frequency", bool(q.find(exp.Count) and q.find(exp.Group, exp.Window)) or None
        else:
            yield pred.field, None
    if len(ir.roles) == 2:
        yield "roles", _mapped_roles(q, dict(ir.roles))
    if "month" in ops:
        if q.find(exp.Substring, exp.TimeToStr, exp.DateTrunc, exp.Month, exp.TimestampTrunc):
            yield (
                "month",
                True if re.search(r"(?i)(?:MONTH|%[mM]|yyyy-MM|,\s*7\s*\))", q.sql()) else None,
            )
        elif not q.find(exp.Anonymous) and re.search("YYYY-MM|归月|自然月", ir.text, re.I):
            yield (
                "month",
                None
                if re.search(r"(?i)month|ym\b", " ".join(c.name for c in q.find_all(exp.Column)))
                else False,
            )
    if "dense" in ops:
        yield (
            "dense",
            True
            if q.find(exp.DenseRank)
            else (False if q.find(exp.RowNumber, exp.Rank) and not q.find(exp.Distinct) else None),
        )
    if "previous_delta" in ops or "remaining" in ops:
        check = "previous_delta" if "previous_delta" in ops else "remaining"
        op = exp.Lag if check == "previous_delta" else exp.RowNumber
        aliases = {item.alias.lower() for item in q.find_all(exp.Alias) if item.find(op)}
        delta = any(
            item.this != item.expression
            and (item.find(op) or any(c.name.lower() in aliases for c in item.find_all(exp.Column)))
            for item in q.find_all(exp.Sub)
        )
        if delta:
            yield check, True
        elif q.find(op) and not q.find(exp.Neg, exp.Anonymous):
            yield check, False
        else:
            yield check, None
    if "group_baseline" in ops:
        yield (
            "group_baseline",
            bool(q.find(exp.Avg) and (q.find(exp.Window) or len(list(q.find_all(exp.Select))) > 1)),
        )
    if "running" in ops:
        yield (
            "running",
            True if any(w.find(exp.Sum, exp.Count) for w in q.find_all(exp.Window)) else None,
        )
    if "unique_group" in ops:
        proof = any(
            isinstance(test.this, exp.Count)
            and isinstance(test.this.this, exp.Distinct)
            and test.expression == exp.Literal.number(1)
            for h in q.find_all(exp.Having)
            for test in h.find_all(exp.EQ)
        )
        yield (
            "unique_group",
            True
            if proof
            else (None if q.find(exp.Subquery, exp.CTE, exp.Window, exp.Exists) else False),
        )
    if "universal" in ops:
        fee = "手续费" in ir.text and re.search("大于0|超过0|为正|都要付", ir.text)
        if fee:
            proof = any(
                isinstance(test.this, exp.Min)
                and test.expression == exp.Literal.number(0)
                and any(c.name.lower() == "fee_amount" for c in test.this.find_all(exp.Column))
                for h in q.find_all(exp.Having)
                for test in h.find_all(exp.GT)
            )
            yield (
                "universal",
                True
                if proof
                else (
                    None if q.find(exp.Case, exp.If, exp.Not, exp.Exists, exp.Subquery) else False
                ),
            )
        else:
            yield "universal", None
    if "nested_mean" in ops:
        yield "shape", len(list(q.find_all(exp.Select))) > 1 or bool(q.find(exp.Window))
    if "deduplicate_daily" in ops:
        if q.find(exp.Sum):
            yield "deduplicate_daily", _daily(q)
        elif len(list(q.find_all(exp.Select))) == 1 and not q.find(
            exp.Join, exp.Window, exp.AggFunc
        ):
            if any(c.name.lower() == "stat_date" for c in q.find_all(exp.Column)):
                yield "deduplicate_daily", bool(q.args.get("distinct") or q.args.get("group"))
    for m in ir.metrics:
        if m.operation in {"mode", "share"}:
            yield m.operation, _metric_evidence(q, m)
    if any(m.field == "total_pay_amount" for m in ir.metrics):
        fields = {c.name.lower() for c in q.find_all(exp.Column)}
        if any(
            "total_pay_amount" in cat.columns.get(x.name.lower(), {}) for x in q.find_all(exp.Table)
        ):
            yield "metric", "total_pay_amount" in fields
    distinct = {m.field for m in ir.metrics if m.operation == "distinct"}
    if distinct:
        used = {
            c.name.lower()
            for cnt in q.find_all(exp.Count)
            if isinstance(cnt.this, exp.Distinct)
            for c in cnt.this.find_all(exp.Column)
        }
        if "category_name" in used and "category_id" in distinct and "类目ID" not in ir.text:
            # 名称未必一一对应编码。仅凭表定义无法证明名称去重的正确性。
            yield "distinct", None
        elif distinct <= used:
            yield "distinct", True
        elif (
            q.find(exp.Count)
            and len(list(q.find_all(exp.Select))) == 1
            and not q.find(exp.Window, exp.Join)
        ):
            # 对已按主体唯一的维度表不能只凭缺少 DISTINCT 断定漏算。
            repeated = any(
                {"trans_no", "trans_type"} <= set(cat.columns.get(t.name.lower(), {}))
                or {"order_id", "pay_amount"} <= set(cat.columns.get(t.name.lower(), {}))
                or "refund_id" in cat.columns.get(t.name.lower(), {})
                or "target_type" in cat.columns.get(t.name.lower(), {})
                for t in q.find_all(exp.Table)
            )
            yield "distinct", False if repeated else None
        else:
            yield "distinct", None
    if n := _requested_columns(plan) or (len(ir.outputs) if len(ir.outputs) >= 3 else 0):
        yield "width", None if any(c.is_star for c in q.selects) else len(q.selects) == n
    if notes := list(_scope_conflicts(q)):
        yield "window_scope" if "窗口" in notes[0] else "aggregate_scope", False


def audit(
    plan: QueryPlan,
    result,
    schema,
    dialect,
    names,
    schemas,
    blocked,
    limit,
    contract=None,
    *,
    goal=None,
):
    """仅限普通单轮查询且初稿已通过只读和表范围检查。无证明时保持原结果。"""
    sql = result.get("sql")
    if not plan or not sql or not names or dialect not in {"mysql", "hive", "sqlite"}:
        return
    try:
        if not authorized_draft(sql, dialect, names, schemas, blocked, limit):
            return
        query = parse_one(sql, read=dialect)
        if (
            not isinstance(query, exp.Select)
            or query.find(exp.Parameter, exp.Placeholder, exp.Hint)
            or any(n.comments for n in query.walk())
        ):
            return
        valid = (result.get("validation") or {}).get("valid")
        evidence = dict(_evidence(query, plan, schema, dialect, contract, goal))
        for key, value in output_goal.evidence(query, goal, schema, dialect).items():
            if evidence.get(key) is not False:
                evidence[key] = value
        # 无效查询只读检查通过后仍须通过应用校验，不能把试算成功当作授权。
        observation = probe(schema, dialect, sql, names)
        if observation.outcome in ("binding", "window_scope", "aggregate_scope"):
            evidence[observation.outcome] = False
        if not valid:
            evidence["validation"] = False
        return Coverage(
            tuple(k for k, v in evidence.items() if v is True),
            tuple(k for k, v in evidence.items() if v is False),
            tuple(k for k, v in evidence.items() if v is None),
            observation.outcome,
            observation.columns,
        )
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
        SqlglotError,
        OverflowError,
    ):
        return


def _footprint(query):
    """对已有谓词、分组与排序保留签名。单独区分 WHERE、HAVING 和连接条件。"""
    from collections import Counter

    sources = set()
    restrictions = Counter()
    order = []
    simple_fields = set()
    grains = Counter()
    outputs = []
    for scope in traverse_scope(query):
        node = scope.expression
        if not isinstance(node, exp.Select):
            continue
        names = {
            alias.lower(): t.name.lower()
            for alias, (_, t) in scope.selected_sources.items()
            if isinstance(t, exp.Table)
        }
        sources.update(names.values())
        # 同表多次关联时，别名虽可变，左右实体不可互换。按同一层的出现顺序区分各次引用。
        counts = Counter(names.values())
        uses = Counter()
        for alias, table in names.items():
            if counts[table] > 1:
                uses[table] += 1
                names[alias] = f"{table}#{uses[table]}"
        for table, count in counts.items():
            if count > 1:
                restrictions["self_join", table, count] += 1

        def canonical(expr, owners=names, count=len(scope.selected_sources)):
            cloned = expr.copy()
            for c in cloned.find_all(exp.Column):
                k = c.table.lower()
                if not k and count == len(owners) == 1:
                    k = next(iter(owners))
                c.set("table", exp.to_identifier(owners[k]) if k in owners else None)
                c.set("this", exp.to_identifier(c.name.lower()))
            return cloned.sql()

        for clause in (
            node.args.get("where"),
            node.args.get("having"),
            *(j.args.get("on") for j in node.args.get("joins") or ()),
        ):
            if clause is None:
                continue
            for item in _predicates(
                clause.this if isinstance(clause, (exp.Where, exp.Having)) else clause
            ):
                location = (
                    "where"
                    if isinstance(clause, exp.Where)
                    else "having"
                    if isinstance(clause, exp.Having)
                    else "on"
                )
                # 内层同名字段与关联引用不能套用外层别名。无法证明等价时保留完整谓词。
                if item.find(exp.Select):
                    restrictions[location, "nested", item.sql()] += 1
                elif not item.find(exp.Window):
                    restrictions[location, canonical(item)] += 1
        for w in node.find_all(exp.Window):
            if w.find_ancestor(exp.Select) is not node:
                continue
            if isinstance(w.this, (exp.DenseRank, exp.Rank, exp.RowNumber, exp.Lag, exp.Lead)):
                # 分区键是集合，而窗口的先后顺序、相邻方向和偏移量必须保留。
                partition = tuple(sorted(canonical(x) for x in w.args.get("partition_by") or ()))
                sort = canonical(w.args["order"]) if w.args.get("order") else ""
                movement = canonical(w.this) if isinstance(w.this, (exp.Lag, exp.Lead)) else "rank"
                restrictions["window", partition, sort, movement] += 1
        if group := node.args.get("group"):
            grains.update(canonical(x) for x in group.expressions)
        if node is query:
            outputs = [canonical(x.unalias()) for x in node.selects]
            if node.args.get("order"):
                order = [canonical(x) for x in node.args["order"].expressions]
            simple_fields.update(
                c.unalias().name.lower()
                for c in node.selects
                if isinstance(c.unalias(), exp.Column)
            )
    return sources, restrictions, order, simple_fields, grains, outputs


def _row_change(old, new, missing):
    """仅补单行谓词时，去掉新谓词后必须恢复原查询树。"""
    check = new.copy()
    for node in check.find_all(exp.Select):
        removed = set()
        for container in (node, *(node.args.get("joins") or ())):
            join = isinstance(container, exp.Join)
            key = "on" if join else "where"
            clause = container.args.get(key)
            if not clause:
                continue
            keep = []
            for term in _predicates(clause if join else clause.this):
                if (
                    isinstance(term, (exp.EQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.NEQ))
                    and isinstance(term.this, exp.Column)
                    and term.this.name.lower() in missing
                    and isinstance(term.expression, exp.Literal)
                ):
                    key_name = term.this.name.lower()
                    if key_name in removed:
                        return False
                    removed.add(key_name)
                    continue
                keep.append(term)
            predicate = exp.and_(*keep) if keep else None
            container.set(key, predicate if join or not predicate else exp.Where(this=predicate))
    return old == check


def _projection_only(old, new, outputs, columns):
    """仅修列数时允许添加或删除输出，不允许改写原有列、来源、过滤或相对列序。"""
    source, target = old.copy(), new.copy()
    source.set("expressions", [])
    target.set("expressions", [])
    if source != target:
        return False
    small, large = sorted((outputs, columns), key=len)
    remaining = iter(large)
    return all(column in remaining for column in small)


def summary_preserves(original, proposed, dialect):
    """通用汇总不能抹去初稿已经限定的总体、分组和去重方式。"""
    try:
        old, new = (parse_one(s, read=dialect) for s in (original, proposed))
        if old.find(
            exp.Window,
            exp.Join,
            exp.CTE,
            exp.Subquery,
            exp.SetOperation,
            exp.Having,
            exp.Limit,
            exp.Offset,
            exp.Order,
        ):
            return False
        a, conditions, _, fields, grain, _ = _footprint(old)
        b, after, _, projected, groups, _ = _footprint(new)
        return bool(
            a
            and a == b
            and conditions <= after
            and fields <= projected
            and grain == groups
            and (not old.find(exp.Distinct) or new.find(exp.Distinct))
        )
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, SqlglotError):
        return False


def preserves(original, proposed, dialect, before):
    """重试不能为消除单项告警而换来源、忽略原有门槛、遗漏明细列或改变排序。"""
    try:
        old = parse_one(original, read=dialect)
        new = parse_one(proposed, read=dialect)
        a, conditions, ordering, fields, grain, output = _footprint(old)
        b, after, ordered, projected, groups, cols = _footprint(new)
        if set(before.missing) <= {
            "is_deleted",
            "is_churned",
            "trans_status",
            "support_tickets",
            "rfm_score",
        }:
            if (
                output != cols
                or grain != groups
                or a != b
                or not _row_change(old, new, set(before.missing))
            ):
                return False
        if set(before.missing) == {"fraction"} and (conditions != after or grain != groups):
            # 只修正比率表达式时不得筛掉分母中的记录。
            return False
        if set(before.missing) == {"width"} and not _projection_only(old, new, output, cols):
            return False
        if not a or a != b or not conditions <= after or (ordering and ordering != ordered):
            return False
        if any(old.args.get(k) != new.args.get(k) for k in ("limit", "offset")):
            return False
        if old.args.get("distinct") and not new.args.get("distinct"):
            return False

        def outer(q):
            return [(j.side, j.this.name.lower()) for j in q.find_all(exp.Join) if j.side]

        if outer(old) and outer(old) != outer(new):
            return False
        if not {"validation", "binding", "width"} & set(before.missing):
            if not fields <= projected:
                return False
            if old.find(exp.Group) and not new.find(exp.Group, exp.Window):
                return False
            if old.find(exp.Distinct) and not new.find(exp.Distinct):
                return False
        return True
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, SqlglotError):
        return False
