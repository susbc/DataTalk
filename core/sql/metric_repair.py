"""在问题、元数据与同一查询块相互印证时，校正单个计数表达式。"""
from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from .aggregate_repair import _unique_key
from .business_conditions import _unique
from .join_repair import _owner, _same_namespace, _SCOPE


def _distinct_arg(node):
    if not isinstance(node, exp.Count) or node.expressions:
        return None
    arg = node.this
    if isinstance(arg, exp.Distinct) and len(arg.expressions) == 1:
        return arg.expressions[0]
    return None


def _qualifying_entities(query, sources, question):
    """先筛出拥有足够多不同对象的主体，再按属性统计主体，防止同组多人拼足阈值。"""
    group, having = query.args.get("group"), query.args.get("having")
    if (len(sources) != 2 or len(query.selects) != 2 or not group or not having
            or not query.args.get("from_") or len(query.args.get("joins") or ()) != 1
            or any(v and k != "expressions" for k,v in group.args.items())
            or not isinstance(having.this, exp.GTE) or not isinstance(having.this.expression, exp.Literal)
            or not having.this.expression.is_int or not re.fullmatch(r"[2-9]|[1-9]\d{1,4}", having.this.expression.this)):
        return None
    threshold = having.this.expression.this
    join = query.args["joins"][0]
    parent, detail = query.args["from_"].this, join.this
    dim = query.selects[0].unalias()
    who = _distinct_arg(query.selects[1].unalias())
    what = _distinct_arg(having.this.this)
    if (not all(isinstance(t, exp.Table) for t in (parent, detail)) or parent.name.lower() == detail.name.lower()
            or not all(isinstance(c, exp.Column) and not c.db and not c.catalog for c in (dim, who, what))
            or group.expressions != [dim] or dim.table != who.table or who.table != parent.alias_or_name
            or what.table != detail.alias_or_name or who.name == what.name or dim == who):
        return None
    fk = exp.column(who.name, table=what.table)
    if {join.args["on"].this, join.args["on"].expression} != {who, fk}:
        return None
    root, child = sources[who.table], sources[what.table]
    key = who.name.lower()
    primary = {k for k, f in root.items() if f.get("is_primary_key")}
    fields = [*root.values(), *child.values()]
    if (not _same_namespace(fields) or any(_SCOPE.search(k) for k in (*root, *child))
            or any(f.get("type_discriminator") for f in fields)
            or not (_unique_key(root, key) or _owner(parent.name.lower(), primary, key))
            or not child.get(key, {}).get("column_type")
            or child[key]["column_type"] != root.get(key, {}).get("column_type")):
        return None

    def label(cols, col):
        title = cols.get(col.name.lower(), {}).get("column_comment") or ""
        return re.sub(r"(?:ID|编号|编码|号|标识)(?:[（(](?:全局)?唯一[）)])?$", "", title.strip(), flags=re.I)

    subject, item, attribute = label(root, who), label(child, what), label(root, dim)
    if (not all(re.fullmatch("[一-鿿]{2,12}", s) for s in (subject, item, attribute))
            or label(child, fk) != subject or len({subject, item, attribute}) != 3):
        return None
    nums = [threshold]
    if len(threshold) == 1:
        nums.append("零一二三四五六七八九"[int(threshold)])
        if threshold == "2":
            nums.append("两")
    text = re.sub(r"\s+", "", question)
    if (re.search(r"不(?:是|按|用|同于|想)|而非|排除|剔除|没有|未曾|无须|每组至少|合起来|合并|或者|跨库|租户|否定|并非|不算|禁止|记录数|明细数", text)
            or not re.search(r"(?:筛出|筛选|找出|选出|只保留|仅保留).{0,18}(?:至少|不少于)(?:"
                             + "|".join(nums) + r")(?:个|件|种|款|本|类|项)?不同(?:的)?" + item
                             + r"(?:的)?" + subject + r".{0,6}(?:再|然后|接着)按.{0,15}" + attribute
                             + r".{0,8}(?:统计|计算|汇总).{0,8}" + subject + r"(?:的)?(?:人数|数量|总数|数)", text)):
        return None
    selected = exp.select(fk.copy()).from_(detail.copy()).group_by(fk.copy()).having(having.this.copy())
    join.set("this", selected.subquery(detail.alias_or_name))
    query.set("having", None)
    return f"按{subject}分组筛选不同{item}数达到 {threshold} 的记录，再按{attribute}统计去重{subject}数。"


def _align_count(query, sources, question):
    """阈值、返回列、字段注释和别名都指向同一对象时才采用 HAVING 的计数列。"""
    group, having = query.args.get("group"), query.args.get("having")
    if not group or not having or not isinstance(having.this, exp.GTE):
        return None
    threshold = having.this.expression
    if not isinstance(threshold, exp.Literal) or not threshold.is_int:
        return None
    projection = query.selects[-1]
    current = _distinct_arg(projection.unalias())
    target = _distinct_arg(having.this.this)
    if (not isinstance(current, exp.Column) or not isinstance(target, exp.Column)
            or current.name.lower() == target.name.lower() or not current.table or not target.table):
        return None
    dimensions = [item.unalias() for item in query.selects[:-1]]
    if dimensions != group.expressions or not all(isinstance(item, exp.Column) for item in dimensions):
        return None
    field = sources.get(target.table, {}).get(target.name.lower())
    if not field or current.name.lower() not in sources.get(current.table, {}):
        return None
    # 同时要求别名和字段注释提供独立证据，不能仅因 GROUP BY 查询用了两个不同对象就改写。
    label = re.fullmatch(
        r"([一-鿿]{2,12})\s*(?:ID|编号|编码|标识)", (field.get("column_comment") or "").strip(), re.I,
    )
    stem = re.fullmatch(r"(.+)_(?:id|key|code|no)", target.name.lower())
    if not label or not stem or projection.alias.lower() not in {stem[1] + "_count", stem[1] + "_cnt"}:
        return None
    entity = label[1]
    numeral = threshold.this
    accepted = {numeral}
    if len(numeral) == 1 and numeral in "123456789":
        accepted.add("一二三四五六七八九"[int(numeral) - 1])
    if numeral == "2":
        accepted.add("两")
    minimum = re.search(
        r"(?:至少|不少于)([0-9]+|[一二两三四五六七八九])(?:个|种|家|位)?不同(?:的)?[一-鿿]{0,6}" + entity,
        question,
    )
    if (not minimum or minimum[1] not in accepted or question.count("数") != 1
            or re.search(r"不|无|未|非|仅|除外|排除|只计", question[minimum.end():])
            or not re.search(entity + r"数(?:量)?[。！?？]?$", question[minimum.end():])):
        return None
    current.replace(target.copy())
    return f"已按问题指定的{entity}数，将去重计数列从 {current.sql()} 改为与 HAVING 一致的 {target.sql()}。"


def _entity_code(query, sources, question):
    """显示名称可能重名，明确统计不同实体时投影和阈值必须同时按实体编码去重。"""
    having = query.args.get("having")
    if (not query.args.get("group") or not having or not isinstance(having.this, exp.GTE)
            or not isinstance(having.this.expression, exp.Literal)
            or not having.this.expression.is_int or re.search(r"名称|名字|同名|按名|[非不]同名", question)):
        return None
    first, second = _distinct_arg(query.selects[-1].unalias()), _distinct_arg(having.this.this)
    if (not isinstance(first, exp.Column) or first != second or not first.name.lower().endswith("_name")
            or first.table not in sources or query.args["group"].expressions != [p.unalias() for p in query.selects[:-1]]):
        return None
    fields = sources[first.table]
    label = fields.get(first.name.lower(), {}).get("column_comment") or ""
    entity = label.removesuffix("名称")
    if (not re.fullmatch(r"[一-鿿]{2,10}", entity) or label != entity + "名称"
            or not re.search(r"不同(?:的)?" + entity + r"数", question)
            or not re.search(r"(?:至少|不少于)[零一二两三四五六七八九十0-9]+个?" + entity, question)):
        return None
    keys = [name for name, col in fields.items() if name.startswith(first.name.lower()[:-4])
            and name.endswith(("_code", "_id")) and col.get("column_comment") in (entity + "编码", entity + "ID")]
    if len(keys) != 1:
        return None
    for col in first, second:
        col.set("this", exp.to_identifier(fields[keys[0]]["column_name"]))
    return f"按 {first.sql()} 统计不同{entity}并筛选阈值，避免同名对象被合并。"


def _subset_count(query, sources, question):
    """只处理按原顺序列出的“发生过某事的人数”和“其中已满足某标志的人数”。"""
    if len(sources) != 1 or len(query.selects) != 2 or query.args.get("group") or query.args.get("having"):
        return None
    if (question.count("其中") != 1 or re.search(r"不|未|没|无|非|独立|相反|反过来", question)
            or not re.search(r"分别[是为][^，。；、]{1,18}过[^，。；、]{0,12}(人数|用户数|客户数|会员数)"
                             r"[和及与、]其中已[^，。；、]{1,12}\1[。！?？]?$", question)):
        return None
    branches = []
    for item in query.selects:
        case = _distinct_arg(item.unalias())
        if (not isinstance(case, exp.Case) or case.this or case.args.get("default")
                or len(case.args["ifs"]) != 1):
            return None
        branches.append(case.args["ifs"][0])
    first, second = branches
    key = first.args.get("true")
    if not isinstance(key, exp.Column) or second.args.get("true") != key:
        return None
    alias, fields = next(iter(sources.items()))
    if not _unique(fields, {key.name.lower()}):
        return None
    # 事件次数 > 0 在前，布尔标志 = 1 在后。顺序不明或条件已包含交集时不处理。
    if (not isinstance(first.this, exp.GT) or first.this.expression != exp.Literal.number(0)
            or not isinstance(second.this, exp.EQ) or second.this.expression != exp.Literal.number(1)):
        return None
    count, flag = first.this.this, second.this.this
    if not all(isinstance(c, exp.Column) and c.table in ("", alias) and c.name.lower() in fields
               for c in (key, count, flag)) or len({c.name.lower() for c in (key, count, flag)}) != 3:
        return None
    count_type = fields[count.name.lower()].get("column_type") or ""
    flag_type = fields[flag.name.lower()].get("column_type") or ""
    if (not re.match(r"^(?:small|medium|big)?int(?:eger)?\b", count_type, re.I)
            or not re.match(r"^(?:tinyint|bool(?:ean)?|bit)\b", flag_type, re.I)
            or not flag.name.lower().startswith(("is_", "has_"))):
        return None
    second.set("this", exp.and_(first.this, second.this))
    return f"已按“其中”限定第二项的统计范围，同时要求 {first.this.sql()} 和 {flag.sql()} = 1。"


def repair_metric(sql: str, dialect: str, schema: dict, question: str) -> tuple[str, list[str]] | None:
    """只改已校验的简单查询。调用方须对返回的 SQL 再做一次完整校验。"""
    if (dialect not in {"mysql", "sqlite", "hive"} or not question or not schema or not sql
            or re.search(r"已有 SQL|\bselect\b|不要|不需要|无需|不去重", question, re.I)
            or not re.search(r"其中|至少|不少于", question)):
        return None
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            return None
        query = statements[0]
        if (not query.selects or len(list(query.find_all(exp.AggFunc))) != 2
                or query.find(exp.Subquery, exp.CTE, exp.Window, exp.Hint, exp.Exists, exp.Or)
                or any(node.comments or (isinstance(node, exp.Identifier) and node.quoted)
                       for node in query.walk())
                or any(value for key, value in query.args.items()
                       if key not in {"expressions", "from_", "joins", "group", "having"})):
            return None
        if any(j.side or j.kind not in {"", "INNER"} or not isinstance(j.args.get("on"), exp.EQ)
               for j in query.args.get("joins") or ()):
            return None
        sources = {}
        for table in query.find_all(exp.Table):
            if (not isinstance(table.this, exp.Identifier) or table.db or table.catalog
                    or table.alias_column_names or table.alias_or_name in sources):
                return None
            fields = [c for c in schema.get("columns") or () if c.get("table_name") == table.name]
            columns = {c["column_name"].lower(): c for c in fields if c.get("column_name")}
            if not columns or len(columns) != len(fields):
                return None
            sources[table.alias_or_name] = columns
        note = (_qualifying_entities(query, sources, question) or _subset_count(query, sources, question) or _align_count(query, sources, question)
                or _entity_code(query, sources, question))
        if note:
            result = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse(result, read=dialect) == [query]:
                return result, [note]
    except (SqlglotError, ValueError):
        pass
    return None
