"""只在平铺聚合中按明确的交易、明细和主体粒度修正关联。调用方须重新校验。"""
from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse, parse_one
from sqlglot.errors import SqlglotError

from ..chain.business_intent import BusinessIntent
from .join_repair import _NAME, _SCOPE, _bridge, _catalog, _owner, _same_namespace
from .metric_repair import _distinct_arg
from .validator import internal_tables


def _role(fields, pattern):
    names = [k for k, col in fields.items()
             if re.fullmatch(pattern, (col.get("column_comment") or "").strip(), re.I)]
    return names[0] if len(names) == 1 else None


_ORDER = r"订单(?:ID|编号|单号|号)"
_PAYMENT = r"(?:实付|付款|支付)(?:金)?额"
_REFUND = r"退款(?:金)?额"
_REFUND_KEY = r"退款(?:单|记录)?(?:ID|编号|单号)"
_NUMBER = re.compile(r"^(?:(?:tiny|small|medium|big)?int(?:eger)?|decimal|numeric|real|double|float)\b", re.I)
_DEDUCT = r"(?:减去?|扣除|扣掉|扣减|抵扣|[-−－])"
_PAID = r"(?:实付|支付|付款)(?:总?金额|总?额|合计)?"
# 仅支持整批订单的原额加总。缺失的时间、金额筛选或额外算术不能靠补 JOIN 恢复。
_OTHER_METRIC = re.compile(
    r"去重|重复金额|金额相同|相同金额|同额|只扣|仅扣|扣一次|仅算一次|"
    r"相反数|取反|反向|负号|绝对值|负数|小于零|低于零|平均|占比|比例|"
    r"汇总为?一行|合计为?一行|总计为?一行|只返回一|合并为?一行"
)
_RESTRICTED = re.compile(r"(?:^|_)(?:deleted|removed|archived|tenant|currency|currencycode)(?:_|$)")


def _restricted(fields):
    return any(_SCOPE.search(k) or _RESTRICTED.search(k) or col.get("type_discriminator")
               or re.search(r"逻辑删除|删除标记|租户", col.get("column_comment") or "")
               for k, col in fields.items())


def _zero_default(expr):
    if (isinstance(expr, exp.Coalesce) and len(expr.expressions) == 1
            and isinstance(expr.expressions[0], exp.Literal) and expr.expressions[0].is_number
            and re.fullmatch(r"0(?:\.0+)?", expr.expressions[0].this)):
        return expr.this
    return None


def _edge(join):
    test = join.args.get("on")
    if (join.side not in ("", "LEFT") or join.kind not in ("", "INNER", "OUTER")
            or join.method or not isinstance(test, exp.EQ)
            or not all(isinstance(c, exp.Column) for c in (test.this, test.expression))):
        return {}
    return {c.table: c.name.lower() for c in (test.this, test.expression)}


def _net_columns(metric):
    # 两种可保留原空值处理的表达式。拒绝 DISTINCT、条件聚合及额外算术。
    if isinstance(metric, exp.Sub):
        left, right = _zero_default(metric.this), _zero_default(metric.expression)
        if isinstance(left, exp.Sum) and isinstance(right, exp.Sum):
            return left.this, right.this
    if isinstance(metric, exp.Sum) and isinstance(metric.this, exp.Sub):
        return metric.this.this, _zero_default(metric.this.expression)
    return None, None


def _refund_source(query, tables, fields, aliases, payment, refund):
    """仅补一个悬空的退款列别名。候选表还须经 _bridge 检查完整路径。"""
    root, parent = aliases
    join = query.args["joins"][0]
    entity = _edge(join).get(root)
    dims = query.args["group"].expressions
    child = refund.table.lower()
    if (not child or child in {a.lower() for a in aliases} or child in tables
            or payment.table != parent or not join.side or not entity
            or not isinstance(query.selects[-1].unalias(), exp.Sub)
            or not all(c.table == root and c.name.lower() in fields[aliases[root]] for c in dims)
            or entity not in {c.name.lower() for c in dims}
            or any(refund.name.lower() in fields[t] for t in aliases.values())):
        return None
    key = _role(fields[aliases[parent]], _ORDER)
    choices = [name for name, cols in fields.items()
               if key and key == _role(cols, _ORDER) and refund.name.lower() == _role(cols, _REFUND)
               and _role(cols, _REFUND_KEY)]
    if len(choices) != 1:
        return None
    name = choices[0]
    cols = fields[name]
    primary = {field for field, meta in cols.items() if meta.get("is_primary_key")}
    if (_restricted(cols) or not _NAME.fullmatch(tables[name]["table_name"])
            or not _owner(name, primary, _role(cols, _REFUND_KEY))):
        return None
    aliases[refund.table] = name
    query.append("joins", _left_join(tables[name]["table_name"], refund.table, key, parent))
    return f"按订单关联键 {key} 和退款明细字段补入 {tables[name]['table_name']}。"


def _net(query, schema, tables, fields, aliases, dialect, question):
    intent = BusinessIntent.from_question(question)
    if (not intent.net_refunds or query.args.get("where") or intent.filter_deleted
            or _OTHER_METRIC.search(question)
            or not re.search(_PAID + _DEDUCT + r"[^，。；,;？?]{0,12}退款", question)
            or re.search(r"退款(?:总?额|金额)?" + _DEDUCT + r".{0,6}" + _PAID, question)
            or re.search(r"仅有退款|(?:只|仅)(?:计|算|列|取)|退款成功|不减|不扣|未退款不|"
                         r"(?:最近|最后|首笔|首次|部分|最大|最小|仅一).{0,4}退款|"
                         r"(?:不保留|不列|不含|过滤|剔除)(?:未|无|没)", question)):
        return None
    payment, refund = _net_columns(query.selects[-1].unalias())
    if not all(isinstance(c, exp.Column) and c.table for c in (payment, refund)):
        return None
    notes = []
    if len(query.args["joins"]) == 1:
        if not intent.include_unpaid:
            return None
        note = _refund_source(query, tables, fields, aliases, payment, refund)
        if not note:
            return None
        notes.append(note)
    first, last = query.args["joins"]
    parent, child = payment.table, refund.table
    other = next((a for a in aliases if a not in (parent, child)), None)
    if (parent not in aliases or child != last.this.alias_or_name or parent == child or not other
            or (not last.side and not intent.include_unrefunded)):
        return None
    fact, detail = fields[aliases[parent]], fields[aliases[child]]
    key = _role(fact, _ORDER)
    entity = _edge(first).get(other)
    if (not key or key != _role(detail, _ORDER) or not entity
            or not _role(detail, _REFUND_KEY)
            or payment.name.lower() != _role(fact, _PAYMENT)
            or refund.name.lower() != _role(detail, _REFUND)
            or not all(_NUMBER.match(cols[c.name.lower()].get("column_type") or "")
                       for cols, c in ((fact, payment), (detail, refund)))
            or _edge(last) != {parent: key, child: key}
            or _edge(first) != {parent: entity, other: entity}
            or _bridge(schema, tables, fields, aliases[child], aliases[other], key, entity, dialect)
            != tables[aliases[parent]]["table_name"]):
        return None
    # “保留未退款订单”仅约束订单到退款的关联，不能推导出无订单主体也保留。
    if first.this.alias_or_name == parent and (
            not first.side or not isinstance(query.selects[-1].unalias(), exp.Sub)
            or not intent.include_unpaid):
        return None
    if intent.by_order_day and not any(
            c.table == parent and (c.name.lower() == "dt" and "dt" in question.lower()
                or re.fullmatch(r"(?:下单|订单创建)(?:日|日期)", fact.get(c.name.lower(), {}).get("column_comment") or ""))
            for c in query.args["group"].expressions):
        return None
    for col in list(query.find_all(exp.Column)):
        if not col.table or col.parent in (first.args["on"], last.args["on"]):
            continue
        if col.table == child and col is not refund:
            return None
        if col.table in aliases and col.name.lower() in fields[aliases[col.table]]:
            continue
        # 维度错挂在交易表时，仅允许改到唯一持有该字段、且问句明确提及的维表。
        field = fields[aliases[other]].get(col.name.lower(), {})
        title = field.get("column_comment") or ""
        if (col.table != parent or col.name.lower() in detail or not title or title not in question
                or col not in query.args["group"].expressions):
            return None
        notes.append(f"按字段归属将 {col.sql()} 改为 {other}.{col.name}。")
        col.set("table", exp.to_identifier(other))
    source = last.this.copy()
    source.set("alias", None)
    rollup = (exp.select(exp.column(key), exp.Sum(this=exp.column(refund.name)).as_(refund.name))
              .from_(source).group_by(exp.column(key)))
    last.set("this", rollup.subquery(child))
    last.set("side", "LEFT")
    last.set("kind", None)
    notes.append(f"先按 {key} 汇总退款，再左关联，避免多笔退款重复计算支付金额。"
                 f"请确认 {aliases[parent]}.{key} 每单仅一行。")
    return list(dict.fromkeys(notes))


def _left_join(name, alias, key, left):
    table = exp.Table(this=exp.to_identifier(name), alias=exp.TableAlias(this=exp.to_identifier(alias)))
    return exp.Join(this=table, side="LEFT", on=exp.column(key, table=left).eq(exp.column(key, table=alias)))


def _event_orders(query, schema, tables, fields, aliases, dialect, question):
    if (query.args.get("where") or not re.search(r"有退款(?:记录)?的?订单数", question)
            or re.search(r"(?:没有|并非有|不是有)退款(?:记录)?的?订单数|按(?:笔|次|流水)|"
                         r"(?<!不)重复计|每笔退款.{0,5}(?:算一|计一)|退款(?:记录|流水|笔)数", question)
            or not re.search(r"(?:累计|合计|总)退款(?:金)?额", question)
            or not re.search(r"无退款.{0,10}[0零]", question)):
        return None
    root, child = aliases
    join = query.args["joins"][0]
    edge = _edge(join)
    key = _role(fields[aliases[child]], _ORDER)
    entity = edge.get(root)
    count = query.selects[-2].unalias()
    total = _zero_default(query.selects[-1].unalias())
    if (not join.side or not key or not entity or edge.get(child) != key or entity == key
            or not isinstance(count, exp.Count) or count.expressions
            or not isinstance(total, exp.Sum) or not isinstance(total.this, exp.Column)
            or total.this.table != child or total.this.name.lower() != _role(fields[aliases[child]], _REFUND)):
        return None
    record = _distinct_arg(count) or count.this
    event = _role(fields[aliases[child]], _REFUND_KEY)
    label = fields[aliases[root]].get(entity, {}).get("column_comment") or ""
    if (not isinstance(record, exp.Column) or record.table != child or not event
            or record.name.lower() not in (event, key) or label not in question or not label
            or not all(c.table == root for c in query.args["group"].expressions)
            or entity not in {c.name.lower() for c in query.args["group"].expressions}):
        return None
    middle = _bridge(schema, tables, fields, aliases[child], aliases[root], key, entity, dialect)
    if not middle or key != _role(fields[middle.lower()], _ORDER) or _restricted(fields[middle.lower()]):
        return None
    link = "order_link"
    join.set("on", exp.column(key, table=link).eq(exp.column(key, table=child)))
    query.set("joins", [_left_join(middle, link, entity, root), join])
    count.set("this", exp.Distinct(expressions=[exp.column(key, table=child)]))
    return [f"通过 {middle} 关联退款记录，按 {key} 去重统计有退款的订单，金额仍逐笔累计。"
            f"请确认 {middle}.{key} 每单仅一行。"]


def _conversion(query, schema, tables, fields, aliases, dialect, question):
    if (re.search(r"退款|无需去重|不用去重|不要求去重|按次|按笔", question)
            or not re.search(r"注册(用户|会员|客户)数[，、和及与其中]{1,5}(?:至少)?下过单的注册\1数", question)
            or not re.search(r"一次|去重|不重复", question) or query.args["joins"][0].side):
        return None
    first, second = query.selects[-2:]
    who = _distinct_arg(first.unalias())
    if (not isinstance(who, exp.Column) or _distinct_arg(second.unalias()) != who
            or who.table not in aliases or not re.search(r"regist|signup", first.alias, re.I)
            or not re.search(r"order|buyer", second.alias, re.I)):
        return None
    where = query.args.get("where")
    if where and where.this != exp.not_(who.is_(exp.Null())):
        return None
    edge = _edge(query.args["joins"][0])
    if set(edge) != aliases.keys() or len(set(edge.values())) != 1:
        return None
    key = who.name.lower()
    people = fields[aliases[who.table]]
    if (key != _role(people, r"(?:用户|客户|会员)(?:ID|编号)") or not _role(people, r"注册(?:日期|时间)")
            or key in edge.values() or not _owner(aliases[who.table],
                {k for k, col in people.items() if col.get("is_primary_key")}, key)):
        return None
    choices = []
    for name, cols in fields.items():
        order = _role(cols, _ORDER)
        primary = {k for k, meta in cols.items() if meta.get("is_primary_key")}
        if (order and key in cols and _role(cols, _PAYMENT) and _owner(name, primary, order)
                and cols[key].get("column_comment") == people[key].get("column_comment")
                and people[key].get("column_type") and people[key]["column_type"] == cols[key].get("column_type")):
            choices.append(name)
    if len(choices) != 1 or choices[0] in aliases.values():
        return None
    name = choices[0]
    table = tables[name]["table_name"]
    path = {*aliases.values(), name}
    if (not _NAME.fullmatch(table) or name in internal_tables(dialect)
            or not _same_namespace([schema, *(row for n in path for row in (tables[n], *fields[n].values()))])
            or _restricted(fields[name]) or any(k.endswith("_" + key) for k in fields[name])
            or key.rsplit("_", 1)[0] + "_type" in fields[name]
            or any(k != key and k.endswith(("_id", "_no", "_key", "_code"))
                   for k in fields[name].keys() & people.keys())
            or any((e.get(side) or "").lower() in path for e in schema.get("relationships") or ()
                   for side in ("from_table", "to_table"))):
        return None
    link = "order_link"
    query.append("joins", _left_join(table, link, key, who.table))
    _distinct_arg(second.unalias()).set("table", exp.to_identifier(link))
    return [f"左关联 {table}，按 {key} 分别去重统计注册总数和有订单的注册人数。"]


def repair_rollup(sql: str, dialect: str, schema: dict, question: str) -> tuple[str, list[str]] | None:
    question = re.sub(r"\s+", "", question or "")
    if (dialect not in {"hive", "spark", "mysql", "sqlite"} or not sql or not schema
            or not re.search(r"退款|下过单", question)
            or re.search(r"不去重|不需要|不要|不计入|排除|只统计|仅统计|仅限|成功|失败|取消|状态|租户|跨库|"
                         r"(?:只|仅)(?:看|针对|包括|考虑|展示|显示)|到账|"
                         r"最近|近[一二两三四五六七八九十\d]|[本上今昨](?:个)?(?:周|月|季|年|日|天)|"
                         r"[1-9]\d*|已有SQL|\bselect\b", question, re.I)):
        return None
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            return None
        query = statements[0]
        group, joins = query.args.get("group"), query.args.get("joins")
        if (not group or not group.expressions or not joins or len(joins) > 2
                or not query.args.get("from_") or any(v for k, v in query.args.items()
                    if k not in {"from_", "expressions", "joins", "group", "order", "where"})
                or any(v for k, v in group.args.items() if k != "expressions")
                or any(not isinstance(c, exp.Column) for c in group.expressions)
                or len(query.selects) - len(group.expressions) not in ({1} if len(joins) == 2 else {1, 2})
                or [c.unalias() for c in query.selects[:len(group.expressions)]] != group.expressions):
            return None
        if order := query.args.get("order"):
            projected = {p.alias for p in query.selects if p.alias}
            for term in order.expressions:
                column = term.this
                if (not isinstance(column, exp.Column) or (column not in group.expressions
                        and (column.table or column.name not in projected))):
                    return None
        for node in query.walk():
            if (node.comments or isinstance(node, (exp.Subquery, exp.CTE, exp.Window, exp.Hint))
                    or (isinstance(node, exp.Identifier) and (node.quoted or not _NAME.fullmatch(node.name)))
                    or (isinstance(node, exp.Column) and (node.db or node.catalog))):
                return None
        tables, fields = _catalog(schema)
        aliases = {}
        for t in [query.args["from_"].this, *(j.this for j in joins)]:
            if (not isinstance(t, exp.Table) or not isinstance(t.this, exp.Identifier)
                    or t.db or t.catalog or t.alias_column_names
                    or t.name.lower() not in fields or t.name.lower() in aliases.values()
                    or t.alias_or_name.lower() in {"order_link", *(a.lower() for a in aliases)}
                    or _restricted(fields[t.name.lower()])):
                return None
            aliases[t.alias_or_name] = t.name.lower()
        if len(list(query.find_all(exp.Table))) != len(aliases):
            return None
        args = query, schema, tables, fields, aliases, dialect, question
        if len(query.selects) == len(group.expressions) + 1:
            notes = _net(*args)
        else:
            notes = _event_orders(*args) or _conversion(*args)
        if notes:
            result = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse_one(result, read=dialect) == query:
                return result, notes
    except (SqlglotError, ValueError, TypeError, AttributeError):
        pass
    return None
