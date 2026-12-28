"""仅修正可由原有条件计数、字段含义与全组输出共同证明的范围冲突。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from ..chain.group_scope import group_plan
from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .filter_repair import _enum
from .join_repair import _catalog, _same_namespace, _SCOPE
from .metric_repair import _distinct_arg
from .series_repair import _label, _plain


def _condition(agg):
    if not isinstance(agg, (exp.Sum, exp.Count)) or agg.expressions:
        return None
    case = agg.this
    if not isinstance(case, exp.Case) or case.this or len(case.args["ifs"]) != 1:
        return None
    branch = case.args["ifs"][0]
    if branch.args.get("true") != exp.Literal.number(1):
        return None
    default = case.args.get("default")
    if not default or isinstance(agg, exp.Sum) and default == exp.Literal.number(0):
        return branch.this.unnest()
    return None


def _exists(test):
    if (
        isinstance(test, exp.GT)
        and test.expression == exp.Literal.number(0)
        or isinstance(test, exp.GTE)
        and test.expression == exp.Literal.number(1)
    ):
        return _condition(test.this)
    return None


def _total(agg, cols):
    return (
        isinstance(agg, exp.Count)
        and not agg.expressions
        and (
            isinstance(agg.this, exp.Star)
            or isinstance(agg.this, exp.Column)
            and cols[agg.this.name].get("is_nullable") is False
        )
    )


def _subset(q, cols, question, total, subset, parts):
    condition = _condition(subset)
    if (
        not _total(total, cols)
        or not isinstance(condition, exp.EQ)
        or not isinstance(condition.this, exp.Column)
        or not isinstance(condition.expression, exp.Literal)
    ):
        return None
    col = condition.this
    meta = cols[col.name]
    labels = re.findall(r"\d+\s*[-=:：]\s*([一-鿿]{1,8})", meta.get("column_comment") or "")
    match = [
        s
        for s in labels
        if _enum(meta, s) == condition.expression.name
        and re.search(r"(?:发生|出现|有)过" + s, question)
        and re.search(s + r"(?:笔数|条数|次数)", question)
    ]
    if len(match) != 1:
        return None
    having = q.args.get("having")
    if having and _exists(having.this) != condition:
        return None
    scoped = [p for p in parts if any(c.name == col.name for c in p.find_all(exp.Column))]
    if len(scoped) > 1 or not scoped and having:
        return None
    if scoped and scoped[0] != condition:
        # “等待不算失败”只限定子集，不能从分母删除等待记录。
        pred = scoped[0]
        if (
            not isinstance(pred, exp.NEQ)
            or pred.this != col
            or not isinstance(pred.expression, exp.Literal)
            or not any(
                _enum(meta, word) == pred.expression.name
                for word in re.findall(r"([一-鿿]{1,8})不算" + match[0], question)
            )
        ):
            return None
    if scoped:
        parts.remove(scoped[0])
    if not having:
        q.set(
            "having", exp.Having(this=exp.GT(this=subset.copy(), expression=exp.Literal.number(0)))
        )
    return "按条件计数筛选出现过指定事件的组，全部有效明细仍参与总数统计。"


def _multiple(q, cols, question, first, last, parts):
    having = q.args.get("having")
    if not having:
        return None
    conditions = [_exists(t) for t in _conjuncts(having.this)]
    if len(conditions) != 2 or not all(
        isinstance(t, (exp.Is, exp.EQ, exp.GT)) and isinstance(t.this, exp.Column)
        for t in conditions
    ):
        return None
    eq = next((t for t in conditions if isinstance(t, exp.EQ)), None)
    if not eq or not isinstance(eq.expression, exp.Literal) or not eq.expression.is_int:
        return None
    other = conditions[1] if eq is conditions[0] else conditions[0]
    meta = cols[eq.this.name]
    label = _label(meta)
    if not label:
        return None
    if isinstance(other, exp.GT):
        # 同一金额字段的正值、零值分别需要出现，不能先删掉其中一类。
        stem = label.removesuffix("金额")
        if (
            other.this != eq.this
            or eq.expression != exp.Literal.number(0)
            or other.expression != eq.expression
            or not stem
            or not label.endswith("金额")
            or not isinstance(first, exp.Sum)
            or not isinstance(first.this, exp.Column)
            or _condition(last) != eq
            or not re.search(
                r"正金额" + re.escape(stem) + "|" + re.escape(stem) + r"金额为正", question
            )
            or not re.search(re.escape(stem) + r"(?:金)?额为[零0]", question)
        ):
            return None
    elif isinstance(other, exp.Is) and isinstance(other.expression, exp.Null):
        if (
            not re.search(
                r"NULL.{0,4}永久", cols[other.this.name].get("column_comment") or "", re.I
            )
            or not re.search(r"永久|(?:没有|无)(?:到期时间|有效期)|永不过期", question)
            or not _total(first, cols)
            or not isinstance(last, exp.Min)
            or not re.search(
                re.escape(label) + r"(?:编码)?为" + eq.expression.name + r"(?!\d)", question
            )
            or not re.search(r"(?:最低|最小)的?" + re.escape(label), question)
        ):
            return None
        case = last.this
        if isinstance(case, exp.Case):
            default = case.args.get("default")
            if (
                case.this
                or len(case.args["ifs"]) != 1
                or case.args["ifs"][0].this != other
                or case.args["ifs"][0].args.get("true") != exp.Literal.number(0)
                or not isinstance(default, exp.Column)
                or default.name != eq.this.name
                or re.search(r"记为|按零|算作|视为|填零", question)
            ):
                return None
            last.set("this", eq.this.copy())
        elif last.this != eq.this:
            return None
    else:
        return None
    affected = {eq.this.name, other.this.name}
    scoped = [p for p in parts if any(c.name in affected for c in p.find_all(exp.Column))]
    if not parts:
        return "保留原有分组资格条件。"
    if len(scoped) == 2 and set(scoped) == set(conditions):
        if not re.search(r"(?:一条|同一).{0,8}同时满足", question):
            return None
        for predicate in scoped:
            parts.remove(predicate)
        return "按组分别检查两项存在条件，允许同一条记录满足两项，统计范围保留该组全部有效记录。"
    if len(scoped) != 1:
        return None
    test = scoped[0]
    if test not in conditions and not (
        isinstance(test, exp.Or) and {test.this, test.expression} == set(conditions)
    ):
        return None
    parts.remove(test)
    return "两个条件均由 HAVING 独立判断，取消明细上的重复限制，按入选组的全部记录计算指标。"


def _constant(q, fields, question):
    if len(fields) != 2 or not q.args.get("having"):
        return None
    left, right = fields
    join = q.args["joins"][0]
    edge = join.args.get("on")
    tests = list(_conjuncts(q.args["having"].this))
    count = q.selects[-1].unalias()
    if len(tests) == 2:
        # 内连接组已至少有一行，原有非空计数条件保留。
        tests = [
            t
            for t in tests
            if not (
                isinstance(t, exp.GT) and t.this == count and t.expression == exp.Literal.number(0)
            )
        ]
    if len(tests) != 1:
        return None
    test = tests[0]
    col = _distinct_arg(test.this) if isinstance(test, exp.EQ) else None
    if (
        join.side
        or join.kind not in ("", "INNER")
        or join.method
        or not isinstance(edge, exp.EQ)
        or not all(isinstance(c, exp.Column) for c in (edge.this, edge.expression))
        or {edge.this.table, edge.expression.table} != fields.keys()
        or edge.this.name != edge.expression.name
        or not _unique_key(fields[left], edge.this.name)
        or not isinstance(col, exp.Column)
        or col.table != right
        or test.expression != exp.Literal.number(1)
        or fields[right][col.name].get("is_nullable") is not False
    ):
        return None
    label = _label(fields[right][col.name])
    dims = q.args["group"].expressions
    subjects = [d for d in dims if d != col]
    projected = [s.unalias() for s in q.selects[:-1]]
    if (
        not label
        or not re.search(
            r"(?:同一个|同一种|相同的?|始终只(?:用|使用|有)一[个种])" + re.escape(label), question
        )
        or len(dims) < 2
        or len(subjects) != len(dims) - 1
        or len(set(projected)) != len(projected)
        or len(set(dims)) != len(dims)
        or not set(dims) <= set(projected)
        or not all(isinstance(p, exp.Column) and p.table == left for p in projected if p != col)
        or q.find(exp.Or)
        or not all(c.table == left for c in subjects)
        or edge.this.name not in {c.name for c in subjects}
        or not _total(count, fields[right])
        or isinstance(count.this, exp.Column)
        and count.this.table != right
        or any(c.name == col.name for c in q.args["where"].find_all(exp.Column))
    ):
        return None
    # 已确认主体关联键唯一，其余主表属性由该键确定。显式补齐分组以兼容严格 SQL。
    q.args["group"].set("expressions", [p.copy() for p in projected if p != col])
    projected[projected.index(col)].replace(exp.Min(this=col.copy()))
    return "只按主体分组，先判断明细字段只有一个不同值，再用 MIN 显示该值。"


def _detail_count(q, fields):
    """投影及冗余的非空检查必须计数同一个明细唯一键，不动 WHERE 或连接条件。"""
    if len(fields) != 2:
        return None
    left, right = fields
    count = q.selects[-1].unalias()
    if not isinstance(count, exp.Count) or not isinstance(count.this, exp.Column):
        return None
    col = count.this
    if (
        col.table != left
        or col.name in fields[left]
        or not _unique_key(fields[right], col.name)
        or fields[right][col.name].get("is_nullable") is not False
    ):
        return None
    refs = [c for c in q.find_all(exp.Column) if c == col]
    if not all(
        c.parent == count and not c.find_ancestor(exp.Where, exp.Join, exp.Group) for c in refs
    ):
        return None
    for ref in refs:
        ref.set("table", exp.to_identifier(right))
    return f"按字段归属使用明细唯一键 {right}.{col.name} 计数。"


def _active_filter(schema, tables, catalog, name):
    """只有同库同类型的布尔删除标志枚举一致时才沿用约定。"""
    key = "is_deleted"
    info = catalog[name].get(key, {})
    dtype = info.get("column_type") or ""
    if info.get("is_nullable") is not False or not re.fullmatch(
        r"(?:tiny|small)?int(?:eger)?", dtype, re.I
    ):
        return False
    evidence = False
    for table, cols in catalog.items():
        field = cols.get(key, {})
        if (
            field.get("column_type") != dtype
            or field.get("is_nullable") is not False
            or not _same_namespace([schema, tables[name], info, tables[table], field])
        ):
            continue
        comment = field.get("column_comment") or ""
        if not comment:
            continue
        pairs = re.findall(r"(\d+)\s*[-:=：]\s*(未删|已删)", comment)
        if sorted(pairs) != [("0", "未删"), ("1", "已删")]:
            return False
        evidence = True
    return evidence


def repair_group_scope(sql, dialect, schema, question):
    plan = group_plan(question)
    if not plan.guidance() or dialect not in {"mysql", "hive", "sqlite"} or not schema or not sql:
        return None
    try:
        stmts = parse(sql, read=dialect)
        if len(stmts) != 1 or not isinstance(stmts[0], exp.Select):
            return None
        q = stmts[0]
        group = q.args.get("group")
        if (
            not _plain(q, {"where", "group", "joins", "having", "order"})
            or not group
            or not q.args.get("from_")
            or (not q.args.get("where") and not (plan.active_only and plan.multiple))
            or any(v for k, v in group.args.items() if k != "expressions")
            or not all(isinstance(c, exp.Column) for c in group.expressions)
            or q.find(exp.Subquery, exp.Window, exp.Exists, exp.Hint)
            or any(n.comments or isinstance(n, exp.Identifier) and n.quoted for n in q.walk())
        ):
            return None
        if order := q.args.get("order"):
            stable = [
                d
                for d in group.expressions
                if not plan.constant or d.table == q.args["from_"].this.alias_or_name
            ]
            if not all(key.this in stable for key in order.expressions):
                return None
        tables, catalog = _catalog(schema)
        sources = [q.args["from_"].this, *(j.this for j in q.args.get("joins") or [])]
        if not all(
            isinstance(t, exp.Table)
            and not t.db
            and not t.catalog
            and not t.alias_column_names
            and t.name.lower() in catalog
            for t in sources
        ):
            return None
        fields = {t.alias_or_name: catalog[t.name.lower()] for t in sources}
        root = sources[0].alias_or_name
        extra = _detail_count(q, fields) if plan.constant else None
        if (
            len(fields) != len(sources)
            or len({t.name.lower() for t in sources}) != len(sources)
            or any(
                _SCOPE.search(k) or c.get("type_discriminator")
                for cols in fields.values()
                for k, c in cols.items()
            )
            or any(
                c.db
                or c.catalog
                or c.name not in fields.get(c.table or (root if len(fields) == 1 else ""), {})
                for c in q.find_all(exp.Column)
            )
        ):
            return None
        if plan.constant:
            note = _constant(q, fields, question)
        else:
            if (
                len(fields) != 1
                or len(q.selects) != 3
                or group.expressions != [q.selects[0].unalias()]
                or re.search(
                    r"分别两|不同记录|不同的记录|不包括|限定|仅限|租户|仅计|排除.*状态|"
                    r"不计入|不参与|不统计|剔除|仅看符合|只看符合|独立两|互斥|或",
                    question,
                )
            ):
                return None
            parts = list(_conjuncts(q.args["where"].this)) if q.args.get("where") else []
            method = _multiple if plan.multiple else _subset
            note = method(
                q, fields[root], question, q.selects[1].unalias(), q.selects[2].unalias(), parts
            )
            if (
                note
                and plan.active_only
                and not any(c.name == "is_deleted" for c in q.find_all(exp.Column))
            ):
                if not _active_filter(
                    schema, tables, catalog, sources[0].name.lower()
                ) or re.search(r"含已删|保留已删|仅排除|只排除|不论|不限", question):
                    return None
                parts.append(exp.column("is_deleted", table=root).eq(0))
                extra = "依据同库同类型逻辑删除标志的枚举，限定 is_deleted = 0，请核对该表编码。"
            if note:
                q.set("where", exp.Where(this=exp.and_(*parts)) if parts else None)
        if note:
            result = q.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse(result, read=dialect) == [q]:
                return result, [note, extra] if extra else [note]
    except (SqlglotError, ValueError, TypeError, AttributeError, KeyError):
        pass
    return None
