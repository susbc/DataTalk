"""修复双表聚合中明确指定了来源的同名分组列。只修改候选，后续仍须校验和试算。"""

from __future__ import annotations

import re

from sqlglot import exp

from ..chain.semantic_terms import semantic_text
from .join_repair import _catalog, _same_namespace, _SCOPE
from .series_repair import _label, _plain


def _roles(table, fields):
    # 不依赖物理表名或模型起的别名。其他业务可用目录中明确的表名说明。
    roles = set()
    if {"trans_no", "trans_type"} <= fields.keys() or {
        "actual_amount",
        "trans_status",
    } <= fields.keys():
        roles.update(("流水", "交易", "交易流水", "交易记录"))
    if "account_no" in fields and fields.keys() & {"balance", "account_type", "open_channel"}:
        roles.update(("资金账户", "账户", "开户"))
    if m := re.fullmatch(r"([一-鿿]{2,10}?)表?", table.get("table_comment") or ""):
        roles.add(m[1])
    return roles


def _explicit(text, roles, field, labels):
    if not roles or re.search(
        r"相同|相等|不同|一致|一样|相符|不符|差异|同一|同币|异币|跨币|换算|汇率|"
        r"不按|不分|不区分|不要|无需|不是|不应|忽略|不限|除外|而非|并非|收款|付款|转账|对方|对手|另一方|"
        r"(?<!账号)匹配|对得上|对齐|不等|等值|人民币|美元|欧元|[A-Z]{3}|[=<>@]",
        text,
    ):
        return False
    if field == "currency_code":
        dim = r"(?:币种|货币)"
    elif len(labels) == 1 and re.fullmatch(r"[一-鿿]{2,8}", next(iter(labels))):
        dim = next(iter(labels))
    else:
        return False
    # 每次提及这个维度都必须明示同一来源。单独提到统计对象或输出列不足以改分组。
    name = "(?:" + "|".join(sorted(roles, key=len, reverse=True)) + ")"
    qualified = rf"{name}表?[里中上]?的?{dim}"
    rest = re.sub(qualified, "@", text)
    return bool(
        not re.search(dim, rest)
        and not re.search(r"@(?:为(?!准|单位)|是|等于|匹配|对齐|对上|限制|只|须|必须|需)", rest)
        and re.search(
            r"(?:按|依据|根据|以)(?:[^,。;!?]{1,12}[、和与及])?@|(?:各|每种)@|@(?:来|为)?(?:分组|区分|拆分|分别统计|准)",
            rest,
        )
    )


def dimension_source(query: exp.Select, text: str, schema: dict) -> bool:
    """同时确认错误来源和无依据的条件求和。任一处无法证明时保留原查询。"""
    if not isinstance(query, exp.Select) or not text or not schema:
        return False
    group, joins = query.args.get("group"), query.args.get("joins") or []
    if (
        not group
        or len(joins) != 1
        or not query.args.get("from_")
        or not _plain(query, {"joins", "where", "group", "order"})
        or query.find(exp.Window, exp.Subquery, exp.Or, exp.Not, exp.Filter)
        or any(v for k, v in group.args.items() if k != "expressions")
    ):
        return False
    join = joins[0]
    on = join.args.get("on")
    if (
        join.side
        or join.method
        or join.kind not in ("", "INNER")
        or not isinstance(on, exp.EQ)
        or not all(isinstance(x, exp.Column) for x in (on.this, on.expression))
        or on.this.name.lower() != on.expression.name.lower()
    ):
        return False
    cases = list(query.find_all(exp.Case))
    if len(cases) != 1:
        return False
    case = cases[0]
    if (
        not isinstance(case.parent, exp.Sum)
        or case.parent.this is not case
        or not any(item.unalias() is case.parent for item in query.selects)
        or case.this
        or len(case.args["ifs"]) != 1
        or not isinstance(case.args.get("default"), (exp.Null, type(None)))
    ):
        return False
    branch = case.args["ifs"][0]
    test, amount = branch.this.unnest(), branch.args["true"]
    if not isinstance(amount, exp.Column) or not isinstance(test, exp.EQ):
        return False
    left, right = test.this, test.expression
    if (
        not all(isinstance(c, exp.Column) for c in (left, right))
        or left.name.lower() != right.name.lower()
    ):
        return False
    field = left.name.lower()
    tables, columns = _catalog(schema)
    sources = [query.args["from_"].this, join.this]
    if not all(
        isinstance(t, exp.Table) and not t.db and not t.catalog and not t.alias_column_names
        for t in sources
    ):
        return False
    names = {t.alias_or_name.lower(): t.name.lower() for t in sources}
    if (
        len(set(names.values())) != 2
        or not set(names.values()) <= tables.keys()
        or {left.table.lower(), right.table.lower()} != names.keys()
        or {on.this.table.lower(), on.expression.table.lower()} != names.keys()
        or not _same_namespace(
            [schema, *(r for n in names.values() for r in (tables[n], *columns[n].values()))]
        )
    ):
        return False
    fields = {a: columns[n] for a, n in names.items()}
    if any(
        _SCOPE.search(k) or c.get("type_discriminator")
        for cols in fields.values()
        for k, c in cols.items()
    ):
        return False
    if any(
        c.db or c.catalog or c.name.lower() not in fields.get(c.table.lower(), {})
        for c in query.find_all(exp.Column)
    ):
        return False
    # 除了这一处条件，只允许同一来源的投影、分组、排序，绝不改写行过滤和连接键。
    refs = [
        c
        for c in query.find_all(exp.Column)
        if c.name.lower() == field and c is not left and c is not right
    ]
    if (
        not refs
        or len({c.table.lower() for c in refs}) != 1
        or not any(item.unalias() in refs for item in query.selects)
        or not any(k in refs for k in group.expressions)
        or any(
            not isinstance(c.parent, (exp.Group, exp.Alias, exp.Select, exp.Ordered)) for c in refs
        )
    ):
        return False
    old = refs[0].table.lower()
    target = right if left.table.lower() == old else left
    roles = {a: _roles(tables[n], fields[a]) for a, n in names.items()}
    labels = {_label(cols[field]) for cols in fields.values()} - {""}
    if not _explicit(semantic_text(text), roles[target.table.lower()] - roles[old], field, labels):
        return False
    for c in refs:
        c.set("table", target.args["table"].copy())
    case.replace(amount.copy())
    return True
