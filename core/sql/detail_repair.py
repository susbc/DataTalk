"""核对同一查询块中明细与分组的口径。仅使用原有表、列和明确的统计条件。"""
from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse_one

from ..chain.business_intent import BusinessIntent
from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .filter_repair import _enum


def _dates(query, fields, question):
    where, group = query.args.get("where"), query.args["group"]
    if not where:
        return []
    # “首次发生在某天之后”比较的是组内最早日期。先过滤再 MIN 会丢掉更早的记录。
    if (isinstance(where.this, exp.GT) and re.search(r"之后才.{0,5}首次", question)
            and re.search(r"各自的?\s*dt\b", question, re.I)
            and len(query.selects) == 3 and len(group.expressions) == 2):
        first, day = where.this.this, where.this.expression
        minimum = query.selects[-1].unalias()
        if (not isinstance(first, exp.Column) or not isinstance(day, exp.Column)
                or day.name != "dt" or not first.name.endswith(("_date", "_time"))
                or not isinstance(minimum, exp.Min) or minimum.this != first
                or {first.table, day.table} != fields.keys() or day not in group.expressions
                or query.args["joins"][0].side or not all("dt" in cols for cols in fields.values())):
            return []
        minimum.set("this", exp.column(day.name, table=first.table))
        query.set("where", None)
        query.set("having", exp.Having(this=exp.GT(this=minimum.copy(), expression=day.copy())))
        return [f"按各自的 dt 比较，先求首日 MIN({first.table}.dt)，再用 HAVING 筛选。"]
    if (not re.search(r"忽略时分秒|只看日期|不计时分秒", question)
            or re.search(r"不(?:要|可|用|必|能)?(?:忽略|只看)|保留时分秒|精确到|需要时分秒", question)):
        return []
    for test in _conjuncts(where.this):
        if not isinstance(test, exp.EQ):
            continue
        dates = [test.this, test.expression]
        if not all(isinstance(d, exp.TsOrDsToDate) and isinstance(d.this, exp.Column) for d in dates):
            continue
        grouped = [d for d in dates if d.this in group.expressions]
        if len(grouped) != 1 or {d.this.table for d in dates} != fields.keys():
            continue
        date = grouped[0]
        dimensions = [p.unalias() for p in query.selects if isinstance(p.unalias(), exp.Column)]
        if dimensions == group.expressions and not query.args.get("order"):
            for col in dimensions + group.expressions:
                if col == date.this:
                    col.replace(date.copy())
            return [f"按要求在输出和分组中统一采用 {date.this.sql()} 的自然日。"]
    return []


def _missing_only(query, join, question):
    """仅请求总数和未匹配数时，删除多出的互补匹配计数。"""
    if (join.side != "LEFT" or len(query.selects) != 4 or query.args.get("order") and any(
            k.this != query.selects[0].unalias() for k in query.args["order"].expressions)
            or not re.search(r"总[笔条行]?数[和与及]其中(?:找不到|未匹配)", question)
            or re.search(r"成功[笔条行]?数|匹配成功的?[^，。；、]{0,8}数|(?<!未)匹配的?[笔条行]?数|已匹配|分别|匹配率"
                         r"|(?:也要|再|另|并|、|和|及|与)[^，。；、]{0,10}(?:能匹配|成功匹配|有匹配|匹配到)", question)):
        return []
    dim, total, absent, extra = [p.unalias() for p in query.selects]
    if (query.args["group"].expressions != [dim] or not isinstance(total, exp.Count)
            or not all(isinstance(s, exp.Sum) and isinstance(s.this, exp.Case) for s in (absent, extra))):
        return []
    if not (isinstance(total.this, exp.Star) or isinstance(total.this, exp.Column)
            and total.this.table == query.args["from_"].this.alias_or_name):
        return []
    tests = []
    for case in (absent.this, extra.this):
        if (case.this or len(case.args["ifs"]) != 1 or case.args.get("default") != exp.Literal.number(0)
                or case.args["ifs"][0].args.get("true") != exp.Literal.number(1)):
            return []
        tests.append(case.args["ifs"][0].this)
    test, opposite = tests
    if (not isinstance(test, exp.Is) or not isinstance(test.expression, exp.Null)
            or not isinstance(test.this, exp.Column) or test.this.table != join.this.alias_or_name
            or not isinstance(opposite, exp.Not) or opposite.this != test
            or test.this not in list(join.args["on"].find_all(exp.Column))):
        return []
    query.set("expressions", query.selects[:-1])
    return ["仅保留总体和其中未匹配的计数，移除多余的互补计数。"]


def _net_scope(query, join, fields, question):
    """两个条件 SUM 相减时，用原有的两个条件限定有业务发生的组合。"""
    left, right = fields
    metric = query.selects[-1].unalias()
    if ([p.unalias() for p in query.selects[:-1]] != query.args["group"].expressions
            or not all(isinstance(p.unalias(), exp.Column) for p in query.selects[:-1])
            or not isinstance(metric, exp.Sub) or not re.search(r"只列有.+或.+的组合", question)
            or not re.search(r"净额|差额", question) or join.side != "LEFT"):
        return []
    terms = [metric.this, metric.expression]
    if not all(isinstance(t, exp.Coalesce) and len(t.expressions) == 1 and t.expressions[0] == exp.Literal.number(0)
               and isinstance(t.this, exp.Sum) and isinstance(t.this.this, exp.Case) for t in terms):
        return []
    predicates = []
    for term in terms:
        case = term.this.this
        if case.this or len(case.args["ifs"]) != 1 or case.args.get("default") != exp.Literal.number(0):
            return []
        branch = case.args["ifs"][0]
        conditions = list(_conjuncts(branch.this))
        if len(conditions) != 2:
            return []
        for test in conditions:
            if (not isinstance(test, exp.EQ) or not isinstance(test.this, exp.Column) or test.this.table != right
                    or not isinstance(test.expression, exp.Literal)):
                return []
            meta = fields[right].get(test.this.name, {})
            if not any(_enum(meta, label) == test.expression.name for label in re.findall(
                    r"\d+\s*[-=]\s*([一-鿿]+)", meta.get("column_comment") or "") if label in question):
                return []
        predicates.append(branch.this)
    if predicates[0] == predicates[1]:
        return []
    # 原 ON 附带同名但不存在的列，仅当另一项是已确认的唯一业务键才可移除。
    parts = list(_conjuncts(join.args["on"]))
    if len(parts) != 2 or any(not isinstance(t, exp.EQ) or not isinstance(t.this, exp.Column)
                              or not isinstance(t.expression, exp.Column) or t.this.name != t.expression.name
                              or t.this.table != left or t.expression.table != right for t in parts):
        return []
    keys = [t for t in parts if t.this.name in fields[right] and _unique_key(fields[left], t.this.name)]
    invalid = [t for t in parts if t.this.name not in fields[right] and t.this in query.args["group"].expressions]
    if (len(keys) != 1 or len(invalid) != 1 or not keys[0].this.name.endswith(("_id", "_no"))
            or any(re.search(r"tenant|workspace|org_id", k, re.I) for cols in fields.values() for k in cols)):
        return []
    join.set("on", keys[0].copy())
    join.set("side", None)
    join.set("kind", "INNER")
    query.where(exp.or_(*predicates), copy=False)
    return [f"按 {keys[0].this.sql()} 唯一键关联，限定为至少命中一个净额分项的明细。"]


def _flows(query, join, fields, question):
    left, right = fields
    notes = []
    if (BusinessIntent.from_question(question).principal
            and re.search(r"(?:充值|提现|交易)的?本金", question) and re.search(r"汇总|净额|合计|总额", question)
            and not re.search(r"手续费|费用|服务费|利息|税额", question)
            and (len(list(query.find_all(exp.Sum))) == 1 or re.search(r"交易的?本金|充值.{0,8}提现|提现.{0,8}充值", question))):
        principal = [name for name, col in fields[right].items() if re.fullmatch(
            r"(?:交易)?本金(?:金额)?", col.get("column_comment") or "")]
        if len(principal) == 1:
            for agg in query.find_all(exp.Sum):
                if not isinstance(agg.this, exp.Case):
                    continue
                for branch in agg.this.args["ifs"]:
                    value = branch.args.get("true")
                    if not isinstance(value, exp.Column) or value.table != right:
                        continue
                    meta = fields[right].get(value.name, {})
                    if (re.search(r"实际(?:到账|扣减)", meta.get("column_comment") or "")
                            and meta.get("column_type") == fields[right][principal[0]].get("column_type")):
                        value.set("this", exp.to_identifier(principal[0]))
                        notes.append(f"按字段注释使用 {right}.{principal[0]} 汇总本金。")
    if ("交易币种" in question and not re.search(r"账户币种|同币种|每种币种都|账户的币种", question)
            and re.search(r"已有未删除流水|只列有", question)
            and not re.search(r"没有流水|无流水|未交易|全部账户|保留全部|未匹配|不含|不按", question)
            and all("currency_code" in cols for cols in fields.values())
            and any("交易" in (col.get("column_comment") or "") for col in fields[right].values())
            and any("账户" in (col.get("column_comment") or "") for col in fields[left].values())):
        group = query.args["group"]
        currency = exp.column("currency_code", table=left)
        if (currency in group.expressions and currency in [p.unalias() for p in query.selects]
                and all(c.table == right for agg in query.find_all(exp.AggFunc) for c in agg.find_all(exp.Column))
                and not any(c.name == currency.name for c in join.args["on"].find_all(exp.Column))):
            for col in query.find_all(exp.Column):
                if col == currency and not col.find_ancestor(exp.Join, exp.Where, exp.AggFunc):
                    col.set("table", exp.to_identifier(right))
            if join.side == "LEFT":
                join.set("side", None)
                join.set("kind", "INNER")
            notes.append(f"按 {right}.currency_code 统计交易币种，仅保留有明细的组合。")
    return list(dict.fromkeys(notes))


def repair_detail(sql, dialect, schema, question):
    if not re.search(r"首次|日期|时分秒|未匹配|找不到|本金|交易币种", question):
        return None
    query = parse_one(sql, read=dialect)
    if (not isinstance(query, exp.Select) or not query.args.get("from_") or not query.args.get("group")
            or len(query.args.get("joins") or []) != 1 or any(query.args.get(k) for k in
                ("limit", "offset", "qualify", "distinct", "having"))
            or query.find(exp.Subquery, exp.Window, exp.CTE, exp.Exists, exp.Or, exp.Hint)
            or any(n.comments or isinstance(n, exp.Identifier) and n.quoted for n in query.walk())):
        return None
    join = query.args["joins"][0]
    tables = query.args["from_"].this, join.this
    if (join.method or join.kind not in ("", "INNER", "OUTER") or join.side not in ("", "LEFT")
            or not join.args.get("on") or not all(isinstance(t, exp.Table) and isinstance(t.this, exp.Identifier)
                and not t.db and not t.catalog and not t.alias_column_names for t in tables)
            or tables[0].name == tables[1].name):
        return None
    fields = {t.alias_or_name: {c["column_name"]: c for c in schema.get("columns") or ()
                               if c.get("table_name") == t.name and c.get("column_name")} for t in tables}
    if (len(fields) != 2 or not all(fields.values())
            or any(v and k != "expressions" for k, v in query.args["group"].args.items())
            or any(len(fields[t.alias_or_name]) != sum(1 for c in schema.get("columns") or ()
                   if c.get("table_name") == t.name and c.get("column_name")) for t in tables)):
        return None
    notes = _dates(query, fields, question) or _missing_only(query, join, question)
    if not notes and dialect == "mysql":
        notes = _net_scope(query, join, fields, question)
        notes.extend(_flows(query, join, fields, question))
    if notes:
        candidate = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(candidate, read=dialect) == query:
            return candidate, notes
    return None
