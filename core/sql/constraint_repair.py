"""在单层、同口径的内连接分组中补充明确遗漏的匹配或逐行金额条件。"""

from __future__ import annotations

import re
import unicodedata

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError

from ..chain.business_intent import BusinessIntent
from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .filter_repair import _enum
from .join_repair import _catalog, _owner, _same_namespace, _SCOPE
from .metric_repair import _distinct_arg
from .series_repair import _label, _plain

_NUMERIC = re.compile(
    r"^(?:(?:big|small|medium|tiny)?int(?:eger)?|decimal|numeric|float|double|real)\b", re.I
)


def _shape(q, schema):
    group, joins = q.args.get("group"), q.args.get("joins") or []
    if (
        not _plain(q, {"joins", "where", "group", "order"})
        or not q.args.get("from_")
        or not group
        or not group.expressions
        or not 1 <= len(joins) <= 2
        or any(v for k, v in group.args.items() if k != "expressions")
        or q.find(exp.Subquery, exp.Window, exp.Hint, exp.Exists, exp.Or)
        or any(n.comments or isinstance(n, exp.Identifier) and n.quoted for n in q.walk())
    ):
        return None
    tables, catalog = _catalog(schema)
    sources = [q.args["from_"].this, *(j.this for j in joins)]
    if not all(
        isinstance(t, exp.Table)
        and isinstance(t.this, exp.Identifier)
        and not t.db
        and not t.catalog
        and not t.alias_column_names
        and t.name.lower() in catalog
        for t in sources
    ):
        return None
    names = {t.alias_or_name: t.name.lower() for t in sources}
    fields = {a: catalog[name] for a, name in names.items()}
    if (
        len({a.lower() for a in names}) != len(sources)
        or len(set(names.values())) != len(sources)
        or not _same_namespace(
            [
                schema,
                *(r for name in names.values() for r in (tables[name], *catalog[name].values())),
            ]
        )
        or any(
            _SCOPE.search(k) or c.get("type_discriminator")
            for cols in fields.values()
            for k, c in cols.items()
        )
        or any(
            c.db or c.catalog or c.name not in fields.get(c.table, {})
            for c in q.find_all(exp.Column)
        )
    ):
        return None
    # 只支持主表至明细的单链。不能靠金额条件掩盖多对多或多角色关联。
    keys = []
    for left, right, join in zip(sources, sources[1:], joins):
        edge = join.args.get("on")
        if (
            join.side
            or join.method
            or join.kind not in ("", "INNER")
            or not isinstance(edge, exp.EQ)
            or not all(isinstance(c, exp.Column) for c in (edge.this, edge.expression))
            or edge.this.name != edge.expression.name
            or {edge.this.table, edge.expression.table} != {left.alias_or_name, right.alias_or_name}
        ):
            return None
        key = edge.this.name
        parent, child = fields[left.alias_or_name], fields[right.alias_or_name]
        primary = {k for k, c in parent.items() if c.get("is_primary_key")}
        if (
            not (_unique_key(parent, key) or _owner(left.name.lower(), primary, key))
            or not parent[key].get("column_type")
            or parent[key]["column_type"] != child[key].get("column_type")
            or not _label(parent[key])
            or _label(parent[key]) != _label(child[key])
        ):
            return None
        keys.append(exp.column(key, table=left.alias_or_name))
    tests = list(_conjuncts(q.args["where"].this)) if q.args.get("where") else []
    if not all(
        isinstance(t, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE))
        and isinstance(t.this, exp.Column)
        and isinstance(t.expression, exp.Literal)
        for t in tests
    ):
        return None
    root, end = sources[0].alias_or_name, sources[-1].alias_or_name
    dims = group.expressions
    if (
        not all(isinstance(c, exp.Column) and c.table == root for c in dims)
        or [p.unalias() for p in q.selects[: len(dims)]] != dims
    ):
        return None
    if order := q.args.get("order"):
        if not all(o.this in dims for o in order.expressions):
            return None
    counted, amounts = [], []
    for item in q.selects[len(dims) :]:
        agg = item.unalias()
        if isinstance(agg, exp.Count) and _distinct_arg(agg) in keys:
            counted.append(_distinct_arg(agg))
        elif (
            isinstance(agg, (exp.Sum, exp.Max))
            and isinstance(agg.this, exp.Column)
            and agg.this.table == end
            and not agg.expressions
            and _NUMERIC.match(fields[end][agg.this.name].get("column_type") or "")
        ):
            amounts.append(agg)
        else:
            return None
    if (
        counted != keys
        or not amounts
        or len(list(q.find_all(exp.AggFunc))) != len(counted) + len(amounts)
    ):
        return None
    return fields, tests, amounts


def _currency(q, fields, tests, amounts, text):
    if (
        len(fields) != 2
        or not BusinessIntent.from_question(text).same_currency
        or not re.search(
            r"(?:匹配|仅计|只计|只统计|仅统计|只取|限定|限于)(?:同[一种]?|相同)币种|"
            r"(?:要求|必须|须|需)币种(?:一致|相同)|(?:同[一种]?|相同)币种匹配",
            text,
        )
        or re.search(
            r"不(?!同(?:账号|账户|钱包|客户)|重复)|跨币|异币|无须|无需|忽略|转换|换算|分别|任意|"
            r"例外|是否|对手方|对方|仅对|只对|其余|并非|但|或|无关|相反|排除|未匹配|以外|除外",
            text,
        )
        or not any(isinstance(a, exp.Sum) for a in amounts)
    ):
        return None
    left, right = fields
    owner = _label(fields[left][q.args["joins"][0].args["on"].this.name])
    subject = (
        "账户" if owner.endswith(("账号", "账户号")) else re.sub(r"(?:编号|ID|号)$", "", owner)
    )
    if not subject or subject not in text:
        return None
    currency = []
    for cols in fields.values():
        choices = [
            k
            for k, meta in cols.items()
            if re.search(r"(?:^|_)currency(?:_code)?$", k) or "币种" in _label(meta)
        ]
        if len(choices) != 1:
            return None
        currency.append(choices[0])
    key = currency[0]
    a, b = fields[left][key], fields[right][currency[1]]
    if (
        key != currency[1]
        or not a.get("column_type")
        or a["column_type"] != b.get("column_type")
        or "币种" not in _label(a)
        or (_label(b) and "币种" not in _label(b))
        or exp.column(key, table=left) not in q.args["group"].expressions
        or any(t.this.name == key for t in tests)
    ):
        return None
    # 若提问限定了交易方向，必须由右表已有的类型谓词精确佐证。
    actions = set(re.findall(r"充值|提现|转账|消费|退款", text))
    if actions:
        action = next(iter(actions))
        if len(actions) != 1 or not any(
            t.this.table == right
            and isinstance(t, exp.EQ)
            and _enum(fields[right][t.this.name], action) == t.expression.name
            for t in tests
        ):
            return None
    join = q.args["joins"][0]
    match = exp.column(key, table=left).eq(exp.column(key, table=right))
    join.set("on", exp.and_(join.args["on"], match))
    return f"按同币种要求补充 {match.sql()}，避免将其他币种的明细计入本组。"


def _positive(q, fields, tests, amounts, text):
    if len(amounts) != 1 or not isinstance(amounts[0], exp.Sum):
        return None
    col = amounts[0].this
    meta = fields[col.table][col.name]
    label = re.fullmatch(r"([一-鿿]{2,8})金额", _label(meta))
    if not label or any(t.this == col for t in tests):
        return None
    event = label[1]
    positive = r"(?:正金额|金额(?:为正(?:数)?|大于(?:0|零)|>0))"
    # 必须是对明细事件的筛选，不能把“总额为正”或只限制某一项指标下推。
    if not re.search(
        r"(?:统计|汇总|计算|仅看|只看|仅计|只计|筛选)(?:"
        + positive
        + r"的?"
        + event
        + r"|"
        + event
        + r"金额(?:为正(?:数)?|大于(?:0|零)|>0)(?:元)?的(?:记录|明细|流水))",
        text,
    ) or re.search(
        r"不(?!同|重复)|无需|无须|排除|忽略|并非|未统计|未汇总|"
        r"负数|负值|负金额|零金额|零元|含零|为零|等于零|含0|为0|全量|"
        r"(?:所有|全部|全体).{0,6}(?:数|订单|商品|记录|明细)|"
        r"总额为正|合计为正|净额|分别|仅对|只对|其余|无论|是否|其中|但|或|"
        r"(?:大于|>)0[.0-9]|以外|除外|金额去重|剔除|只限|仅限",
        text,
    ):
        return None
    if sum(_label(c) == _label(meta) for cols in fields.values() for c in cols.values()) != 1:
        return None
    q.where(exp.GT(this=col.copy(), expression=exp.Literal.number(0)), copy=False)
    return f"仅统计正金额{event}明细，补充 {col.sql()} > 0 后再去重和求和。"


def repair_constraints(sql, dialect, schema, question):
    """只提交简单内连接的候选，原查询和候选均须经调用方完整校验。"""
    if not sql or not schema or not question or dialect not in {"mysql", "sqlite", "hive"}:
        return None
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", question))
    if not re.search(r"币种|正金额|金额(?:为正|大于|>)", text) or re.search(
        r"已有SQL|\b(?:select|with)\b|租户|跨库", question, re.I
    ):
        return None
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            return None
        q = statements[0]
        shape = _shape(q, schema)
        if not shape:
            return None
        fields, tests, amounts = shape
        note = (_currency if "币种" in text else _positive)(q, fields, tests, amounts, text)
        if note:
            result = q.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
            if parse(result, read=dialect) == [q]:
                return result, [note]
    except (SqlglotError, ValueError, TypeError, AttributeError):
        pass
    return None
