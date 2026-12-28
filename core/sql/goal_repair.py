"""在单个已授权查询块中按明确目录证据补齐条件，不替换来源、不跨层移动谓词。"""

from sqlglot import ErrorLevel, exp, parse_one

from .account_candidates import _flag
from .candidate_plan import Candidate, Catalog


def _terms(node):
    if node is None:
        return
    node = node.unnest()
    if isinstance(node, exp.And):
        yield from _terms(node.this)
        yield from _terms(node.expression)
    else:
        yield node


def _listed(plan, rel):
    if not plan.has(r"(?:从|以|针对|仅看|只看)用户类?黑名单") or plan.has(
        r"其他类型|其它类型|不限|账号类|非用户|所有类型|类型[为是码编0-9]|对象类型|用户类?黑名单.{0,5}或|或.{0,5}用户类?黑名单|除外|不从|不以|不针对"
    ):
        return
    if not all(rel.matching(k) for k in ("target_id", "target_type", "block_scene")):
        return
    return rel["target_type"], rel.code("target_type", "用户")


def _fee(tree, rel):
    # “收取手续费”常被误加一条“交易类型=手续费扣除”。只有金额谓词本身还在时才可去掉。
    where = tree.args.get("where")
    if (
        not where
        or tree.args.get("joins")
        or not rel.matching("fee_amount")
        or not rel.matching("trans_type")
    ):
        return
    code = rel.code("trans_type", "手续费扣除")
    terms = list(_terms(where.this))
    typed = [x for x in terms if any(c.name == rel["trans_type"] for c in x.find_all(exp.Column))]
    if len(typed) != 1 or not any(
        isinstance(x, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE))
        and isinstance(x.this, exp.Column)
        and x.this.name == rel["fee_amount"]
        and isinstance(x.expression, exp.Literal)
        for x in terms
    ):
        return
    test = typed[0]
    if (
        isinstance(test, exp.EQ)
        and isinstance(test.this, exp.Column)
        and test.this.name == rel["trans_type"]
        and test.expression == exp.Literal.number(code)
    ):
        tree.set("where", exp.Where(this=exp.and_(*(x.copy() for x in terms if x is not test))))
        return True


def patch_conditions(sql, plan, goal, schema, dialect):
    if not goal or not ({"all_active", "fee"} & set(goal.checks) or plan.has("用户类?黑名单")):
        return
    tree = parse_one(sql, read=dialect)
    if (
        not isinstance(tree, exp.Select)
        or tree.find(exp.Subquery, exp.CTE, exp.SetOperation, exp.Or, exp.Exists, exp.Not, exp.Hint)
        or any(n.comments or isinstance(n, exp.Select) and n is not tree for n in tree.walk())
    ):
        return
    joins = tree.args.get("joins", ())
    if any(
        not j.args.get("on")
        or j.side not in ("", "LEFT")
        or j.kind not in ("", "INNER", "OUTER")
        or j.method
        for j in joins
    ):
        return
    cat = Catalog(schema, dialect)
    tables = [tree.args["from_"].this, *(j.this for j in joins)]
    if any(not isinstance(t, exp.Table) or t.db or t.catalog for t in tables) or len(
        {t.alias_or_name.lower() for t in tables}
    ) != len(tables):
        return
    relations = [cat.table(source=t.name) for t in tables]
    notes = []
    if (
        "fee" in goal.checks
        and not plan.has("扣除|手续费扣|扣收|类型|业务|扣费|手续费支出")
        and _fee(tree, relations[0])
    ):
        notes.append("保留手续费金额限制，去除额外的扣费类型限制")
    if first := _listed(plan, relations[0]):
        key, code = first
        if not any(c.name.lower() == key.lower() for c in tree.find_all(exp.Column)):
            tree.where(
                exp.column(key, table=tables[0].alias_or_name).eq(exp.Literal.number(code)),
                copy=False,
            )
            notes.append("按名单对象枚举限定用户类型")
    if "all_active" in goal.checks and plan.ir.condition("is_deleted") and len(tables) > 1:
        for i, (table, rel) in enumerate(zip(tables, relations, strict=True)):
            if not rel.matching("is_deleted"):
                continue
            key = _flag(rel, "is_deleted")
            alias = table.alias_or_name
            if any(
                c.name.lower() == key.lower() and (not c.table or c.table.lower() == alias.lower())
                for c in tree.find_all(exp.Column)
            ):
                continue
            test = exp.column(key, table=alias).eq(exp.Literal.number(0))
            if i:
                join = joins[i - 1]
                join.set("on", exp.and_(join.args["on"], test))
            else:
                tree.where(test, copy=False)
            notes.append("按各来源独立排除已删除记录")
    if notes:
        rendered = tree.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(rendered, read=dialect) == tree:
            return Candidate(
                rendered,
                "按业务对象和本层来源核对行条件。",
                len(tree.expressions),
                tuple(dict.fromkeys(notes)),
            )
