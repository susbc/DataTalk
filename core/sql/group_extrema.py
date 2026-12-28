"""按组保留最大值的全部明细，仅处理单个主体与唯一明细的内连接。"""
from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse, parse_one
from sqlglot.errors import SqlglotError

from ..chain.business_intent import BusinessIntent
from .aggregate_repair import _exclude_deleted, _unique_key
from .business_conditions import _conjuncts
from .join_repair import _catalog
from .series_repair import _label, _plain, _ranked


def repair_extrema(sql, dialect, schema, question):
    intent = BusinessIntent.from_question(question)
    if (dialect != "mysql" or not question or not sql or not schema
            or not intent.keep_ties or not intent.highest
            or re.search(r"最低|最小|第二|第[0-9]|前[一二三四五六七八九\d]|只取|不要|不保留|不含并列|合计|总额|平均"
                         r"|不排除|不限|包括已删|不要求|不全部|并列不", question)):
        return None
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            return None
        q = statements[0]
        group, order = q.args.get("group"), q.args.get("order")
        if (not _plain(q, {"joins", "where", "group", "order"}) or not q.args.get("from_")
                or len(q.args.get("joins") or []) != 1 or len(q.selects) != 3
                or not group or len(group.expressions) != 3 or not order or len(order.expressions) != 2
                or any(v for k,v in group.args.items() if k != "expressions")
                or not all(isinstance(c, exp.Column) for c in [*q.selects, *group.expressions])
                or q.find(exp.Subquery, exp.Window, exp.Exists, exp.Or, exp.Hint, exp.AggFunc)
                or any(n.comments or isinstance(n, exp.Identifier) and n.quoted for n in q.walk())):
            return None
        join = q.args["joins"][0]
        edge = join.args.get("on")
        pair = q.args["from_"].this, join.this
        if (join.side or join.kind not in ("", "INNER") or join.method or not isinstance(edge, exp.EQ)
                or not all(isinstance(t, exp.Table) and isinstance(t.this, exp.Identifier)
                           and not t.db and not t.catalog and not t.alias_column_names for t in pair)
                or not all(isinstance(c, exp.Column) for c in (edge.this, edge.expression))
                or edge.this.name != edge.expression.name or pair[0].name.lower() == pair[1].name.lower()):
            return None
        _, catalog = _catalog(schema)
        fields = {t.alias_or_name: catalog.get(t.name.lower()) for t in pair}
        if len(fields) != 2 or not all(fields.values()) or {edge.this.table, edge.expression.table} != fields.keys():
            return None
        left, right = fields
        dim, detail, metric = group.expressions
        first, second = order.expressions
        if ([dim.table, detail.table, metric.table] != [left, right, right]
                or first.this != dim or second.this != metric or first.args.get("desc") or not second.args.get("desc")
                or not _unique_key(fields[left], edge.this.name) or not _unique_key(fields[right], detail.name)):
            return None
        for col in q.find_all(exp.Column):
            if col.db or col.catalog or col.table not in fields:
                return None
            if col.name not in fields[col.table]:
                owners = [a for a, cols in fields.items() if col.name in cols]
                if col.parent is not q or len(owners) != 1:
                    return None
                col.set("table", exp.to_identifier(owners[0]))
        if q.selects != group.expressions:
            return None
        title, row, amount = (_label(fields[c.table][c.name]) for c in group.expressions)
        amount = amount.removesuffix("金额") or amount
        if (not all((title, row, amount)) or row not in question
                or not re.search(r"(?:每|各|按|分)(?:种|个|类)?"+re.escape(title), question)
                or not re.search(re.escape(amount)+r"(?:金额)?(?:最高|最大|并列第一)", question)
                or not re.match(r"^(?:decimal|numeric|float|double|(?:tiny|small|big)?int)\b",
                                fields[right][metric.name].get("column_type") or "", re.I)):
            return None
        where = q.args.get("where")
        tests = list(_conjuncts(where.this)) if where else []
        if (not all(isinstance(t, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE))
                    and isinstance(t.this, exp.Column) and isinstance(t.expression, exp.Literal) for t in tests)
                or (fields[right][metric.name].get("is_nullable") is not False
                    and not any(t.this == metric for t in tests))):
            return None
        notes = []
        if re.search(r"未删除?.{1,36}排除已删除?", question) or re.search(r"(?:均|都)(?:必须|需)?未删", question):
            if any(t.this.name == "is_deleted" and (not isinstance(t, exp.EQ)
                   or t.expression != exp.Literal.number(0)) for t in tests):
                return None
            notes = _exclude_deleted(q, join, fields)
            if {c.table for c in q.find_all(exp.Column) if c.name == "is_deleted"} != fields.keys():
                return None
        ranked = _ranked(q, [second], [dim])
        if not ranked:
            return None
        candidate, note = ranked
        candidate.set("order", exp.Order(expressions=[
            exp.Ordered(this=exp.column(t.this.name), desc=t.args.get("desc"),
                        nulls_first=t.args.get("nulls_first")) for t in (first, second)
        ]))
        result = candidate.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(result, read=dialect) == candidate:
            return result, [note, *notes]
    except (SqlglotError, ValueError, TypeError, AttributeError):
        pass
    return None


def mysql_tied_first(sql: str, question: str):
    """将模型输出的单层 QUALIFY 方言转换为 MySQL 子查询。保留来源、行过滤和投影。"""
    intent = BusinessIntent.from_question(question)
    if (not intent.keep_ties or not intent.highest
            or re.search(r"前[一二三四五六七八九十\d]|第[二三四五六七八九十2-9]|只取|仅取|任选|不保留", question)):
        return None
    allowed = (exp.Select, exp.From, exp.Join, exp.Table, exp.TableAlias, exp.Column, exp.Identifier,
               exp.Where, exp.And, exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Literal, exp.Order,
               exp.Ordered, exp.Qualify, exp.Window, exp.RowNumber, exp.Rank, exp.DenseRank)
    try:
        statements = parse(sql, read="mysql")
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            return None
        query = statements[0]
        if (not _plain(query, {"joins", "where", "qualify"}) or not query.args.get("from_")
                or not query.args.get("qualify") or not all(isinstance(c, exp.Column) for c in query.selects)
                or len(list(query.find_all(exp.Window))) != 1
                or any(type(n) not in allowed or n.comments or isinstance(n, exp.Identifier) and n.quoted
                       for n in query.walk())):
            return None
        test = query.args["qualify"].this
        if (not isinstance(test, exp.EQ) or test.expression != exp.Literal.number(1)
                or not isinstance(test.this, exp.Window)):
            return None
        window = test.this
        groups, order = window.args.get("partition_by"), window.args.get("order")
        if (not isinstance(window.this, (exp.RowNumber, exp.Rank, exp.DenseRank))
                or window.args.get("alias") or not groups or not order or len(order.expressions) != 1
                or not order.expressions[0].args.get("desc") or order.expressions[0].this not in query.selects
                or any(c not in query.selects for c in groups)):
            return None
        query.set("qualify", None)
        if ranked := _ranked(query, order.expressions, groups):
            candidate, note = ranked
            rendered = candidate.sql(dialect="mysql", unsupported_level=ErrorLevel.RAISE)
            if parse_one(rendered, read="mysql") == candidate:
                return rendered, [f"将 QUALIFY 转为 MySQL 外层筛选。{note}"]
    except (SqlglotError, ValueError, RecursionError):
        return None
    return None
