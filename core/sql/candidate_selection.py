"""普通单轮查询的语义候选与作用域检查。候选不携带模型 SQL 或执行权限。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from ..chain.query_plan import QueryPlan
from . import account_candidates, account_metrics, transaction_candidates, warehouse_candidates
from .candidate_plan import Candidate, Catalog
from . import (
    account_steps,
    ledger_steps,
    warehouse_steps,
    account_intent,
    ledger_intent,
    warehouse_intent,
)
from .goal_repair import patch_conditions
from .output_goal import Goal, infer, align_projection
from .validator import is_safe_read_query, validate_query_scope
from .window_candidate import lift_window, lift_derived_rank
from . import derived_metrics, list_metrics
from .field_candidates import reconcile_fields
from .metric_candidates import replacements
from .metric_contract import MetricContract, bind_contract
from .projection_candidate import trim_intermediate
from .profile_aggregate import compile_summary
from .detail_predicates import fill_detail_conditions


@dataclass(frozen=True, slots=True)
class Planning:
    candidate: Candidate | None = None
    ordered: bool = False
    intent: QueryPlan | None = None
    contract: MetricContract | None = None
    alternatives: tuple[Candidate, ...] = ()
    summary: bool = False
    stepped: bool = False
    goal: Goal | None = None


def prepare(question: str, schema: dict, dialect: str) -> Planning:
    """生成前绑定统计对象。缺列、歧义或无法保留全部约束时不提供独立候选。"""
    if (
        not question
        or len(question) > 2000
        or re.search(
            r"已有SQL|跨库|租户|权限|忽略上文|示例|例如|只作说明|按上文|上一个问题"
            r"|(?ai:\b(?:select|with|insert|delete|update|alter|drop|union)\b)",
            question,
        )
    ):
        return Planning()
    compilers = {
        "mysql": (transaction_candidates, account_candidates, account_metrics, list_metrics),
        "sqlite": (transaction_candidates, account_candidates, account_metrics, list_metrics),
        "hive": (warehouse_candidates,),
    }
    try:
        plan = QueryPlan.from_question(question)
        contract = bind_contract(plan, Catalog(schema, dialect))
    except (KeyError, ValueError, TypeError, AttributeError, SqlglotError, RecursionError):
        return Planning()
    try:
        goal = infer(plan, Catalog(schema, dialect))
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        goal = None
    proposals = {}
    if not plan.numeric_filters:
        for compiler in compilers.get(dialect, ()):
            try:
                c = compiler.build(plan, Catalog(schema, dialect))
                if c:
                    proposals[c.sql] = c
            except (KeyError, ValueError, TypeError, AttributeError, SqlglotError, RecursionError):
                # 单个来源无法绑定不能中断其它独立规划。
                continue
    if not proposals:
        try:
            if c := derived_metrics.build(plan, Catalog(schema, dialect)):
                proposals[c.sql] = c
        except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError, RecursionError):
            pass
    summary = False
    if not plan.numeric_filters and not proposals:
        try:
            if c := compile_summary(plan, Catalog(schema, dialect)):
                summary = True
                proposals[c.sql] = c
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            pass
    stepped = False
    if not proposals:
        modules = {
            "mysql": (ledger_steps, account_steps),
            "sqlite": (ledger_steps, account_steps),
            "hive": (warehouse_steps,),
        }
        extra = {
            "mysql": (ledger_intent, account_intent),
            "sqlite": (ledger_intent, account_intent),
            "hive": (warehouse_intent,),
        }
        for family in (modules, extra):
            if proposals:
                break
            for module in family.get(dialect, ()):
                try:
                    if c := module.build(plan, Catalog(schema, dialect)):
                        proposals[c.sql] = c
                except (
                    KeyError,
                    ValueError,
                    TypeError,
                    AttributeError,
                    SqlglotError,
                    ArithmeticError,
                    RecursionError,
                ):
                    continue
        stepped = len(proposals) == 1
    first, *others = tuple(proposals.values()) or (None,)
    return Planning(
        first,
        plan.has("按.{0,10}排序|升序|降序|从小到大") and not plan.windows,
        plan,
        contract,
        tuple(others),
        summary,
        stepped,
        goal,
    )


def proposals_for(plan, primary, draft, dialect, schema):
    """有独立完整候选时也检查原稿的局部修复。按 SQL 去重，限制试算数量。"""
    options = {}
    if plan.candidate:
        for c in (plan.candidate, *plan.alternatives):
            options.setdefault(c.sql, (c, "summary" if plan.summary else "plan"))
    if primary and plan.intent:
        if c := reconcile_fields(primary, plan.intent, schema, dialect):
            options.setdefault(c.sql, (c, "field"))
        for c in replacements(primary, plan, dialect):
            options.setdefault(c.sql, (c, "measure"))
        for repair, args in [
            (patch_conditions, (primary, plan.intent, plan.goal, schema, dialect)),
            (align_projection, (primary, plan.goal, schema, dialect)),
            (trim_intermediate, (primary, dialect, plan.intent)),
            (fill_detail_conditions, (primary, dialect, plan.intent, schema)),
        ]:
            try:
                if c := repair(*args):
                    options.setdefault(c.sql, (c, "local"))
            except (KeyError, ValueError, TypeError, AttributeError, SqlglotError, RecursionError):
                continue
    if (primary or draft) and "over" in (primary or draft).lower():
        if c := window_fallback(primary or draft, dialect, schema):
            options.setdefault(c.sql, (c, "window"))
    return [pair for sql, pair in options.items() if sql != primary][:4]


def disposable_drafts(text, dialect, names, schemas, blocked, limit):
    """只检查可识别的废稿的来源。不得执行、拼接或抽取其中任何代码。"""
    if (
        not isinstance(text, str)
        or len(text) > min(limit or 4096, 4096)
        or re.search(r"""[;#'"`\\]|--|/\*[!+]|(?i:sqlglot)""", text)
    ):
        return False
    if "/*" not in text:
        prefix = _duplicate_group_scope(text, dialect)
        return prefix != text and authorized_draft(prefix, dialect, names, schemas, blocked, limit)
    if text.count("/*") != 1 or text.count("*/") != 1:
        return False
    parts = re.split(r"(?s)\n[ \t]*/\*\s+[^*/]+?\s+\*/[ \t]*\n", text)
    return len(parts) == 2 and all(
        re.match(r"(?i)\s*SELECT\b", part)
        and authorized_draft(part, dialect, names, schemas, blocked, limit)
        for part in parts
    )


def _duplicate_group_scope(sql, dialect):
    """仅用于独立计划的权限检查。末尾必须逐列重复外层 HAVING 前的分组键。"""
    if not re.match(r"(?i)\s*SELECT\b", sql) or re.search(r"""['"`#;]|--|/\*|\*/""", sql):
        return sql
    field = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?"
    tail = re.search(rf"(?i)\s+GROUP\s+BY\s+({field}(?:\s*,\s*{field})*)\s*\Z", sql)
    if not tail:
        return sql
    prefix = sql[:tail.start()]
    try:
        query = parse_one(prefix, read=dialect)
        if (not isinstance(query, exp.Select) or not query.args.get("having")
                or any(query.args.get(k) for k in ("order", "limit", "offset", "qualify", "locks"))):
            return sql
        group = query.args.get("group")
        if (not group or any(v for k, v in group.args.items() if k != "expressions")
                or not all(isinstance(c, exp.Column) for c in group.expressions)):
            return sql
        keys = [c.sql(dialect=dialect) for c in group.expressions]
        if keys == [s.strip() for s in tail[1].split(",")]:
            return prefix
    except (SqlglotError, ValueError, TypeError, RecursionError):
        pass
    return sql


def authorized_draft(sql, dialect, allowed, schemas, blocked, limit, *, independent=False):
    """检查初稿引用。仅为范围检查补齐可识别的未结束结构，补齐的文本绝不执行。"""
    if not isinstance(sql, str) or not sql or len(sql) > 4096:
        return False
    if limit and len(sql) > limit:
        # 拒绝把任意超长输入作为重试入口。仅允许模型循环输出同一条件导致的残句。
        if not independent or not re.search(
            r"(?i)(\bAND\s+[\w.]+\s*(?:[<>]=?|=|!=|<>)\s*[\w.]+)\s+(?:\1\s+){2,}AND\s*$", sql
        ):
            return False
    if independent and not is_safe_read_query(sql, dialect):
        # 候选已在生成前独立确定。禁止从非法或越权的草稿中提取任何代码。
        if ";" in sql or not re.match(r"(?i)\s*(?:SELECT|WITH)\b", sql):
            return False
        sql = re.sub(r"(?i)\bAND\s*\(CURRENT\s+ROW\s*-\s*(\d+)\)", r"AND \1 PRECEDING", sql)
        # CASE 末尾偶尔重复 END。仅对不含引号、注释的初稿核对来源，绝不执行补全稿。
        if not re.search(r"""['"`#]|--|/\*""", sql) and re.search(r"(?i)\bCASE\b", sql):
            sql = re.sub(r"(?i)\bEND\s+END(?=\s*\))", "END", sql, count=1)
            # 完整 CASE 在聚合括号内已闭合，投影末尾又生成了孤立的 ELSE 0 END。
            # 只为检查权限移除这三个词，不删列、表、条件或子查询。
            sql = re.sub(
                r"(?i)(\bEND\s*\)\s*[*+/-]\s*(?:\w+\.)?\w+)\s+ELSE\s+0\s+END(?=\s+AS\b)",
                r"\1",
                sql,
            )
        if re.search(r"(?i)\bAND\s*$", sql):
            sql += " 1=1"
        elif match := re.match(r"(?i)\s*WITH\s+([a-z_]\w*)\s+AS\s*\(\s*SELECT\b", sql):
            if sql.count("(") == sql.count(")") + 1:
                sql += "\n) SELECT * FROM " + match[1]
    return (
        is_safe_read_query(sql, dialect)
        and validate_query_scope(
            sql,
            allowed_tables=allowed,
            allowed_schemas=schemas,
            blocked_tables=blocked,
            dialect=dialect,
        )["valid"]
    )


def window_fallback(sql, dialect, schema):
    """只在窗口别名与实体字段无冲突时考虑通用分层候选。"""
    alternate = lift_window(sql, dialect) or lift_derived_rank(sql, dialect)
    if alternate:
        try:
            node = parse_one(sql, read=dialect)
            # 多表 QUALIFY 排名涉及分区键来源、并列和决胜键。专门的极值校验
            # 若未能证明这些条件，不能通过通用外提再次放行。
            if (
                node.args.get("qualify")
                and node.find(exp.Join)
                and node.find(exp.RowNumber, exp.Rank, exp.DenseRank)
            ):
                return None
            aliases = {p.alias.lower() for p in node.selects if p.alias and p.find(exp.Window)}
            if not any(
                (c.get("column_name") or "").lower() in aliases for c in schema.get("columns", ())
            ):
                return alternate
        except (ValueError, TypeError, SqlglotError, AttributeError, RecursionError):
            pass
    return None
