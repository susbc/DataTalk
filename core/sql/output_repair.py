"""保留主体和结果类型的局部校正。仅处理已完成绑定的单一查询块。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from ..chain.output_plan import output_plan
from .business_conditions import _conjuncts
from .join_repair import _SCOPE, _catalog, _same_namespace
from .role_scope_repair import _deleted
from .series_repair import _plain


def _numeric_flag(query):
    # 不能让共享列上的谓词、其他投影或聚合内的 CASE 一起发生类型变化。
    cases = [item.unalias() for item in query.selects if isinstance(item.unalias(), exp.Case)]
    if len(cases) != 1:
        return
    case = cases[0]
    if len(case.args["ifs"]) != 1:
        return
    values = [case.args["ifs"][0].args["true"], case.args.get("default")]
    if not all(isinstance(v, exp.Literal) and v.is_string for v in values) or {
        v.this for v in values
    } != {"0", "1"}:
        return
    copies = list(query.find_all(exp.Case))
    if any(
        c != case or not isinstance(c.parent, (exp.Alias, exp.Group, exp.Select, exp.Ordered))
        for c in copies
    ):
        return
    for c in copies:
        branch = c.args["ifs"][0]
        branch.set("true", exp.Literal.number(branch.args["true"].this))
        c.set("default", exp.Literal.number(c.args["default"].this))
    return "将同一标记的投影和分组分支统一为数值 0、1，保留判断条件的原始类型。"


def _right_filters(query, schema, question, plan):
    """只移动 WHERE 顶层合取项。反连接必须留下右表非空键的 IS NULL。"""
    joins = query.args.get("joins") or []
    if len(joins) != 1 or not query.args.get("where") or not query.args.get("from_"):
        return
    join = joins[0]
    on = join.args.get("on")
    if (
        join.side != "LEFT"
        or join.method
        or not on
        or join.kind not in ("", "OUTER")
        or schema.get("relationships")
        or re.search(
            r"跨库|租户|只要匹配|只保留匹配|保留已删|包括已删|含已删除|不排除已删|允许已删|只排除|仅排除|不限制删除",
            question,
        )
    ):
        return
    root, peer = query.args["from_"].this, join.this
    if not all(
        isinstance(t, exp.Table) and not (t.db or t.catalog or t.alias_column_names)
        for t in (root, peer)
    ):
        return
    left, right = root.alias_or_name, peer.alias_or_name
    if left.lower() == right.lower():
        return
    tables, fields = _catalog(schema)
    sources = {t.alias_or_name: fields.get(t.name.lower()) for t in (root, peer)}
    if (
        not all(sources.values())
        or any(_SCOPE.search(k) for source in sources.values() for k in source)
        or not _same_namespace(
            [tables[t.name.lower()] for t in (root, peer)]
            + [c for source in sources.values() for c in source.values()]
        )
    ):
        return
    # 不改变复合匹配条件本身（例如两个角色的 OR），新条件附在整个 ON 外面。
    if not any(
        isinstance(t.this, exp.Column)
        and isinstance(t.expression, exp.Column)
        and {t.this.table, t.expression.table} == {left, right}
        for t in on.find_all(exp.EQ)
    ):
        return
    where = query.args["where"]
    if any(
        c.table not in sources or c.name.lower() not in sources[c.table] or c.db or c.catalog
        for clause in (where, on)
        for c in clause.find_all(exp.Column)
    ):
        return
    parts = list(_conjuncts(where.this))
    right_parts = [t for t in parts if any(c.table == right for c in t.find_all(exp.Column))]
    moves = []
    if plan.only_absent:
        sentinels = [
            p
            for p in right_parts
            if isinstance(p, exp.Is)
            and isinstance(p.expression, exp.Null)
            and isinstance(p.this, exp.Column)
            and sources[right][p.this.name.lower()].get("is_nullable") is False
        ]
        if len(sentinels) != 1 or any(
            c.table == right for s in query.selects for c in s.find_all(exp.Column)
        ):
            return
        moves = [t for t in right_parts if t not in sentinels]
        if not moves or not all(
            isinstance(t, exp.EQ)
            and isinstance(t.this, exp.Column)
            and t.this.table == right
            and isinstance(t.expression, exp.Literal)
            for t in moves
        ):
            return
        if any(
            c.name.lower() in {m.this.name.lower() for m in moves}
            for c in on.find_all(exp.Column)
            if c.table == right
        ):
            return
    elif plan.keep_zero:
        # 未命中仍计零时，单独核对两侧明确的有效性要求，不能添加无依据的删除条件。
        flag = _deleted(sources[right])
        if (
            not flag
            or _deleted(sources[left]) != flag
            or not query.args.get("group")
            or not query.find(exp.Count)
            or not query.find(exp.Case)
            or not re.search(
                r"(?:未删|排除已删|忽略已删).*(?:未删|排除已删|忽略已删)", question, re.S
            )
            or exp.column(flag, table=left).eq(0) not in parts
            or any(c.name.lower() == flag and c.table == right for c in on.find_all(exp.Column))
        ):
            return
        valid = exp.column(flag, table=right).eq(0)
        if right_parts and right_parts != [valid]:
            return
        moves = [valid]
    if moves:
        kept = [t for t in parts if t not in moves]
        query.set("where", exp.Where(this=exp.and_(*kept)) if kept else None)
        join.set("on", exp.and_(on, *moves))
        return "将右表匹配条件限定在左连接的 ON 中，保留没有有效匹配的主体。"


def repair_output(sql, dialect, schema, question):
    plan = output_plan(question)
    if not (sql and schema and (plan.numeric_flag or plan.keep_zero or plan.only_absent)):
        return None
    try:
        stmts = parse(sql, read=dialect)
        if len(stmts) != 1 or not isinstance(q := stmts[0], exp.Select):
            return None
        if (
            not _plain(q, {"joins", "where", "group", "order", "having"})
            or q.find(exp.Subquery, exp.Exists, exp.Window, exp.Hint)
            or len(list(q.find_all(exp.Select))) != 1
            or any(n.comments or isinstance(n, exp.Identifier) and n.quoted for n in q.walk())
        ):
            return None
        notes = []
        if plan.numeric_flag and (note := _numeric_flag(q)):
            notes.append(note)
        if (plan.keep_zero or plan.only_absent) and (
            note := _right_filters(q, schema, question, plan)
        ):
            notes.append(note)
        if notes:
            fixed = q.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse(fixed, read=dialect) == [q]:
                return fixed, notes
    except (KeyError, ValueError, SqlglotError, TypeError, AttributeError, RecursionError):
        pass
    return None
