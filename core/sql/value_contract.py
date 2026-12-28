"""只从目录的枚举和用户明确给出的编码推导局部值修正。"""

from __future__ import annotations

import re

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from .neighbor_boundary import neighbor_boundary
from .dimension_source import dimension_source

# 用于确认用户给出的代码与模型翻译的名称一一对应，绝不用名称猜库中的代码。
_LABELS = {"微信": "wechat", "微信支付": "wechat", "支付宝": "alipay", "银联": "unionpay"}
_ENUM = re.compile(r"(?<![.\d])([0-9]{1,3})\s*[-:：=]\s*([\u4e00-\u9fff]{1,10})(?![\u4e00-\u9fff])")


def _literals(text, query):
    tokens = re.findall(r"(?<![a-zA-Z0-9_])[a-zA-Z_][a-zA-Z0-9_]*(?![a-zA-Z0-9_])", text)
    requested = set(tokens) & set(_LABELS.values())
    if (
        not requested
        or "渠道" not in text
        or re.search("示例|例如|翻译|改为|转[成为]|排除|不[含是]|而非|中文|显示名", text)
    ):
        return
    for node in query.find_all(exp.In, exp.EQ):
        if not isinstance(node.this, exp.Column) or node.this.name.lower() != "pay_channel":
            continue
        if not node.find_ancestor(exp.Where, exp.Join) or node.find_ancestor(exp.Not, exp.Or):
            continue
        items = node.expressions if isinstance(node, exp.In) else [node.expression]
        if not items or not all(isinstance(x, exp.Literal) and x.is_string for x in items):
            continue
        target = [_LABELS.get(x.this, x.this) for x in items]
        if len(items) == len(requested) and set(target) == requested:
            for src, dst in zip(items, target, strict=True):
                if src.this != dst:
                    yield src, exp.Literal.string(dst), "symbolic_code"


def _categories(text, query, schema):
    # 枚举有多种状态时，排除一种状态并不等于选中了另一种。
    if re.search(
        "排除|除了|除去|之外|不[是算为含]|未成功|非|或|以外|所有状态|不论|无论|不限状态|不在|没有.{0,3}过的才",
        text,
    ):
        return
    tables = list(query.find_all(exp.Table))
    for node in query.find_all(exp.NEQ):
        col, val = node.this, node.expression
        if (
            not isinstance(col, exp.Column)
            or not isinstance(val, exp.Literal)
            or not val.is_int
            or node.find_ancestor(exp.Not, exp.Or)
            or not node.find_ancestor(exp.Case, exp.Where, exp.Join)
        ):
            continue
        owners = [
            t for t in tables if not col.table or col.table.lower() == t.alias_or_name.lower()
        ]
        if len(owners) != 1:
            continue
        meta = [
            x
            for x in schema.get("columns", [])
            if x.get("column_name", "").lower() == col.name.lower()
            and x.get("table_name", "").lower() == owners[0].name.lower()
        ]
        if len(meta) != 1:
            continue
        enums = _ENUM.findall(str(meta[0].get("column_comment") or "")[:256])
        codes = {k for k, _ in enums}
        if len(codes) < 3 or len(codes) != len(enums) or val.this not in codes:
            continue
        chosen = [(n, label) for n, label in enums if len(label) >= 2 and label in text]
        if len(chosen) != 1:
            continue
        n, label = chosen[0]
        if n == val.this or any(op + label in text for op in ("未", "不", "无", "否", "除")):
            continue
        # 只针对该枚举唯一的业务状态，要求题面明确提及该属性所属的对象。
        subject = re.match(
            r"([一-鿿]{2,6})(?:状态|类型|标记|等级)", str(meta[0].get("column_comment") or "")
        )
        if (
            subject
            and subject[1] in text
            and re.search(
                subject[1] + r"(?:状态|类型|标记|等级)?(?:为|是|的)?" + re.escape(label), text
            )
        ):
            yield node, exp.EQ(this=col.copy(), expression=exp.Literal.number(n)), "enum_value"


def _flags(text, query):
    # 输出标记、编码时，不应把所请求的原值转成中文展示名。
    if not re.search("标记|编码|代码", text) or re.search(
        "标签|中文|名称|文字|翻译|说明|含义|转[为成]|显示|代替|分别用|映射", text
    ):
        return
    for item in query.selects:
        case = item.unalias()
        if not isinstance(case, exp.Case) or len(case.args.get("ifs", [])) != 1:
            continue
        branch = case.args["ifs"][0]
        test = branch.this
        if not (
            isinstance(test, exp.EQ)
            and isinstance(test.this, exp.Column)
            and test.this.name.lower().startswith("is_")
            and isinstance(test.expression, exp.Literal)
            and test.expression.this in ("0", "1")
        ):
            continue
        # 只识别有绑定语义的原始标记，不把条件计数或业务派生分类改成原字段。
        outcomes = [branch.args.get("true"), case.args.get("default")]
        if not all(isinstance(x, exp.Literal) and x.is_string for x in outcomes):
            continue
        positive, negative = (
            x.this for x in (outcomes if test.expression.this == "1" else reversed(outcomes))
        )
        if (
            not re.fullmatch(r"[一-鿿]{2,10}", positive)
            or negative not in {"未" + positive, "非" + positive, "不" + positive}
            or not re.search(re.escape(positive) + "(?:标记|编码|代码)", text)
        ):
            continue
        grouping = query.args.get("group")
        keys = list(grouping.expressions) if grouping else []
        for w in query.find_all(exp.Window):
            if w.find_ancestor(exp.Select) is query:
                keys.extend(w.args.get("partition_by") or [])
        if case not in keys:
            continue
        # 在 WHERE 中重复写出的同一窗口也要改相同的分区键。不要改写其他过滤 CASE。
        for c in query.find_all(exp.Case):
            if (
                c.find_ancestor(exp.Select) is query
                and c == case
                and (c is case or any(c is k for k in keys) or isinstance(c.parent, exp.Ordered))
            ):
                yield c, test.this.copy(), "raw_marker"


def window_input(question, sql, dialect):
    """拆层之前统一窗口投影、分区用到的标记，并区分真零和边界缺失。"""
    tree = parse_one(sql, read=dialect)
    if not isinstance(tree, exp.Select) or len(list(tree.find_all(exp.Select))) != 1:
        return sql, []
    edits = list(_flags(question, tree))
    evidence = {name for _, _, name in edits}
    for source, target, _ in edits:
        source.replace(target)
    if neighbor_boundary(tree, question):
        evidence.add("neighbor_boundary")
    return (tree.sql(dialect=dialect), sorted(evidence)) if evidence else (sql, [])


def aligned_values(question, sql, dialect, schema, contract=None):
    if not question or not sql:
        return
    try:
        tree = parse_one(sql, read=dialect)
        if not isinstance(tree, exp.Select) or tree.find(exp.Union, exp.Intersect, exp.Except):
            return
        edits = [
            *_literals(question, tree),
            *_categories(question, tree, schema),
            *_flags(question, tree),
        ]
        rebound = dimension_source(tree, question, schema)
        if not edits and not rebound:
            if contract and tree.args.get("limit"):
                return _partitioned_top(tree, question, dialect, contract)
            return
        if len(edits) > 12:
            return
        for source, target, _ in edits:
            source.replace(target)
        evidence = {name for _, _, name in edits}
        if rebound:
            evidence.add("dimension_source")
        return tree.sql(dialect=dialect), sorted(evidence)
    except (SqlglotError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return


def _partitioned_top(tree, text, dialect, contract):
    """模型给出维度、聚合、决胜键，但全局 LIMIT 截断了其他组。用原投影组合两层。"""
    dims = set(contract.dimensions)
    if (
        not dims
        or not re.search("每|分别|各", text)
        or not re.search("最大|最小|最高|最低|最多|最少|第一", text)
        or not re.search("并列|相同|同分|一样|相等", text)
        or re.search("全部|所有并列|多个都|均保留|都要|全局|整体|全表|全站|总共|最终只", text)
        or tree.args.get("offset")
        or tree.args.get("distinct")
        or tree.find(exp.Window, exp.Join)
        or len(list(tree.find_all(exp.Select))) != 1
        or tree.args["limit"].expression != exp.Literal.number(1)
    ):
        return
    group = tree.args.get("group")
    ordering = tree.args.get("order")
    if not group or not ordering or len(ordering.expressions) != len(dims) + 2:
        return
    *prefix, metric, tie = ordering.expressions
    if not all(isinstance(term.this, exp.Column) for term in [*prefix, tie]):
        return
    if {t.this.name.lower() for t in prefix} != dims or tie.this.name.lower() in dims:
        return
    keys = [t.this for t in [*prefix, tie]]
    if set(group.expressions) != set(keys) or not all(
        k in [s.unalias() for s in tree.selects] for k in keys
    ):
        return
    outputs = [e.output_name for e in tree.selects]
    if not all(re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]*", n) for n in outputs):
        return
    if len(set(n.lower() for n in outputs) | {"_pick"}) != len(outputs) + 1:
        return
    measure = metric.this
    if isinstance(measure, exp.Column) and not measure.table:
        measure = next((a.unalias() for a in tree.selects if a.alias == measure.name), None)
    if not isinstance(measure, exp.AggFunc) or measure not in [e.unalias() for e in tree.selects]:
        return
    if not (
        re.search("最大|最高|最多", text)
        if metric.args.get("desc")
        else re.search("最小|最低|最少", text)
    ):
        return
    # 分组键已含唯一决胜键，ROW_NUMBER 在分区内有全序。
    order = metric.copy()
    order.set("this", measure.copy())
    pos = exp.Window(
        this=exp.RowNumber(),
        partition_by=[p.this.copy() for p in prefix],
        order=exp.Order(expressions=[order, tie.copy()]),
        over="OVER",
    )
    tree.set("limit", None)
    tree.set("order", None)
    tree.select(pos.as_("_pick"), append=True, copy=False)
    query = (
        exp.select(*(exp.column(name) for name in outputs))
        .from_(tree.subquery("_q"))
        .where(exp.column("_pick").eq(1))
    )
    return query.sql(dialect=dialect), ["partition_top"]
