"""只修正能从统计要求、字段约束和查询结构共同确认的普通生成结果。"""
from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse_one
from sqlglot.errors import SqlglotError

from ..chain.aggregation_plan import AggregationPlan
from .business_conditions import _conditional_count, _conjuncts, _unique


def _unique_key(fields, key):
    column = fields.get(key)
    if not column or column.get("type_discriminator"):
        return False
    # 图谱可能只有业务键注释。“用户唯一ID”不能证明该 ID 在账户表中只出现一次。
    return _unique(fields, {key}) or bool(
        re.search(r"[（(](?:全局)?唯一(?:键)?[）)]$", column.get("column_comment") or "")
    )


def _deduplicate(query, join, key, fields):
    """仅处理 COUNT(主体键) 和针对同一主体键的条件去重计数。"""
    if join.side != "LEFT" or query.args.get("having") or not _unique_key(fields, key.name.lower()):
        return False
    group = query.args.get("group")
    if group and any(not isinstance(c, exp.Column) or c.table != key.table for c in group.expressions):
        return False
    counts = [p.unalias() for p in query.selects if isinstance(p.unalias(), exp.Count)]
    if len(counts) != 2 or len(list(query.find_all(exp.AggFunc))) != 2:
        return False
    total, subset = counts if counts[0].this == key else counts[::-1]
    if total.this != key or not isinstance(subset.this, exp.Distinct):
        return False
    conditional = _conditional_count(subset)
    if not conditional or conditional[0] != key:
        return False
    right = join.this.alias_or_name
    if {c.table for pred in conditional[1] for c in pred.find_all(exp.Column)} != {right}:
        return False
    where = query.args.get("where")
    if where and any(c.table != key.table for c in where.find_all(exp.Column)):
        return False
    total.set("this", exp.Distinct(expressions=[key.copy()]))
    return True


def _exclude_deleted(query, join, sources):
    """只补全双方共用且有 0 表示未删依据的数值标志，不覆盖已有业务条件。"""
    flag = "is_deleted"
    confirmed = False
    for fields in sources.values():
        col = fields.get(flag) or {}
        if not re.match(r"^(?:tiny|small|medium|big)?int(?:eger)?\b", col.get("column_type") or "", re.I):
            return []
        comment = col.get("column_comment") or ""
        active = re.findall(r"(?<![\d.+-])(\d+)\s*[-:：=]\s*未删", comment)
        if active == ["0"] and not re.search(r"\b0\s*[-:：=]\s*已?删", comment):
            confirmed = True
        elif re.search(r"\d", comment):
            return []
    used = [c for c in query.find_all(exp.Column) if c.name.lower() == flag]
    right = join.this.alias_or_name
    where = query.args.get("where")
    present = set()
    for clause in (join.args["on"], where.this if where else None):
        if clause is None:
            continue
        for test in _conjuncts(clause):
            if not isinstance(test, exp.EQ) or test.this not in used or test.expression != exp.Literal.number(0):
                continue
            if test.this.table == right or clause is not join.args["on"] or not join.side:
                present.add(test.this.table)
    if not (confirmed or present) or len(used) != len(present) or not present <= sources.keys():
        return []
    notes = []
    for alias in sources.keys() - present:
        test = exp.column(flag, table=alias).eq(0)
        if alias == right:
            join.set("on", exp.and_(join.args["on"], test))
        else:
            query.where(test, append=True, copy=False)
        notes.append(f"已按要求过滤 {alias}.{flag} 的逻辑删除记录。")
    return sorted(notes)


def repair_aggregate(sql: str, dialect: str, schema: dict, question: str) -> tuple[str, list[str]] | None:
    """不跨查询块、别名或多条连接猜粒度。调用方必须重新执行原有校验。"""
    if dialect not in ("mysql", "sqlite") or not question or re.search(r"已有 SQL|\bselect\b", question, re.I):
        return None
    plan = AggregationPlan.from_question(question)
    if not (plan.count_subset or plan.exclude_deleted):
        return None
    try:
        query = parse_one(sql, read=dialect)
        if not isinstance(query, exp.Select) or len(query.args.get("joins") or []) != 1:
            return None
        if query.find(exp.CTE, exp.Subquery, exp.Or, exp.Window, exp.SetOperation, exp.Hint, exp.Exists) or any(
            node.comments or (isinstance(node, exp.Identifier) and node.quoted)
            or (isinstance(node, exp.Column) and not isinstance(node.this, exp.Identifier))
            for node in query.walk()
        ):
            return None
        join = query.args["joins"][0]
        source = query.args.get("from_")
        left, right = source and source.this, join.this
        if (not all(isinstance(t, exp.Table) and isinstance(t.this, exp.Identifier)
                    and not t.alias_column_names and not t.db and not t.catalog for t in (left, right))
                or left.name.lower() == right.name.lower() or not join.args.get("on")
                or join.side not in ("", "LEFT") or join.kind not in ("", "INNER", "OUTER")):
            return None
        sources = {
            t.alias_or_name: {
                c["column_name"].lower(): c for c in schema.get("columns") or ()
                if c.get("column_name") and c.get("table_name") == t.name
            } for t in (left, right)
        }
        if len(sources) != 2 or not all(sources.values()):
            return None
        pairs = []
        for test in _conjuncts(join.args["on"]):
            if not isinstance(test, exp.EQ) or not isinstance(test.this, exp.Column):
                return None
            if isinstance(test.expression, exp.Column):
                pairs.append({c.table: c for c in (test.this, test.expression)})
            elif not isinstance(test.expression, exp.Literal) or test.this.table != right.alias_or_name:
                return None
        if len(pairs) != 1 or pairs[0].keys() != sources.keys():
            return None
        key = pairs[0][left.alias_or_name]
        notes = []
        if plan.count_subset and _deduplicate(query, join, key, sources[key.table]):
            notes.append(f"已按 {key.table}.{key.name} 去重统计总数，避免多条明细重复计入同一对象。")
        if plan.exclude_deleted:
            notes.extend(_exclude_deleted(query, join, sources))
        if notes:
            candidate = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse_one(candidate, read=dialect) == query:
                return candidate, notes
    except (SqlglotError, ValueError):
        pass
    return None
