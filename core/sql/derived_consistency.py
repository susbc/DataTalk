"""用已出现的跨表关系核对派生表的列来源和明细层次。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from ..chain.semantic_terms import concept_text
from .business_conditions import _conjuncts
from .column_binding import validate_column_bindings
from .entity_repair import _field
from .join_repair import _catalog, _NAME
from .metric_repair import _distinct_arg
from .path_repair import _link, _owns, _table, _valid_path
from .series_repair import _plain


def _equality(join, left, right, key):
    test = join.args.get("on")
    return isinstance(test, exp.EQ) and {test.this, test.expression} == {
        exp.column(key, table=left),
        exp.column(key, table=right),
    }


def _single_table(q):
    if not isinstance(q, exp.Select) or not q.args.get("from_"):
        return None
    source = q.args["from_"].this
    return source if _table(source) else None


def _dimension(q, fields, text):
    """同一个查询中，一处已使用正确关系，另一处在事实表读取相同维度的缺失字段。"""
    if not re.search("资料|档案|主表|信息表", text) or not re.search("去重|不同|多少种", text):
        return
    if not _plain(q, {"where", "group", "joins", "order"}) or not q.args.get("where"):
        return
    derived = [
        s
        for s in q.find_all(exp.Subquery)
        if isinstance(s.parent, exp.Join) and s.find_ancestor(exp.Select) is q
    ]
    if len(derived) != 1 or not derived[0].alias or derived[0].alias_column_names:
        return
    sub = derived[0].this
    base = _single_table(sub)
    if not base or not _plain(sub, {"distinct"}) or not sub.args.get("distinct"):
        return
    if any(not isinstance(p, exp.Column) or p.table or p.is_star for p in sub.selects):
        return
    cols = fields[base.name.lower()]
    absent = [p for p in sub.selects if p.name.lower() not in cols]
    if len(absent) != 1:
        return
    item = absent[0]
    outer = exp.column(item.name, table=derived[0].alias)
    if not any(_distinct_arg(p.unalias()) == outer for p in q.selects):
        return
    edges = []
    for inner in q.args["where"].find_all(exp.Select):
        other = _single_table(inner)
        if not other or other.name != base.name or len(inner.args.get("joins") or ()) != 1:
            continue
        join = inner.args["joins"][0]
        target = join.this
        if not _table(target) or join.side or join.kind not in ("", "INNER"):
            continue
        target_cols = fields[target.name.lower()]
        if item.name.lower() not in target_cols:
            continue
        label = target_cols[item.name.lower()].get("column_comment") or ""
        stem = re.sub("(名称|编码|编号|ID)$", "", label, flags=re.I)
        if len(stem) < 2 or stem not in text:
            continue
        key = _link(base.name.lower(), target.name.lower(), fields)
        if not key or not _owns(target.name.lower(), target_cols, key):
            continue
        if not _equality(join, other.alias_or_name, target.alias_or_name, key) or key not in [
            p.name for p in sub.selects
        ]:
            continue
        edges.append((target, key))
    if len(edges) != 1:
        return
    target, key = edges[0]
    # 单独的维度读取不能从反例子查询继承类目取值条件。
    if "lookup_dim" in {n.alias_or_name.lower() for n in q.find_all(exp.Table)}:
        return
    for col in sub.selects:
        col.set("table", exp.to_identifier("lookup_dim" if col is item else base.alias_or_name))
    on = exp.column(key, table=base.alias_or_name).eq(exp.column(key, table="lookup_dim"))
    sub.join(target.copy().as_("lookup_dim"), on=on, join_type="LEFT", copy=False)
    return "按同一查询中的唯一维度键补全派生表的属性来源，保留原有去重、关联和筛选范围。"


def _both_threshold(text):
    if not (
        re.search(r"分多次|多次退|多笔退|退款笔数|退款次数|拆退", text)
        and re.search(r"未退|没退|零(?:笔|次)?退款|无退款|没发生退款", text)
        and re.search(r"缺一不可|两种.{0,6}都有|同时存在|既有.{0,45}又有", text)
        and re.search(r"订单数|订单量|多少单", text)
        and not re.search(
            r"不要求|不必|不用|不需|不用同时|至多|最多|成功退款|仅退款|金额|退款状态|失败", text
        )
    ):
        return
    limits = re.findall(
        r"(?:不低于|至少|>=|达到)([一二两三四五六七八九]|[1-9]\d{0,3})(?![.\d])|([一二两三四五六七八九]|[1-9]\d{0,3})(?:次|笔)(?:或更多|及以上|以上)",
        text,
    )
    values = set()
    for first, second in limits:
        tok = (first or second).replace("两", "二")
        values.add(int(tok) if tok.isdigit() else "零一二三四五六七八九".index(tok))
    if len(values) == 1 and min(values) >= 2:
        return min(values)


def _frequency(q, fields, text):
    """将按退款流水去重的中间层收回到订单，每笔订单独立验证零次和至少 N 次。"""
    n = _both_threshold(text)
    if (
        not n
        or not _plain(q, {"group", "joins", "having"})
        or not q.args.get("having")
        or not q.args.get("group")
    ):
        return
    top = _single_table(q)
    if not top or len(q.args.get("joins") or ()) != 1:
        return
    j = q.args["joins"][0]
    if (
        j.side != "LEFT"
        or not isinstance(j.this, exp.Subquery)
        or not j.this.alias
        or j.this.alias_column_names
    ):
        return
    sub = j.this.this
    fact = _single_table(sub)
    if (
        not fact
        or not _plain(sub, {"group", "joins"})
        or not sub.args.get("group")
        or len(sub.args.get("joins") or ()) != 1
    ):
        return
    src = sub.args["joins"][0]
    events = src.this
    if not _table(events) or src.side or src.kind not in ("", "INNER"):
        return
    a, b, c = top.name.lower(), fact.name.lower(), events.name.lower()
    parent = _link(a, b, fields)
    key = _link(b, c, fields)
    child = _field(fields[c], r"^退款(?:单|流水)?(?:ID|编号|号)$")
    if (
        not parent
        or not key
        or not child
        or len({parent, key, child}) != 3
        or not _owns(a, fields[a], parent)
    ):
        return
    if not re.match(r"订单(?:ID|编号|号)$", fields[b][key].get("column_comment") or "", re.I):
        return
    f, e, alias = fact.alias_or_name, events.alias_or_name, j.this.alias
    if not _equality(j, top.alias_or_name, alias, parent) or not _equality(src, f, e, key):
        return
    projected = {exp.column(parent, table=f), exp.column(key, table=f), exp.column(child, table=e)}
    if (
        len(sub.selects) != 3
        or set(sub.selects) != projected
        or set(sub.args["group"].expressions) != projected
    ):
        return
    dims = q.args["group"].expressions
    if exp.column(parent, table=top.alias_or_name) not in dims or not all(
        isinstance(d, exp.Column) and d.table == top.alias_or_name for d in dims
    ):
        return
    metrics = [p.unalias() for p in q.selects if p.unalias() not in dims]
    if len(metrics) != 2 or not all(
        isinstance(m, exp.Sum)
        and isinstance(m.this, exp.Case)
        and not m.this.this
        and len(m.this.args["ifs"]) == 1
        and m.this.args.get("default") == exp.Literal.number(0)
        and m.this.args["ifs"][0].args["true"] == exp.Literal.number(1)
        for m in metrics
    ):
        return
    having = list(_conjuncts(q.args["having"].this))
    if (
        len(having) != 2
        or not all(isinstance(t, exp.GTE) and t.expression == exp.Literal.number(1) for t in having)
        or {t.this for t in having} != set(metrics)
    ):
        return
    empty = exp.column(key, table=alias).is_(exp.Null())
    present = exp.column(child, table=alias)
    available = exp.not_(present.copy().is_(exp.Null()))
    nonempty = exp.NEQ(this=present.copy(), expression=exp.Literal.string(""))
    tests = [m.this.args["ifs"][0].this for m in metrics]
    if empty not in tests:
        return
    previous = tests[1 - tests.index(empty)]
    if set(_conjuncts(previous)) not in ({available}, {available, nonempty}):
        return
    # 原先在外层忽略空标识，计数时也需忽略。无明细订单是零，不能对 LEFT JOIN 后的 * 计数。
    marker = exp.column(child, table=e)
    if nonempty in list(_conjuncts(previous)):
        marker = exp.Nullif(this=marker, expression=exp.Literal.string(""))
    name = "event_count"
    if name in fields[b] or name in fields[c]:
        return
    src.set("kind", "")
    src.set("side", "LEFT")
    keys = [exp.column(parent, table=f), exp.column(key, table=f)]
    sub.set("expressions", [*keys, exp.Count(this=marker).as_(name)])
    sub.set("group", exp.Group(expressions=[v.copy() for v in keys]))
    for m in metrics:
        branch = m.this.args["ifs"][0]
        branch.set(
            "this",
            exp.column(name, table=alias).eq(0)
            if branch.this == empty
            else exp.GTE(this=exp.column(name, table=alias), expression=exp.Literal.number(n)),
        )
    q.set("having", None)
    q.having(
        *(exp.GTE(this=m.copy(), expression=exp.Literal.number(1)) for m in metrics), copy=False
    )
    return "先按订单保留未匹配记录并计退款次数，再按主体分别核对零次和多次两组订单。"


def repair_derived(sql, question, dialect, schema):
    text = concept_text(question)
    if (
        not schema
        or not re.search("资料|信息表|档案|主表|退款", text)
        or re.search("已有SQL|权限|跨库|租户|删除|历史快照|按分区|逻辑删", text, re.I)
    ):
        return
    try:
        statements = parse(sql, read=dialect)
        if (
            len(statements) != 1
            or not isinstance(q := statements[0], exp.Select)
            or not q.find(exp.Subquery)
        ):
            return
        if q.find(
            exp.SetOperation,
            exp.Limit,
            exp.Offset,
            exp.Hint,
            exp.Into,
            exp.Lateral,
            exp.CTE,
            exp.Window,
        ) or any(
            n.comments
            or isinstance(n, exp.Identifier)
            and (n.quoted or not _NAME.fullmatch(n.name))
            for n in q.walk()
        ):
            return
        tables, fields = _catalog(schema)
        physical = list(q.find_all(exp.Table))
        if not all(
            _table(t) and not any(v for k, v in t.args.items() if k not in ("this", "alias"))
            for t in physical
        ) or not _valid_path(schema, tables, fields, {t.name.lower() for t in physical}, dialect):
            return
        note = _dimension(q, fields, text) or _frequency(q, fields, text)
        if note:
            candidate = q.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if (
                not validate_column_bindings(candidate, schema, dialect)
                and parse(candidate, read=dialect)[0].sql(dialect=dialect) == candidate
            ):
                return candidate, [note]
    except (SqlglotError, ValueError, RecursionError):
        return
