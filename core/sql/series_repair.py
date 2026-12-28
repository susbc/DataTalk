"""局部统计修正。限定单一主表、直接列和明确的口径，不替换数据源。"""
from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts


def _label(field):
    return re.split(r"[：:（(，,]", field.get("column_comment") or "")[0].strip()


def _plain(query, allowed):
    return not any(v for k, v in query.args.items() if k not in {"expressions", "from_", *allowed})


def _non_member(query, fields, question):
    """只有唯一字段的枚举注释明确给出排除对象的编码时才补筛选。"""
    words = re.findall(r"非([一-鿿]{2,8}?)类", question)
    if (len(words) != 1 or re.search(r"并非|不是|除了|除外|包括|包含|也要|不要|不含|(?:和|与|及)非", question)
            or not query.args.get("group") or len(query.selects) != 2 or query.find(exp.Exists)
            or not isinstance(query.selects[-1].unalias(), exp.Count)
            or not _plain(query, {"where", "group", "order"})):
        return None
    matches = []
    for name, field in fields.items():
        if (field.get("is_nullable") is not False
                or not re.match(r"^(?:tiny|small|big)?int(?:eger)?\b", field.get("column_type") or "", re.I)):
            continue
        comment = field.get("column_comment") or ""
        if not re.match(r"^[一-鿿]*(?:类型|类别|分类)[：:]", comment):
            continue
        entries = re.findall(r"(?:^|[：:,，;；\s])([0-9]+)\s*[-=:：]\s*([一-鿿a-zA-Z]+)", comment)
        if len(entries) < 2 or len(dict(entries)) != len(entries):
            continue
        matches.extend((name, value) for value, label in entries if label == words[0])
    if len(matches) != 1:
        return None
    name, value = matches[0]
    if any(c.name.lower() == name for c in query.find_all(exp.Column)):
        return None
    query.where(exp.column(fields[name]["column_name"]).neq(exp.Literal.number(value)), copy=False)
    return query, f"按字段注释排除{words[0]}类记录，补充条件 {name} <> {value}。"


def _expiration(query, fields, question):
    """有截止时间包括已过期的记录。仅处理永久和非空两项互补统计。"""
    if (not re.search(r"永久.{0,12}[和与及、]有(?:到期|截止|失效)时间", question)
            or re.search(r"当前|尚未|今天|现在|未到期|过期|已到期|未来|仍|有效|晚于|早于|前后|[0-9]{4}", question)
            or not query.args.get("group") or len(query.selects) != 3
            or not _plain(query, {"where", "group", "order"})):
        return None
    conditions = []
    for item in query.selects[1:]:
        agg = item.unalias()
        if not isinstance(agg, exp.Sum) or not isinstance(agg.this, exp.Case):
            return None
        case = agg.this
        if (case.this or len(case.args["ifs"]) != 1 or case.args.get("default") != exp.Literal.number(0)
                or case.args["ifs"][0].args.get("true") != exp.Literal.number(1)):
            return None
        conditions.append(case.args["ifs"][0].this)
    missing, present = conditions
    if (not isinstance(missing, exp.Is) or not isinstance(missing.this, exp.Column)
            or not isinstance(missing.expression, exp.Null) or not isinstance(present, exp.And)
            or not isinstance(present.this, exp.Not) or present.this.this != missing
            or not isinstance(present.expression, exp.GT) or present.expression.this != missing.this
            or present.expression.expression.sql(dialect="mysql").upper() not in {
                "DATE(NOW())", "NOW()", "CURRENT_DATE", "CURRENT_DATE()", "CURRENT_TIMESTAMP()",
            }):
        return None
    col = missing.this
    field = fields.get(col.name.lower(), {})
    if (not re.match(r"^(?:date|timestamp)", field.get("column_type") or "", re.I)
            or not re.search(r"NULL.{0,4}永久", field.get("column_comment") or "", re.I)
            or len([c for c in query.find_all(exp.Column) if c.name.lower() == col.name.lower()]) != 3):
        return None
    present.replace(present.this.copy())
    return query, f"按永久和有时间两类互补统计，{col.sql()} 非空即计入第二项，包含已到期记录。"


def _local_mean(query, table, fields, question):
    """同表子查询内的“列 = 表名.列”两边都绑定到了内表，需要独立别名。"""
    where = query.args.get("where")
    if (table.alias or not where or not _plain(query, {"where"})
            or len(list(query.find_all(exp.Select))) != 2 or "平均" not in question):
        return None
    outer = list(_conjuncts(where.this))
    comparisons = [c for c in outer if isinstance(c, (exp.GT, exp.LT))
                   and isinstance(c.expression, exp.Subquery)]
    if len(comparisons) != 1:
        return None
    cmp = comparisons[0]
    inner = cmp.expression.this
    if (not isinstance(inner, exp.Select) or not _plain(inner, {"where"}) or len(inner.selects) != 1
            or not inner.args.get("from_") or inner.args["from_"].this != table
            or not inner.args.get("where") or not isinstance(inner.selects[0], exp.Avg)
            or not isinstance(cmp.this, exp.Column) or inner.selects[0].this != cmp.this):
        return None
    conditions = list(_conjuncts(inner.args["where"].this))
    links = [t for t in conditions if isinstance(t, exp.EQ) and isinstance(t.this, exp.Column)
             and isinstance(t.expression, exp.Column) and t.this.name == t.expression.name
             and not t.this.table and t.expression.table == table.name]
    if len(links) != 1 or [c for c in inner.find_all(exp.Column) if c.table] != [links[0].expression]:
        return None
    key = links[0].this
    group = _label(fields.get(key.name.lower(), {}))
    metric = _label(fields.get(cmp.this.name.lower(), {}))
    if (not group or not metric or metric not in question
            or not re.search(r"(?:本|同|该|所在)" + re.escape(group) + r"的?平均", question)
            or key not in query.selects or cmp.this not in query.selects
            or set(conditions) - set(links) != set(outer) - {cmp} or table.name.lower() == "mean_rows"):
        return None
    inner.args["from_"].this.set("alias", exp.TableAlias(this=exp.to_identifier("mean_rows")))
    return query, f"为均值子查询设置独立别名，按每行所属的{group}计算{metric}平均值。"


def _ranked(query, order, partition, *, position=1, single=False, minimum=None):
    """保留候选集合及过滤条件，在外层按名次取行，避免 LIMIT 丢失并列项。"""
    names = [c.name for c in query.selects]
    if len(set(n.lower() for n in names)) != len(names) or any(
        n.lower() in {"series_pos", "series_size"} for n in names
    ):
        return None
    for clause in ("group", "having", "order", "limit", "offset"):
        query.set(clause, None)
    rank = exp.Window(
        this=exp.RowNumber() if single else exp.DenseRank(),
        over="OVER",
        partition_by=[c.copy() for c in partition],
        order=exp.Order(expressions=[c.copy() for c in order]),
    )
    query.append("expressions", rank.as_("series_pos"))
    predicate = exp.column("series_pos").eq(position)
    if minimum is not None:
        count = exp.Window(this=exp.Count(this=exp.Star(), big_int=True), over="OVER",
                           partition_by=[c.copy() for c in partition])
        query.append("expressions", count.as_("series_size"))
        predicate = exp.and_(predicate, exp.GTE(this=exp.column("series_size"), expression=minimum.copy()))
    result = exp.select(*(exp.column(n) for n in names)).from_(query.subquery("series_rows")).where(predicate)
    scope = f"按 {partition[0].sql()} 分组，" if partition else "在全部筛选结果中"
    detail = f"，仅保留至少 {minimum.this} 行的组" if minimum is not None else ""
    rule = "按指定顺序和并列条件取第一行" if single else f"取第 {position} 个不同值的所有并列行"
    return result, f"{scope}{rule}{detail}。"


def _group_peak(query, fields, terms, question):
    """组人数门槛与最高分是两项独立要求，不能按分数分组后计算人数。"""
    key, person, measure = query.selects
    condition = query.args["having"].this
    if (query.args["group"].expressions != [key, measure] or not _unique_key(fields, person.name.lower())
            or not isinstance(condition, exp.GTE) or not isinstance(condition.this, exp.Count)
            or condition.this.this != person or not isinstance(condition.expression, exp.Literal)
            or not condition.expression.is_int or not all(
                fields.get(c.name.lower(), {}).get("is_nullable") is False for c in query.selects
            )):
        return None
    # 无列注释时仅接受用户明确写出的评分标识，禁止用排序方向猜测比较字段。
    score = re.fullmatch(r"([a-z][a-z0-9]+)_score", measure.name, re.I)
    minimum = re.search(r"人数至少为?\s*([0-9]+)\s*的?组", question)
    if (not minimum or condition.expression.this != minimum[1] or not score
            or not re.search(r"最高\s*" + score[1] + r"\s*分", question, re.I)
            or "并列" not in question or not re.search(r"相同|同一组|每组", question)):
        return None
    return _ranked(query, terms[1:], [key], minimum=condition.expression)


def _rank(query, fields, question):
    order = query.args.get("order")
    if (not order or not _plain(query, {"where", "order", "limit", "offset", "group", "having"})
            or not all(isinstance(c, exp.Column) and not c.is_star and c.name.lower() in fields
                       for c in query.selects)
            or re.search(r"不(?:要|用|含|计|保留)|忽略并列|并列.{0,8}只取|不并列", question)
            or not all(isinstance(k.this, exp.Column) for k in order.expressions)):
        return None
    terms = order.expressions
    primary = terms[0].this
    field = fields.get(primary.name.lower(), {})
    label = _label(field)
    group, having = query.args.get("group"), query.args.get("having")
    limit, offset = query.args.get("limit"), query.args.get("offset")
    if group:
        if (limit or offset or len(terms) != 2 or len(query.selects) != 3
                or query.selects[0] != primary or terms[1].this != query.selects[-1]
                or not terms[1].args.get("desc")):
            return None
        if having:
            return _group_peak(query, fields, terms, question)
        metric = _label(fields.get(terms[1].this.name.lower(), {}))
        if (label and "按" + label in question and group.expressions == query.selects
                and metric and metric + "最高" in question
                and fields[terms[1].this.name.lower()].get("is_nullable") is False
                and _unique_key(fields, query.selects[1].name.lower())
                and re.search(r"并列(?:都|全部|均)保留|保留所有并列", question)):
            return _ranked(query, terms[1:], [primary])
        return None

    if (not limit or limit.expression != exp.Literal.number(1) or having
            or any(k.this.name.lower() not in fields for k in terms)):
        return None
    descending = bool(terms[0].args.get("desc"))
    if offset:
        # “第 N 个不同的值”由稠密排名确定，并要求返回这一档全部明细。
        number = re.search(r"第([一二三四五六七八九]|[1-9])个不同", question)
        if not number or not label or label not in question or len(terms) != 1 or primary not in query.selects:
            return None
        n = int(number[1]) if number[1].isdigit() else "一二三四五六七八九".index(number[1]) + 1
        if (offset.expression == exp.Literal.number(n - 1) and n > 1 and field.get("is_nullable") is False
                and re.search(r"全部|所有|列出并列", question)
                and re.search("从高到低|降序" if descending else "从低到高|升序", question)):
            return _ranked(query, terms, [], position=n)
        return None
    if (label and re.search(re.escape(label) + r"(?:编码|值)?" + ("最高" if descending else "最低"), question)
            and field.get("is_nullable") is False and re.search(r"所有并列|全部并列|并列(?:都|全部)保留", question)
            and not re.search(r"每|各|分组|按.+找|只取|只保留|全组|组内", question)):
        return _ranked(query, terms[:1], [])
    if len(terms) != 2 or len(query.selects) < 2:
        return None
    key = query.selects[0]
    partition = _label(fields.get(key.name.lower(), {}))
    tie = terms[1].this
    tie_label = _label(fields.get(tie.name.lower(), {}))
    if (not partition or "按" + partition not in question or not tie_label or tie not in query.selects
            or not _unique_key(fields, tie.name.lower())
            or field.get("is_nullable") is not False
            or not re.match(r"^(?:date|timestamp)", field.get("column_type") or "", re.I)
            or not re.search("最近|最晚" if descending else "最早", question)
            or not re.search(r"第一[笔行条]|最[早晚近]的?一[笔行条]", question)
            or not re.search(r"同一时刻|并列|相同时", question)
            or tie_label + ("最大" if terms[1].args.get("desc") else "最小") not in question):
        return None
    return _ranked(query, terms, [key], single=True)


def _latest_row(query, table, fields, schema, question):
    """仅在内外明细范围完全一致时，把全局取一条改成相关子查询逐组取一条。"""
    joins, order, group = query.args.get("joins") or [], query.args.get("order"), query.args.get("group")
    if (not _plain(query, {"joins", "where", "group", "order", "limit"}) or len(joins) != 1
            or not group or not query.args.get("where") or not order or len(order.expressions) != 1
            or query.args.get("limit") != exp.Limit(expression=exp.Literal.number(1))
            or not all(isinstance(c, exp.Column) and c.table for c in query.selects)
            or len(set(query.selects)) != len(group.expressions) or set(query.selects) != set(group.expressions)
            or not re.search(r"最近的?一[笔条行]", question)
            or re.search(r"全局|所有并列|全部并列|并列都|只取一|只返回一|仅返回一|最小|最早|含已删|不限", question)):
        return None
    join, tie = joins[0], order.expressions[0].this
    if (join.side or join.method or join.kind not in ("", "INNER") or not join.args.get("on")
            or not isinstance(tie, exp.Column) or order.expressions[0] != tie.copy().desc()):
        return None
    outer = list(_conjuncts(join.args["on"])) + list(_conjuncts(query.args["where"].this))
    tests = [t for t in outer if isinstance(t, exp.EQ) and isinstance(t.expression, exp.Subquery)]
    if len(tests) != 1 or len(list(query.find_all(exp.Subquery))) != 1:
        return None
    match = tests[0]
    inner = match.expression.this
    if (not isinstance(inner, exp.Select) or not _plain(inner, {"where"}) or not inner.args.get("from_")
            or not inner.args.get("where") or len(inner.selects) != 1
            or not isinstance(inner.selects[0], exp.Max) or not isinstance(inner.selects[0].this, exp.Column)):
        return None
    detail, source = join.this, inner.args["from_"].this
    if (not all(isinstance(t, exp.Table) and isinstance(t.this, exp.Identifier)
                and not t.db and not t.catalog and not t.alias_column_names for t in (detail, source))
            or detail.name != source.name or detail.name == table.name):
        return None
    parent, child, local = table.alias_or_name, detail.alias_or_name, source.alias_or_name
    stamp = inner.selects[0].this
    if (len({parent, child, local}) != 3 or tie.table != child or stamp.table != local
            or match.this != exp.column(stamp.name, table=child)):
        return None
    rows = [c for c in schema.get("columns") or () if c.get("table_name") == detail.name]
    cols = {c["column_name"]: c for c in rows if c.get("column_name")}
    time, number = cols.get(stamp.name, {}), cols.get(tie.name, {})
    label = _label(number)
    if (len(cols) != len(rows) or not label or not _unique_key(cols, tie.name)
            or any(c.name.lower() not in fields if c.table == parent else c.name not in cols
                   for c in query.find_all(exp.Column))
            or time.get("is_nullable") is not False or number.get("is_nullable") is not False
            or not re.match(r"^(?:date|timestamp)", time.get("column_type") or "", re.I)
            or not re.search(r"(?:并列|同一时刻|相同时)取" + re.escape(label) + "最大", question)):
        return None
    # 只接受逐项对应的明细等值过滤，主表过滤原样保留。
    inner_filters = []
    partition = False
    for test in _conjuncts(inner.args["where"].this):
        if not isinstance(test, exp.EQ) or not isinstance(test.this, exp.Column) or test.this.table != local:
            return None
        value = test.expression
        if isinstance(value, exp.Column) and value.table == parent:
            key = value.name.lower()
            name = _label(fields.get(key, {}))
            partition |= (value in query.selects and _unique_key(fields, key) and bool(name)
                          and re.search(r"(?:每个|各个|每一)" + re.escape(name), question) is not None)
        elif not isinstance(value, exp.Literal):
            return None
        inner_filters.append(exp.column(test.this.name, table=child).eq(value.copy()))
    outer.remove(match)
    outer = [t.expression.copy().eq(t.this.copy()) if isinstance(t, exp.EQ)
             and isinstance(t.expression, exp.Column) and t.expression.table == child else t for t in outer]
    if not partition or any(t not in outer for t in inner_filters):
        return None
    rest = [t for t in outer if t not in inner_filters]
    if any(not isinstance(t, exp.EQ) or not isinstance(t.this, exp.Column)
           or t.this.table != parent or not isinstance(t.expression, exp.Literal) for t in rest):
        return None
    note = f"按每组 {stamp.name} 和 {tie.name} 降序各取最近一条，移除全局行数限制。"
    if re.search(r"(?:只要|仅要|只保留|只看)未删除且", question):
        live = exp.column("is_deleted", table=parent).eq(0)
        if live not in rest:
            flag = fields.get("is_deleted", {})
            if (any(t.this.name == "is_deleted" for t in rest)
                    or not re.fullmatch(r"(?:tiny|small|big)?int(?:eger)?", flag.get("column_type") or "", re.I)
                    or not re.search(r"\b0[-:：=]未删", flag.get("column_comment") or "")
                    or exp.column("is_deleted", table=child).eq(0) not in inner_filters):
                return None
            query.where(live, copy=False)
            note += f"按要求补充 {parent}.is_deleted = 0。"
    identifier = exp.column(tie.name, table=local)
    inner.set("expressions", [identifier])
    inner.order_by(stamp.copy().desc(), identifier.copy().desc(), copy=False).limit(1, copy=False)
    match.set("this", tie.copy())
    for clause in ("group", "order", "limit"):
        query.set(clause, None)
    return query, note


def _month_intersection(sql, schema, question):
    """两个月均有记录时，兼容同一字符串日期列的紧凑格式与 ISO 日期。"""
    months = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月[和与及、]\s*(\d{1,2})\s*月", question)
    if (not months or not re.search(r"个月都|个月均", question)
            or re.search(r"格式|YYYY|不转换|不要(?:处理|转换|替换)|不替换|只匹配", question, re.I)):
        return None
    expected = {months[1] + m.zfill(2) for m in months.groups()[1:] if 1 <= int(m) <= 12}
    statements = parse(sql, read="hive")
    if len(expected) != 2 or len(statements) != 1 or not isinstance(statements[0], exp.Intersect):
        return None
    query = statements[0]
    if (not query.args.get("distinct") or any(n.comments or isinstance(n, exp.Identifier) and n.quoted
                                             for n in query.walk())):
        return None
    seen = set()
    for side in (query.this, query.expression):
        if (not isinstance(side, exp.Select) or not _plain(side, {"where"}) or not side.args.get("from_")
                or not side.args.get("where") or len(side.selects) != 1 or not isinstance(side.selects[0], exp.Column)):
            return None
        table, like = side.args["from_"].this, side.args["where"].this
        if (not isinstance(table, exp.Table) or table.db or table.catalog or table.alias_column_names
                or not isinstance(like, exp.Like) or not isinstance(like.this, exp.Column)
                or not isinstance(like.expression, exp.Literal) or not like.expression.is_string
                or not like.expression.name.endswith("%") or like.expression.name[:-1] not in expected):
            return None
        field = like.this
        if (field.name.lower() not in {"dt", "date", "stat_date", "event_date"}
                or field.name.lower() not in question.lower() or field.table not in ("", table.alias_or_name)):
            return None
        meta = [c for c in schema.get("columns") or () if c.get("table_name") == table.name
                and c.get("column_name") == field.name]
        if (len(meta) != 1 or (meta[0].get("column_type") or "").upper() != "STRING"
                or re.search(r"格式|yyyy|时间戳", meta[0].get("column_comment") or "", re.I)):
            return None
        seen.add((table.name, field.name, side.selects[0].name))
        expected.remove(like.expression.name[:-1])
        field.replace(exp.Replace(this=field.copy(), expression=exp.Literal.string("-"),
                                  replacement=exp.Literal.string("")))
    if len(seen) == 1:
        candidate = query.sql(dialect="hive", unsupported_level=ErrorLevel.RAISE)
        if parse(candidate, read="hive") == [query]:
            return candidate, ["按字符串日期的年月前缀求交集，兼容 YYYY-MM-DD 与 YYYYMMDD。请核对实际分区格式。"]
    return None


def repair_series(sql: str, dialect: str, schema: dict, question: str) -> tuple[str, list[str]] | None:
    """局部统计和排名修正。任何候选需由调用者重新执行原有全部校验。"""
    if dialect == "hive" and sql and schema and question and "个月" in question and "INTERSECT" in sql.upper():
        return _month_intersection(sql, schema, question)
    if (not sql or dialect not in {"mysql", "sqlite"} or not question or not schema
            or re.search(r"已有\s*SQL|\b(?:select|with)\b|无需|不要|不需要", question, re.I)
            or not re.search(r"平均|非|永久|并列|同一时刻|第.+不同", question)):
        return None
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            return None
        query = statements[0]
        source = query.args.get("from_")
        table = source and source.this
        group = query.args.get("group")
        if (not isinstance(table, exp.Table) or table.db or table.catalog or table.alias_column_names
                or not isinstance(table.this, exp.Identifier)
                or (group and any(v for k, v in group.args.items() if k != "expressions"))
                or query.find(exp.CTE, exp.Or, exp.Window, exp.SetOperation, exp.Hint)
                or any(node.comments or (isinstance(node, exp.Identifier) and node.quoted)
                       for node in query.walk())):
            return None
        rows = [c for c in schema.get("columns") or () if c.get("table_name") == table.name]
        fields = {c["column_name"].lower(): c for c in rows if c.get("column_name")}
        if not fields or len(fields) != len(rows):
            return None
        if query.find(exp.Join):
            change = _latest_row(query, table, fields, schema, question)
        elif query.find(exp.Subquery):
            change = _local_mean(query, table, fields, question)
        else:
            change = (_non_member(query, fields, question) or _expiration(query, fields, question)
                      or _rank(query, fields, question))
        if change:
            revised, note = change
            candidate = revised.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse(candidate, read=dialect) == [revised]:
                return candidate, [note]
    except (SqlglotError, ValueError, RecursionError):
        pass
    return None
