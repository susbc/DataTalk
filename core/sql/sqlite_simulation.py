"""只用于 SQLite 合成数据试算，保留待执行的原方言查询。"""

from sqlglot import exp


def _only(node, *keys):
    return all(not value or key in keys for key, value in node.args.items())


def _sum_by_key(source, key):
    """只允许 SELECT 键, SUM(金额) FROM 单表 GROUP BY 键，避免重复求值不确定的来源。"""
    if not (
        isinstance(source, exp.Subquery)
        and _only(source, "this", "alias")
        and source.alias
        and not source.alias_column_names
        and isinstance(key, exp.Column)
        and len(key.parts) == 2
        and key.table == source.alias
        and isinstance(source.this, exp.Select)
    ):
        return False
    query = source.this
    table = query.args.get("from_")
    group = query.args.get("group")
    if not (
        _only(query, "expressions", "from_", "group")
        and isinstance(table, exp.From)
        and isinstance(table.this, exp.Table)
        and isinstance(table.this.this, exp.Identifier)
        and _only(table.this, "this")
        and isinstance(group, exp.Group)
        and _only(group, "expressions")
        and len(query.expressions) == 2
    ):
        return False
    day, amount = query.expressions
    return (
        isinstance(day, exp.Alias)
        and day.alias == key.name
        and isinstance(day.this, exp.Column)
        and not day.this.table
        and group.expressions == [day.this]
        and isinstance(amount, exp.Alias)
        and day.alias.casefold() != amount.alias.casefold()
        and isinstance(amount.this, exp.Sum)
        and isinstance(amount.this.this, exp.Column)
        and not amount.this.this.table
        and not query.find(exp.Star)
    )


def emulate_full_join(tree: exp.Expression) -> exp.Expression:
    """用两次 LEFT JOIN 模拟日汇总的 FULL JOIN。其余形态交由 SQLite 正常判定。"""
    joins = list(tree.find_all(exp.Join))
    if len(joins) != 1 or joins[0].side != "FULL":
        return tree
    join = joins[0]
    select = join.parent
    on = join.args.get("on")
    if not (
        isinstance(select, exp.Select)
        and isinstance(select.parent, exp.Subquery)
        and _only(select, "expressions", "from_", "joins")
        and isinstance(select.args.get("from_"), exp.From)
        and _only(join, "this", "side", "kind", "on")
        and join.kind in ("", "OUTER")
        and isinstance(on, exp.EQ)
    ):
        return tree
    first, second = select.args["from_"].this, join.this
    if not (_sum_by_key(first, on.this) and _sum_by_key(second, on.expression)):
        return tree
    if first.alias.casefold() == second.alias.casefold():
        return tree
    # 两个分支的投影必须是逐行计算的标量，聚合、排序和窗口留在外层。
    for column in select.expressions:
        if not isinstance(column, exp.Alias) or not isinstance(column.this, exp.Coalesce):
            return tree
        for arg in column.this.iter_expressions():
            if isinstance(arg, exp.Literal):
                continue
            if (
                not isinstance(arg, exp.Column)
                or arg.table not in (first.alias, second.alias)
                or arg.is_star
            ):
                return tree

    result = tree.copy()
    left, right = select.copy(), select.copy()
    left.args["joins"][0].set("side", "LEFT")
    right.args["from_"].set("this", second.copy())
    reverse = right.args["joins"][0]
    reverse.set("this", first.copy())
    reverse.set("side", "LEFT")
    # ON 是普通等值判断，匹配成功时左键必非 NULL。UNION ALL 保留两侧各自的空键。
    right = right.where(on.this.copy().is_(exp.Null()), copy=False)
    result.find(exp.Join).parent.replace(exp.union(left, right, distinct=False, copy=False))
    return result


def emulate_global_having(tree: exp.Expression) -> exp.Expression:
    """旧版模拟库用外层筛选全表聚合，空表上的 COUNT(*) 仍产生一行。"""
    if not isinstance(tree, exp.Select) or tree.args.get("group") or not tree.args.get("having"):
        return tree
    # 只转换对唯一输出的聚合值所作的数值比较，不猜测同名输入列或未投影的指标。
    if len(tree.expressions) != 1 or tree.find(exp.Window, exp.Subquery, exp.With):
        return tree
    item = tree.expressions[0]
    check = tree.args["having"].this
    if not (
        isinstance(item, exp.Alias)
        and isinstance(item.this, (exp.Count, exp.Sum, exp.Avg, exp.Max, exp.Min))
        and isinstance(check, (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ, exp.NEQ))
        and check.this == item.this
        and isinstance(check.expression, exp.Literal)
        and check.expression.is_number
    ):
        return tree
    inner = tree.copy()
    inner.set("having", None)
    value = exp.Column(this=item.args["alias"].copy(), table=exp.to_identifier("totals"))
    predicate = check.copy()
    predicate.set("this", value.copy())
    return exp.select(value).from_(inner.subquery(alias="totals")).where(predicate)
