"""用当前查询块的字段注释核对明确的枚举条件和外连接筛选位置。"""
from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse_one

from ..chain.business_intent import BusinessIntent
from .aggregate_repair import _exclude_deleted
from .business_conditions import _conjuncts


def _enum(field, label):
    """只接受一一对应的整型编码。未知或重复标签不能推定编码的大小顺序。"""
    if not re.fullmatch(r"(?:tiny|small|medium|big)?int(?:eger)?(?:\(\d+\))?(?: unsigned)?",
                        field.get("column_type") or "", re.I):
        return None
    pairs = re.findall(r"(?<![\d.+-])(\d+)\s*[-:：=]\s*([一-鿿A-Za-z]+)", field.get("column_comment") or "")
    if (len(pairs) < 2 or len(dict(pairs)) != len(pairs)
            or len({v for _, v in pairs}) != len(pairs)):
        return None
    return next((code for code, value in pairs if value == label), None)


def _level(query, fields, question):
    levels = re.findall(r"([高中低])风险", question)
    if (len(levels) != 1 or re.search(
            r"所有|全部|含在内|包括|[高中低]风险[^，。；]{0,8}(?:也要|也保留|也统计|也算|都算|都要)|占比|标记|比例|风险等级[为是]|以外|除外|之外|除去|最高|最低|较[高低]|[高中低](?:、|和|或|及|与|[中低])|[未非无不]必?是?[高中低]风险|"
            r"(?:不要|不看|不含|不是|(?<!删)除|排除|剔除|忽略|除外|过滤掉|不限|是否|包含|其中|以及|或者?|同时有)"
            r"[^，。；]{0,5}[高中低]风险|风险(?:及以上|及以下|以[上下]外?|和|或|、|占比|标记)",
            question) or query.find(exp.Or, exp.Having, exp.Case, exp.If, exp.Not)
            or any(j.side for j in query.args.get("joins") or [])):
        return None
    candidates = [(alias, name, field) for alias, cols in fields.items() for name, field in cols.items()
                  if re.search(r"风[控险]等级", field.get("column_comment") or "")]
    if len(candidates) != 1:
        return None
    alias, name, field = candidates[0]
    if any(c.name.casefold() == name.casefold() for c in query.find_all(exp.Column)):
        return None
    code = _enum(field, levels[0])
    if code is None:
        return None
    query.where(exp.column(name, table=alias).eq(exp.Literal.number(code)), copy=False)
    return f"按字段注释补充{levels[0]}风险筛选 {alias}.{name} = {code}。"


def _typed_key(query, fields, question):
    """多态标识必须与相应类型的 ID 匹配，LEFT JOIN 左表上的范围条件应限制保留行。"""
    if len(fields) != 2 or re.search(r"非用户|其他类型|全部类型|所有类型|不限定|不限|任意类型", question):
        return []
    joins = query.args.get("joins") or []
    nested = list(query.find_all(exp.Exists))
    if nested and not joins and len(nested) == 1 and isinstance(nested[0].this, exp.Select):
        inner = nested[0].this
        if (not inner.args.get("where") or inner.args.get("joins") or inner.args.get("group")
                or not inner.args.get("from_") or not isinstance(inner.args["from_"].this, exp.Table)):
            return []
        clause = inner.args["where"].this
        owner = inner.args["from_"].this.alias_or_name
        peer = query.args["from_"].this.alias_or_name
    elif not nested and len(joins) == 1 and joins[0].side == "LEFT":
        clause = joins[0].args["on"]
        owner = query.args["from_"].this.alias_or_name
        peer = joins[0].this.alias_or_name
    else:
        return []
    tests = list(_conjuncts(clause))
    if not all(isinstance(t, exp.EQ) and isinstance(t.this, exp.Column) for t in tests):
        return []
    edges = [t for t in tests if isinstance(t.expression, exp.Column)]
    if len(edges) != 1:
        return []
    edge = edges[0]
    key, target = (edge.this, edge.expression) if edge.this.table == owner else (edge.expression, edge.this)
    if owner not in fields or peer not in fields or key.table != owner or target.table != peer or not key.name.endswith("_id"):
        return []
    kind = key.name[:-3] + "_type"
    field = fields[owner].get(key.name, {})
    enum = fields[owner].get(kind, {})
    predicates = [t for t in tests if t.this == exp.column(kind, table=owner)]
    if len(predicates) != 1:
        return []
    test = predicates[0]
    entities = re.findall(r"([一-鿿]+)ID", (field.get("column_comment") or "").upper())
    names = [entity for entity in entities if entity in question and _enum(enum, entity) == test.expression.name]
    if len(names) != 1 or not isinstance(test.expression, exp.Literal) or "非" + names[0] in question:
        return []
    entity = names[0]
    candidates = [name for name, col in fields[peer].items() if name.endswith("_id")
                  and col.get("column_type") and col["column_type"] == field.get("column_type")
                  and entity in (col.get("column_comment") or "")]
    if len(candidates) != 1:
        return []
    if nested and target.name.endswith("_no") and re.search(r"持有人|所属人|所有人", question):
        target.set("this", exp.to_identifier(candidates[0]))
        return [f"已按{entity}类型将 {owner}.{key.name} 关联到 {peer}.{target.name}。"]
    if (not nested and target.name == candidates[0] and re.search(rf"从{entity}类[^，。；]{{1,12}}出发", question)
            and len(tests) == 2):
        joins[0].set("on", edge.copy())
        query.where(test.copy(), copy=False)
        return [f"将 {owner}.{kind} 条件移到 WHERE，仅保留指定对象类型。"]
    return []


def _keep_unmatched(query, join, question):
    """保留没有明细的左表行时，只移动右表唯一的未删除谓词。"""
    where = query.args.get("where")
    intent = BusinessIntent.from_question(question)
    if (not where or join.side != "LEFT" or not intent.keep_unmatched or not intent.filter_deleted
            or re.search(r"仅看|只列|只看|必须有|至少一|有未删除|仅排除|只排除|只过滤", question)):
        return []
    right = join.this.alias_or_name
    usages = [c for c in where.find_all(exp.Column) if c.table == right or not c.table]
    parts = list(_conjuncts(where.this))
    test = exp.column("is_deleted", table=right).eq(0)
    if usages != [test.this] or test not in parts or any(c.name == "is_deleted" for c in join.args["on"].find_all(exp.Column)):
        return []
    parts.remove(test)
    query.set("where", exp.Where(this=exp.and_(*parts)) if parts else None)
    join.set("on", exp.and_(join.args["on"], test))
    return [f"将 {right}.is_deleted 移到 LEFT JOIN 的 ON 中，保留无有效明细的行。"]


def _exclude_before_group(query, schema, question):
    """按主体检查“从未”，再按更粗维度分组。不能在 HAVING 中读取任意主体。"""
    group = query.args.get("group")
    having = query.args.get("having")
    if (not group or not having or "从未" not in question or "不同" not in question
            or len(query.selects) != 2 or len(query.args.get("joins") or []) != 1
            or group.expressions != [query.selects[0].unalias()] or len(list(query.find_all(exp.Subquery))) != 1):
        return []
    join = query.args["joins"][0]
    left, right = query.args["from_"].this, join.this
    if (join.side or join.kind not in ("", "INNER") or not isinstance(left, exp.Table)
            or not isinstance(right, exp.Table) or left.name == right.name):
        return []
    tests = list(_conjuncts(having.this))
    anti = [t for t in tests if isinstance(t, exp.Not) and isinstance(t.this, exp.In)]
    count = query.selects[1].unalias()
    if (len(anti) != 1 or len(tests) != 2 or not isinstance(count, exp.Count)
            or not isinstance(count.this, exp.Distinct)):
        return []
    check = anti[0]
    key, sub = check.this.this, check.this.args.get("query")
    if (not isinstance(key, exp.Column) or key.table != left.alias_or_name or key in group.expressions
            or count.this.expressions != [key] or not isinstance(sub, exp.Subquery)
            or not isinstance(sub.this, exp.Select) or not sub.this.args.get("from_")
            or not sub.this.args.get("where")
            or any(v for k, v in sub.this.args.items() if k not in ("from_", "where", "expressions", "distinct"))):
        return []
    inner = sub.this.args["from_"].this
    if (not isinstance(inner, exp.Table) or inner.name != right.name
            or any(t.db or t.catalog or t.alias_column_names for t in (left, right, inner))
            or sub.this.selects != [exp.column(key.name, table=inner.alias_or_name)]
            or any(c.table != inner.alias_or_name for c in sub.this.find_all(exp.Column))):
        return []
    nullable = [c.get("is_nullable") for c in schema.get("columns") or ()
                if c.get("table_name") in (left.name, right.name) and c.get("column_name") == key.name]
    if nullable != [False, False]:
        return []
    tests.remove(check)
    if not isinstance(tests[0], exp.GT) or tests[0].this != count or tests[0].expression != exp.Literal.number(0):
        return []
    having.set("this", tests[0].copy())
    query.where(check.copy(), copy=False)
    return [f"将 {key.sql()} 的排除条件前移到分组之前，逐个对象检查是否从未发生。"]


def repair_filters(sql, dialect, schema, question):
    if not re.search(r"风险|持有人|所属人|所有人|删除|未删|从未", question):
        return None
    query = parse_one(sql, read=dialect)
    if (not isinstance(query, exp.Select) or not query.args.get("from_")
            or query.find(exp.CTE, exp.SetOperation, exp.Window, exp.Hint, exp.Or)
            or any(n.comments or isinstance(n, exp.Identifier) and n.quoted for n in query.walk())):
        return None
    if query.find(exp.Subquery):
        if notes := _exclude_before_group(query, schema, question):
            candidate = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse_one(candidate, read=dialect) == query:
                return candidate, notes
        return None
    tables = list(query.find_all(exp.Table))
    joins = query.args.get("joins") or []
    if (not 1 <= len(tables) <= 3 or not isinstance(query.args["from_"].this, exp.Table)
            or any(t.db or t.catalog or t.alias_column_names or not isinstance(t.this, exp.Identifier) for t in tables)
            or any(not j.args.get("on") or j.method or j.side not in ("", "LEFT")
                   or j.kind not in ("", "INNER", "OUTER") for j in joins)):
        return None
    fields = {t.alias_or_name: {c["column_name"]: c for c in schema.get("columns") or ()
                               if c.get("table_name") == t.name and c.get("column_name")} for t in tables}
    if (len(fields) != len(tables) or not all(fields.values())
            or any(not isinstance(j.this, exp.Table) for j in joins)
            or any(len(fields[t.alias_or_name]) != sum(1 for c in schema.get("columns") or ()
                   if c.get("table_name") == t.name and c.get("column_name")) for t in tables)):
        return None
    notes = _typed_key(query, fields, question)
    if not query.find(exp.Exists) and len(tables) == len(joins) + 1:
        if note := _level(query, fields, question):
            notes.append(note)
        if len(joins) == 1:
            notes.extend(_keep_unmatched(query, joins[0], question))
        # 两边均明确要过滤，且只有一张表缺少过滤时沿用同一删除标志及其取值。
        if (joins and (len(joins) == 1 or not any(j.side for j in joins))
                and re.search(r"均需存在且未删|(?:排除|忽略)已删除的[^，。]{1,8}[和及与、]|未删除.{1,12}未删除"
                              r"|[和及与、]双方[^，。；]{1,8}(?:都|均)未删|排除[^，。；]{1,8}或任一[^，。；]{1,8}已删",
                              question)
                and not re.search(r"不(?:要|用|需)?(?:排除|要求|忽略)|保留已删|含已删|包括已删|仅排除|只排除"
                                  r"|不限|不论|不管|无论|是否已删|(?:仅|只)忽略", question)):
            present = {c.table for c in query.find_all(exp.Column) if c.name == "is_deleted"}
            if len(present) == len(fields) - 1:
                notes.extend(_exclude_deleted(query, joins[-1], fields))
    if notes:
        candidate = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(candidate, read=dialect) == query:
            return candidate, notes
    return None
