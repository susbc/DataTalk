"""检查当前返回值与明确的结果要求。只返回诊断，不记录用户行或重跑查询。"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from decimal import Decimal
from numbers import Real

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from ..chain.business_intent import BusinessIntent


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (Real, Decimal)):
        return False
    return value.is_finite() if isinstance(value, Decimal) else True


def _counted(count):
    arg = count.this
    if isinstance(arg, exp.Distinct) and len(arg.expressions) == 1:
        arg = arg.expressions[0]
    if isinstance(arg, exp.Case) and len(arg.args["ifs"]) == 1:
        arg = arg.args["ifs"][0].args.get("true")
    return arg


def _duplicate(rows, keys):
    seen = set()
    for row in rows:
        values = tuple(row[k] for k in keys)
        try:
            if values in seen:
                return True
            seen.add(values)
        except TypeError:
            # JSON、数组等复合值没有跨库统一的相等语义。
            return False
    return False


def _observed_constraints(query, text, keys, rows):
    """只比较能直接绑定的输出值。隐藏列、派生金额及混合口径均不推断。"""
    if (not query.args.get("from_") or query.find(exp.Subquery, exp.Window, exp.CTE, exp.Or,
            exp.Case, exp.Exists, exp.Having, exp.Hint) or any(n.comments for n in query.walk())):
        return []
    joins = query.args.get("joins") or []
    sources = [query.args["from_"].this, *(j.this for j in joins)]
    if (len(joins) > 2 or any(j.side or j.method or j.kind not in ("", "INNER")
                             or not j.args.get("on") for j in joins)
            or any(not isinstance(t, exp.Table) or not isinstance(t.this, exp.Identifier)
                   or t.alias_column_names for t in sources)):
        return []
    aliases = {t.alias_or_name for t in sources}
    outputs = {k.casefold(): k for k in keys if isinstance(k, str)}
    if len(outputs) != len(keys) or len(aliases) != len(sources):
        return []
    bound = {}
    for item in query.selects:
        name = item.output_name.casefold()
        if not name or name not in outputs or outputs[name] in bound:
            return []
        bound[outputs[name]] = item.unalias()
    text = re.sub(r"\s+", "", text)
    notes = []
    if (len(joins) == 1 and BusinessIntent.from_question(text).same_currency
            and re.search(r"匹配同[一种]?币种|(?:两方|双方)币种一致|(?:必须|要求|仅限|只看|只列|仅看|只取|仅取|限定)(?:两方|双方)?"
                          r"(?:同[一种]?币种|相同币种|币种(?:一致|相同))|币种(?:必须|须|应)一致", text)
            and not re.search(r"不|未匹配|无须|无需|排除|例外|是否|占比|标记|换算|对手|或|但", text)):
        codes = [(key,c.table) for key,c in bound.items()
                 if isinstance(c,exp.Column) and c.name.lower() in {"currency", "currency_code"}]
        if len(codes) == 2 and {a for _,a in codes} == aliases:
            (first,_),(second,_) = codes
            for row in rows:
                a,b = row[first],row[second]
                if not isinstance(a,str) or not isinstance(b,str):
                    continue
                a,b = a.strip().upper(),b.strip().upper()
                if a!=b and all(re.fullmatch(r"[A-Z]{3}", x) for x in (a,b)):
                    notes.append("要求币种一致，但同一行的两方币种不同，请核对关联条件。")
                    break
    if (re.search(r"(?:只看|仅看|仅取|只取|只列|仅列|只统计|仅统计|汇总|筛选)(?:正金额(?:的)?退款|"
                  r"金额(?:为正|大于[0零]|>0)的退款|退款金额(?:为正|大于[0零]|>0))", text)
            and not re.search(r"不(?!同|重复)|未退|无退|无须|无需|负|净|抵|冲|扣|差额|排除|忽略|零元|含零|补零|"
                              r"填零|填0|补0|保留|占比|是否|例外|以外|或|但|其中|分别|全部订单|所有订单", text)):
        matches = []
        for key,expr in bound.items():
            col = expr.this if isinstance(expr, exp.Sum) else expr
            if (isinstance(col, exp.Column) and col.name.lower() in {"refund_amount","refund_amt","退款金额"}
                    and (col.table in aliases or not col.table and len(aliases)==1)
                    and (isinstance(expr,exp.Sum) or not query.args.get("group"))):
                matches.append(key)
        if len(matches)==1:
            for row in rows:
                value = row[matches[0]]
                if (_number(value) and (not isinstance(value,float) or math.isfinite(value))
                        and value <= 0):
                    notes.append("要求只计正金额退款，但返回的退款金额或合计不大于零，请核对明细筛选。")
                    break
    return notes


def check_result_semantics(sql, dialect, question, rows, truncated=False) -> list[str]:
    """只验证可观察的不变量。空结果或截断本身不等价于业务错误。"""
    if not isinstance(question, str) or not isinstance(rows, (list, tuple)):
        return []
    text = question.partition("已有 SQL：")[0].strip()
    if not text or re.search(r"\bselect\b", text, re.I):
        return []
    notes = []
    per_group = re.search(r"每[个位种家笔组]|每行|各组|分组|分别.{0,6}一行", text)
    if not per_group:
        if (len(rows) > 1 or truncated) and re.search(r"(?:只|仅)(?:返回|给出|输出|显示)(?:一|1)行", text):
            notes.append("要求只返回一行，实际返回多行，请核对分组或行数限制。")
        cap = re.search(r"(?:(?:最多|至多)(?:返回|输出|保留|显示)?|只取前|只返回前|仅列前)\s*([1-9]\d{0,5})\s*[行条名个]", text)
        if (cap and len(rows) + int(bool(truncated)) > int(cap[1])
                and not re.search(r"并列|同分|相同.*(?:保留|列出)", text)):
            notes.append("返回行数超过要求的上限，请核对排序和行数限制。")
    if not rows or not all(isinstance(r, Mapping) and r for r in rows):
        return notes
    keys = tuple(rows[0])
    if not all(r.keys() == rows[0].keys() for r in rows):
        return notes
    if re.search(r"整行去重|结果(?:行)?(?:不得|不能)重复|不返回重复行|去掉重复行", text) and _duplicate(rows, keys):
        notes.append("结果包含重复行，请核对关联键和去重范围。")
    entity = re.search(r"(?:每个?|按)\s*([a-zA-Z_]\w*?)\s*(?:只|仅)?(?:输出|返回|保留|列出)?一行", text, re.ASCII)
    if entity:
        names = [k for k in keys if isinstance(k, str) and k.casefold() == entity[1].casefold()]
        if len(names) == 1 and _duplicate(rows, names):
            notes.append("要求每个标识只返回一行，结果中同一标识重复出现，请核对明细关联。")

    subset = re.search(r"其中|总数.{1,22}(?:命中数|达标数|符合条件)", text)
    zero = re.search(r"(?:没有|缺失|为空|无匹配|无记录|无数据|未匹配)[^。；]{0,12}(?:补|填|记为?|显示为?)\s*[0零]", text)
    observe = re.search(r"币种|退款",text)
    if not subset and not zero and not observe:
        return notes
    try:
        query = parse_one(sql, read=dialect)
    except (SqlglotError, ValueError, RecursionError):
        return notes
    if not isinstance(query, exp.Select) or len(query.selects) != len(keys) or any(c.is_star for c in query.selects):
        return notes
    if observe:
        notes.extend(_observed_constraints(query, text, keys, rows))
    if not subset and not zero:
        return notes
    # 不猜驱动自动生成的列名，不靠返回字典顺序推断哪列是分子。
    metrics = []
    for item in query.selects:
        if not isinstance(item.unalias(), (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)):
            continue
        names = [k for k in keys if isinstance(k, str) and k.casefold() == item.alias.casefold()]
        if not item.alias or len(names) != 1:
            return notes
        metrics.append((names[0], item.unalias()))
    if zero and any(r[k] is None for k, _ in metrics for r in rows):
        notes.append("要求缺失值填零，但聚合结果中仍有空值，请核对 COALESCE 及外连接条件。")
    if subset and not re.search(r"按笔|[笔次条行]数|明细数", text):
        counts = [(k, v) for k, v in metrics if isinstance(v, exp.Count)]
        if len(counts) == 2:
            (total, first), (part, second) = counts
            parent = _counted(first)
            if (total != part and isinstance(parent, (exp.Column, exp.Star))
                    and (isinstance(parent, exp.Star) or parent == _counted(second))
                    and any(_number(r[total]) and _number(r[part]) and r[part] > r[total] for r in rows)):
                notes.append("第二项的子集计数大于总体计数，请核对统计对象、去重键和筛选范围。")
    return notes
