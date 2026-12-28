"""逐个 SELECT 核对语义约束。只提交经目录核实且可重新解析的单一候选。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from ..chain.query_contract import query_contract
from ..chain.semantic_terms import concept_text
from .filter_repair import _enum
from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .group_scope_repair import _active_filter
from .group_contract import check_group
from .join_repair import _catalog, _NAME, _same_namespace, _SCOPE
from .role_scope_repair import _deleted, _kind, _meta
from .validator import internal_tables


def _table(scope):
    source = scope.args.get("from_")
    return source.this if source and isinstance(source.this, exp.Table) else None


def _local(node, kind, scope):
    return [n for n in node.find_all(kind) if n.find_ancestor(exp.Select) is scope]


def _numeric(cols, col):
    return isinstance(col, exp.Column) and bool(
        re.match(
            r"^(?:(?:TINY|SMALL|MEDIUM|BIG)?INT(?:EGER)?|DECIMAL|NUMERIC)\b", _kind(cols, col.name)
        )
    )


def _indicator_count(node):
    """仅接受以非负整数表示的笔数，不把金额、取整或带业务系数的指标当成计数。"""
    if isinstance(node, exp.Count):
        return True
    if not isinstance(node, exp.Sum) or not isinstance(node.this, exp.Case):
        return False
    case = node.this
    return (
        not case.this
        and len(case.args["ifs"]) == 1
        and case.args["ifs"][0].args.get("true") == exp.Literal.number(1)
        and case.args.get("default") == exp.Literal.number(0)
    )


def _fractional_count(q, left, right, divisions, dialect):
    # 某些引擎中，DECIMAL 亲和性不能保证整值参与真除法。保留用户显式的
    # 精度与聚合，分子外增加小数因子，避免先做整数除法再转换。
    if not isinstance(right, exp.Count) or q.find(exp.Union, exp.Round, exp.Floor, exp.Ceil):
        return
    count = left
    if isinstance(left, exp.Cast):
        if left.args["to"].this != exp.DataType.Type.DECIMAL:
            return
        count = left.this
    if not _indicator_count(count) or count == right:
        return
    if any(d.find_ancestor(exp.Cast, exp.Round, exp.Floor, exp.Ceil) for d in divisions):
        return
    for d in divisions:
        if dialect == "sqlite" and isinstance(d.this, exp.Cast):
            d.this.set("to", exp.DataType.build("REAL", dialect=dialect))
            continue
        d.set("this", exp.Mul(this=exp.Literal.number("1.0"), expression=d.this.copy()))
    return "按计数占比保留分子与分母各自的计量范围，并在除法前将计数提升为小数。"


def _summand(node, owners):
    """同一层的 SUM 可直接求列之和，亦可按条件归零。其他表达式无法证明来源。"""
    value = node.this
    if isinstance(value, exp.Case):
        branches = value.args.get("ifs") or []
        if len(branches) != 1 or value.args.get("default") != exp.Literal.number(0):
            return None
        value = branches[0].args.get("true")
    if isinstance(value, exp.Column) and _numeric(owners.get(value.table, {}), value):
        return value
    return None


def _fraction(q, catalog, dialect):
    """投影、阈值与排序中的同一度量须同步调整。不能推断多种比率的单位。"""
    divisions = list(q.find_all(exp.Div))
    if not divisions or q.find(exp.Subquery, exp.Window, exp.CTE, exp.Exists):
        return
    ratio = divisions[0]
    if any(x != ratio or x.find_ancestor(exp.Join) for x in divisions):
        return
    if not any(c.unalias() == ratio for c in q.selects):
        return
    left, right = ratio.this, ratio.expression
    if isinstance(right, exp.Nullif) and right.expression == exp.Literal.number(0):
        right = right.this
    # DECIMAL 的计数仍可能以整数参与运算，沿用原始 CAST，仅在检查列来源时解包。
    if (
        isinstance(right, exp.Cast)
        and right.args["to"].this == exp.DataType.Type.DECIMAL
        and isinstance(right.this, exp.Count)
        and isinstance(left, exp.Sum)
    ):
        right = right.this
    refs = list(q.find_all(exp.Table))
    owners = {t.alias_or_name: catalog[t.name.lower()] for t in refs}
    if len(refs) != len(owners):
        return
    if len(refs) == 1:
        owners[""] = owners[refs[0].alias_or_name]
    if message := _fractional_count(q, left, right, divisions, dialect):
        return message
    if isinstance(left, exp.Sum):
        arg = _summand(left, owners)
        if arg is None:
            return
        if isinstance(right, exp.Sum):
            divisor = _summand(right, owners)
            if divisor is None or divisor.table != arg.table:
                return
        elif isinstance(right, exp.Count):
            item = right.this
            if isinstance(item, exp.Distinct) and len(item.expressions) == 1:
                item = item.expressions[0]
            if not isinstance(item, exp.Star) and not (
                isinstance(item, exp.Column) and item.table == arg.table
            ):
                return
        else:
            return
    elif isinstance(left, exp.Column) and isinstance(right, exp.Column):
        if (
            left.table != right.table
            or left.name == right.name
            or not all(_numeric(owners.get(c.table, {}), c) for c in (left, right))
        ):
            return
        where = q.args.get("where")
        if not where or exp.GT(
            this=right.copy(), expression=exp.Literal.number(0)
        ) not in _conjuncts(where.this):
            return
    else:
        return
    for d in divisions:
        d.set("this", exp.Mul(this=exp.Literal.number("1.0"), expression=d.this.copy()))
    return "在除法前将分子提升为小数，同步更新同一比率的输出和比较条件。"


def _confirmed(term, fields, plan, text):
    """匹配必须是问句明确指定的删除范围、枚举或数量阈值，不能移动未知业务条件。"""
    key = term.this.name.lower()
    if key == _deleted(fields):
        return (
            plan.all_scopes
            and isinstance(term, exp.EQ)
            and term.expression == exp.Literal.number(0)
        )
    if not term.expression.is_int:
        return False
    value = term.expression.this
    comment = _meta(fields, key)
    if isinstance(term, exp.EQ):
        for label in re.findall(r"\d+\s*[-:：=]\s*([一-鿿A-Za-z]+)", comment):
            if _enum(fields[key], label) == value and re.search(
                r"(?<![非不无])" + re.escape(label), text
            ):
                return True
        return False
    limits = {
        exp.GTE: "至少|大于等于|>=",
        exp.LTE: "至多|小于等于|<=",
        exp.GT: "大于|>",
        exp.LT: "小于|<",
    }
    operator = limits.get(type(term))
    if not operator or not re.fullmatch(r"[一-鿿]{2,12}", comment):
        return False
    return bool(
        re.search(re.escape(comment) + f"(?:{operator})为?" + re.escape(value) + r"(?![.\d])", text)
    )


def _optional(q, catalog, plan, text):
    """只移动可证明拒绝 NULL 的右表顶层常量比较，禁止拆 OR、跨别名或改变反连接。"""
    joins = q.args.get("joins") or ()
    left = _table(q)
    where = q.args.get("where")
    if (
        not where
        or left is None
        or len(joins) != 1
        or q.find(exp.Subquery, exp.CTE, exp.Exists, exp.Having)
    ):
        return
    join = joins[0]
    on = join.args.get("on")
    if join.side != "LEFT" or join.method or not on or not isinstance(join.this, exp.Table):
        return
    lft, rgt = left.alias_or_name, join.this.alias_or_name
    if lft.lower() == rgt.lower() or not any(
        isinstance(term, exp.EQ)
        and isinstance(term.this, exp.Column)
        and isinstance(term.expression, exp.Column)
        and {term.this.table, term.expression.table} == {lft, rgt}
        for term in _conjuncts(on)
    ):
        return
    aliases = {lft: catalog[left.name.lower()], rgt: catalog[join.this.name.lower()]}
    if any(
        col.name.lower() not in aliases.get(col.table, {})
        for clause in (on, where)
        for col in clause.find_all(exp.Column)
    ):
        return
    move, keep = [], []
    for term in _conjuncts(where.this):
        if not any(c.table == rgt for c in term.find_all(exp.Column)):
            keep.append(term)
        elif (
            isinstance(term, (exp.EQ, exp.GT, exp.LT, exp.NEQ, exp.LTE, exp.GTE))
            and isinstance(term.this, exp.Column)
            and isinstance(term.expression, exp.Literal)
        ):
            if not _confirmed(term, aliases[rgt], plan, text):
                return
            if any(c == term.this for c in on.find_all(exp.Column)):
                return
            move.append(term)
        else:
            return
    if not move:
        return
    q.set("where", exp.Where(this=exp.and_(*keep)) if keep else None)
    join.set("on", exp.and_(on, *move))
    return "保留无匹配的主体，把只依赖右表的筛选放回 LEFT JOIN 的 ON。"


def _activity(q, catalog, schema):
    """显式要求全程有效时按物理表逐作用域检查，不复用外层别名。"""
    tables, _ = _catalog(schema)
    changed = False
    for scope in q.find_all(exp.Select):
        table = _table(scope)
        if not table:
            continue
        for source, join in [(table, None), *((j.this, j) for j in scope.args.get("joins") or ())]:
            if not isinstance(source, exp.Table) or not (
                flag := _deleted(catalog[source.name.lower()])
            ):
                continue
            if join and (join.side not in ("", "LEFT") or not join.args.get("on") or join.method):
                continue
            alias = source.alias_or_name
            if any(
                c.name.lower() == flag and (c.table == alias or not c.table)
                for c in _local(scope, exp.Column, scope)
                if c.find_ancestor(exp.Where, exp.Join)
            ):
                continue
            # 只有显式指定全部作用域或两侧均有效时才能传播软删约束。
            if not _meta(catalog[source.name.lower()], flag) and not (
                flag == "is_deleted"
                and _active_filter(schema, tables, catalog, source.name.lower())
            ):
                continue
            if not any(
                c.name.lower() == flag
                and isinstance(c.parent, exp.EQ)
                and c.parent.expression == exp.Literal.number(0)
                for c in q.find_all(exp.Column)
            ):
                continue
            pred = exp.column(flag, table=alias).eq(0)
            if join:
                join.set("on", exp.and_(join.args["on"], pred))
            elif not scope.args.get("joins") and scope is not q and scope.find(exp.AggFunc):
                scope.where(pred, copy=False)
            else:
                continue
            changed = True
    if changed:
        return "逐个作用域核对未删除条件，为缺少约束的表别名补充有效性筛选。"


def _running(q, catalog):
    table = _table(q)
    group = q.args.get("group")
    if (
        not table
        or not group
        or len(group.expressions) != 1
        or q.find(exp.Window, exp.Join, exp.CTE, exp.Subquery, exp.Having, exp.Limit, exp.Offset)
    ):
        return
    date = group.expressions[0]
    fields = catalog[table.name.lower()]
    if not isinstance(date, exp.Column) or not _kind(fields, date.name).startswith("DATE"):
        return
    if not any(s.unalias() == date for s in q.selects):
        return
    changes = []
    for proj in q.selects:
        metric = proj.unalias()
        if metric == date:
            continue
        if not isinstance(metric, (exp.Sum, exp.Count)):
            return
        arg = metric.this
        if isinstance(arg, exp.Distinct):
            if (
                len(arg.expressions) != 1
                or not isinstance(arg.expressions[0], exp.Column)
                or not _unique_key(fields, arg.expressions[0].name)
            ):
                return
        elif not isinstance(arg, (exp.Column, exp.Star)):
            return
        changes.append(metric)
    if changes:
        for metric in changes:
            metric.replace(
                exp.Window(
                    this=exp.Sum(this=metric.copy()),
                    over="OVER",
                    order=exp.Order(expressions=[exp.Ordered(this=date.copy(), nulls_first=True)]),
                )
            )
        return "先按日期汇总，再按日期对每天的指标累加，避免只返回当日值。"


def _statement(sql, dialect, schema):
    statements = parse(sql, read=dialect)
    if len(statements) != 1 or not isinstance(q := statements[0], exp.Select):
        return
    if q.find(exp.SetOperation, exp.Hint, exp.Into, exp.Lateral, exp.CTE) or any(
        n.comments or isinstance(n, exp.Identifier) and n.quoted for n in q.walk()
    ):
        return
    tables, catalog = _catalog(schema)
    refs = list(q.find_all(exp.Table))
    names = {t.name.lower() for t in refs}
    if (
        not names
        or names & internal_tables(dialect)
        or any(
            not isinstance(t.this, exp.Identifier)
            or not _NAME.fullmatch(t.alias_or_name)
            or t.db
            or t.catalog
            or t.alias_column_names
            or not catalog.get(t.name.lower())
            for t in refs
        )
    ):
        return
    if any(
        _SCOPE.search(k) or info.get("type_discriminator")
        for name in names
        for k, info in catalog[name].items()
    ):
        return
    if not _same_namespace(
        [tables[n] for n in names] + [c for n in names for c in catalog[n].values()]
    ):
        return
    return q, catalog


def repair_contract(sql, dialect, schema, question):
    if not schema or not sql or dialect not in ("mysql", "sqlite", "hive"):
        return None
    plan = query_contract(question)
    if not (plan.fractional or plan.all_scopes or plan.preserve or plan.guidance()):
        return None
    try:
        source = _statement(sql, dialect, schema)
        if not source:
            return None
        q, catalog = source
        notes = []
        if result := check_group(q, catalog, plan):
            q, note = result
            notes.append(note)
        if plan.running and (note := _running(q, catalog)):
            notes.append(note)
        if plan.preserve and (note := _optional(q, catalog, plan, concept_text(question))):
            notes.append(note)
        if plan.all_scopes and (note := _activity(q, catalog, schema)):
            notes.append(note)
        integer_output = re.search(
            r"百分|取整|截断|不保留小数|省略小数|整数|舍入|四舍五入|保留.{0,4}位", question
        )
        if plan.fractional and not integer_output and (note := _fraction(q, catalog, dialect)):
            notes.append(note)
        if notes:
            candidate = q.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse(candidate, read=dialect) == [q]:
                return candidate, notes
    except (ValueError, SqlglotError, RecursionError):
        return None
    return None


def contract_warnings(sql, dialect, question):
    """对未能安全改写的冲突给出可解释提示。不能从“通过语法校验”推断业务正确。"""
    if not sql or dialect not in ("mysql", "sqlite", "hive") or not question:
        return []
    plan = query_contract(question)
    if not (
        plan.running or plan.require or plan.preserve or plan.currency or plan.scale or plan.measure
    ):
        return []
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(q := statements[0], exp.Select):
            return []
        warnings = []
        if (
            plan.running
            and q.args.get("group")
            and not q.find(exp.Window, exp.Subquery, exp.Join, exp.CTE)
        ):
            warnings.append("问句要求逐日累计，当前只有分组聚合，请核对是否遗漏此前日期。")
        if (
            plan.require
            and plan.forbid
            and not q.find(exp.Having, exp.Exists, exp.Window, exp.Subquery)
        ):
            warnings.append(
                "问句分别限制组内应有和不应有的类型，请核对能否在全部明细上验证分组资格。"
            )
        if plan.scale and q.find(exp.Div) and not q.find(exp.Sum, exp.Subquery, exp.CTE):
            warnings.append("问句要求按总体换算，请核对比率的分子和分母是否已分别求和。")
        if plan.currency and not q.find(exp.Exists, exp.Join, exp.Subquery, exp.Having):
            warnings.append("问句要求排除存在合格账户的主体，请核对是否在主体层判断不存在。")
        if plan.preserve:
            for scope in q.find_all(exp.Select):
                where = scope.args.get("where")
                if not where:
                    continue
                right = {
                    j.this.alias_or_name
                    for j in scope.args.get("joins") or ()
                    if j.side == "LEFT" and isinstance(j.this, exp.Table)
                }
                if right and any(
                    isinstance(t, (exp.EQ, exp.NEQ, exp.GT, exp.LT, exp.GTE, exp.LTE, exp.In))
                    and isinstance(t.this, exp.Column)
                    and t.this.table in right
                    for t in _conjuncts(where.this)
                ):
                    warnings.append("右表条件可能排除未匹配的主体，请核对 LEFT JOIN 的匹配范围。")
                    break
        return warnings
    except (ValueError, SqlglotError, RecursionError):
        return []
