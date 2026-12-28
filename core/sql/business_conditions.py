"""普通生成链的业务检查。按查询块和别名核对，不猜测或重写业务条件。"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field

from sqlglot import exp
from sqlglot.optimizer.scope import Scope


@dataclass(frozen=True)
class _Field:
    scope: Scope
    alias: str
    table: str
    name: str


def _source(scope: Scope, column: exp.Column, levels) -> _Field | None:
    """仅相关子查询能向外找，不能穿透投影或别名遮蔽。"""
    alias, name = column.table.lower(), column.name.lower()
    while scope:
        visible = levels.get(scope, {})
        owners = [a for a, fields in visible.items() if fields is None or name in fields]
        if (alias and alias in visible) or (not alias and owners):
            if not alias and len(owners) != 1:
                return None
            key = alias or owners[0]
            if not visible[key]:
                return None
            source = next((s for a, s in scope.sources.items() if a.lower() == key), None)
            if isinstance(source, exp.Table):
                return _Field(scope, key, source.name.lower(), name)
            return None
        scope = scope.parent if scope.can_be_correlated else None
    return None


@dataclass
class _Predicates:
    values: dict[tuple[str, str], str] = field(default_factory=dict)
    mentioned: set[tuple[str, str]] = field(default_factory=set)
    links: list[tuple[_Field, _Field]] = field(default_factory=list)
    rejects_null: dict[str, str] = field(default_factory=dict)
    is_null: set[str] = field(default_factory=set)


def _conjuncts(clause):
    """展开任意嵌套括号中的 AND，但绝不从 OR、NOT 或子查询中抽取单个分支。"""
    stack = [clause]
    while stack:
        node = stack.pop().unnest()
        if isinstance(node, exp.And):
            stack.extend((node.expression, node.this))
        else:
            yield node


def _predicates(clause, scope, levels) -> _Predicates:
    result = _Predicates()
    if clause is None:
        return result
    # 复杂条件包括 OR、参数、表达式等，无法确认时仅提示复核。
    for col in clause.find_all(exp.Column):
        if col.find_ancestor(exp.Select) is scope.expression:
            ref = _source(scope, col, levels)
            if ref and ref.scope is scope:
                result.mentioned.add((ref.alias, ref.name))
    for node in _conjuncts(clause):
        # 只判断必须成立的直接比较。OR、COALESCE 或 IS NULL 可能允许补空行。
        negated = isinstance(node, exp.Not)
        test = node.this.unnest() if negated else node
        if isinstance(test, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE,
                             exp.Like, exp.In, exp.Between, exp.Is)):
            for operand in (test.this, test.expression):
                if not isinstance(operand, exp.Column):
                    continue
                ref = _source(scope, operand, levels)
                alias = ref.alias if ref and ref.scope is scope else operand.table.lower()
                if alias in levels[scope]:
                    if isinstance(test, exp.Is) and isinstance(test.expression, exp.Null):
                        if not negated:
                            result.is_null.add(alias)
                            continue
                    elif isinstance(test, exp.Is) and negated:
                        continue
                    result.rejects_null.setdefault(alias, operand.name.lower())
        if negated and isinstance(test, exp.Column) and test.name.lower() == "is_deleted":
            ref = _source(scope, test, levels)
            if ref and ref.scope is scope:
                result.values[ref.alias, ref.name] = "False"
                result.rejects_null.setdefault(ref.alias, ref.name)
        if isinstance(node, exp.In) and len(node.expressions) == 1:
            left, right = node.this, node.expressions[0]
        elif isinstance(node, (exp.EQ, exp.Is)):
            left, right = node.this, node.expression
            if isinstance(right, exp.Column):
                left, right = right, left
        else:
            continue
        if not isinstance(left, exp.Column) or not (ref := _source(scope, left, levels)):
            continue
        if isinstance(right, exp.Column):
            other = _source(scope, right, levels)
            if other and (ref.scope is not other.scope or ref.alias != other.alias):
                result.links.append((ref, other))
        elif ref.scope is scope and isinstance(right, (exp.Literal, exp.Boolean)):
            result.values[ref.alias, ref.name] = str(right.this)
    return result


def _check_identity(owner, peer, catalog, predicates, where, errors, warnings):
    """不同实体 ID 之间的关联。联合唯一键来自数据库，枚举含义仅来自字段注释。"""
    key = owner.name
    if not key.endswith("_id") or key == peer.name or not (peer.name.endswith("_id") or peer.name == "id"):
        return
    columns = catalog[owner.table]
    kind = key[:-2] + "type"
    if kind not in columns or key not in columns:
        return
    field_info = columns[key]
    declared = (field_info.get("type_discriminator") or "").lower() == kind
    other_comment = catalog[peer.table].get(peer.name, {}).get("column_comment") or ""
    text = (field_info.get("column_comment") or "").casefold()
    enum = columns[kind].get("column_comment") or ""
    codes = {value for value, entity in re.findall(r"(\d+)\s*[-=]\s*([一-鿿]+)", enum)
             if entity + "id" in text and entity in other_comment}
    code = next(iter(codes)) if len(codes) == 1 else None
    if not declared and not code:
        return
    predicate = (owner.alias, kind)
    value = predicates.values.get(predicate, where.values.get(predicate))
    if value is not None:
        if code and value != code:
            warnings.append(f"请核对 {owner.alias}.{kind} 的取值，关联对象在字段注释中对应 {code}。")
        return
    if predicate in predicates.mentioned or predicate in where.mentioned:
        warnings.append(f"请核对 {owner.alias}.{kind} 的复杂筛选条件是否限定了关联对象类型。")
        return
    message = f"{owner.alias}.{key} 关联 {peer.alias}.{peer.name} 时缺少对象类型条件 {owner.alias}.{kind}"
    if code:
        message += f"（按字段注释请核对 {owner.alias}.{kind} = {code}）"
    (errors if declared and errors is not None else warnings).append(message)


_AMOUNT = re.compile(r"(?:^|_)(?:amount|amt|price|balance|fee|revenue|cost|sales)(?:_|$)|金额|余额|费用|额度|单价", re.I)


def _unique(columns, keys):
    """联合主键须全部命中；对象 ID 只有在限定类型后才可能唯一。"""
    primary = {name for name, col in columns.items() if col.get("is_primary_key")}
    return bool(primary and primary <= keys) or any(
        columns.get(key, {}).get("is_unique")
        or (columns.get(key, {}).get("type_discriminator") or "").lower() in keys
        for key in keys
    )


def _conditional_count(aggregate):
    """只比较单分支、未命中返回 NULL 的 COUNT(CASE ... THEN 列 END)。"""
    if not isinstance(aggregate, exp.Count):
        return None
    arg = aggregate.this
    if isinstance(arg, exp.Distinct) and len(arg.expressions) == 1:
        arg = arg.expressions[0]
    if (not isinstance(arg, exp.Case) or arg.this or arg.args.get("default")
            or len(arg.args["ifs"]) != 1):
        return None
    branch = arg.args["ifs"][0]
    value = branch.args.get("true")
    if isinstance(value, exp.Column):
        return value, set(_conjuncts(branch.this))
    return None


def _check_subset(select, question, warnings):
    """只在明确要求两个统计口径时比较同一投影块中的聚合表达式。"""
    if not re.search(r"其中|转化|数(?:和|与|及)[^，。；]{1,24}数|(?:总数|总量|全部|所有).*(?:命中|符合条件|满足条件)", question):
        return False
    aggregates = [p.unalias() for p in select.selects if isinstance(p.unalias(), (exp.Count, exp.Sum))]
    if len(set(aggregates)) < len(aggregates):
        warnings.append("不同统计项使用了相同的聚合表达式，请核对子集筛选条件。")
    elif len(aggregates) == 2 and "其中" in question:
        first, second = map(_conditional_count, aggregates)
        if first and second and first[0] == second[0]:
            where = select.args.get("where")
            shared = set(_conjuncts(where.this)) if where else set()
            if first[1] - shared and second[1] - shared and (first[1] - shared).isdisjoint(second[1]):
                warnings.append("两项条件计数使用独立筛选，请核对第二项是否需要同时满足第一项的条件。")
    return len(aggregates) >= 2


def _check_aggregates(scope, levels, catalog, joins, where, question, warnings):
    select = scope.expression
    group = select.args.get("group")
    if group and re.search(r"合计|加总|累计|总额|总金额|汇总|求和|总和", question):
        grouped = defaultdict(set)
        for item in group.expressions:
            if isinstance(item, exp.Column) and (ref := _source(scope, item, levels)):
                grouped[ref.alias].add(ref.name)
        for i, item in enumerate(select.selects, 1):
            column = item.unalias()
            if not isinstance(column, exp.Column) or not (ref := _source(scope, column, levels)):
                continue
            if any(
                (isinstance(key, exp.Literal) and key.is_int and key.this == str(i))
                or (isinstance(key, exp.Column) and not key.table and key.name.lower() == item.alias.lower())
                for key in group.expressions
            ):
                continue
            columns = catalog[ref.table]
            if (ref.name not in grouped[ref.alias] and not _unique(columns, grouped[ref.alias])
                    and (_AMOUNT.search(ref.name) or _AMOUNT.search(columns.get(ref.name, {}).get("column_comment") or ""))):
                warnings.append(f"{ref.alias}.{ref.name} 未聚合也未列入 GROUP BY，请核对是否需要按组求和。")

    paired = _check_subset(select, question, warnings)
    if not joins:
        return
    # 直接连接明细时，主表上的计数、金额可能重复。右表已按键去重或预聚合
    # 的派生表不在 _source 的物理表范围内，不据此推断其基数。
    metrics = defaultdict(set)
    for agg in scope.find_all(exp.Count, exp.Sum):
        if isinstance(agg.this, exp.Distinct) or agg.find_ancestor(exp.Window, exp.Select) is not select:
            continue
        if isinstance(agg, exp.Count) and not isinstance(agg.this, exp.Column):
            if paired and isinstance(agg.this, (exp.Star, exp.Literal)):
                metrics["*"].add("COUNT")
            continue
        for col in agg.find_all(exp.Column):
            if col.find_ancestor(exp.Select) is select:
                ref = _source(scope, col, levels)
                if ref and ref.scope is scope:
                    metrics[ref.alias].add(agg.key.upper())
    if not metrics:
        return
    for join, on in joins:
        right = join.this.alias_or_name.lower()
        if right in where.is_null or join.side not in {"", "LEFT"} or join.kind in {"SEMI", "ANTI"}:
            continue
        links = [(a, b) if b.alias == right else (b, a) for a, b in on.links
                 if a.scope is b.scope is scope and right in (a.alias, b.alias)]
        if not links:
            continue
        detail = catalog[links[0][1].table]
        keys = {r.name for _, r in links}
        keys.update(name for block in (where, on) for alias, name in block.values if alias == right)
        if _unique(detail, keys):
            continue
        for left, child in links:
            # INNER JOIN 后的 COUNT(*) 也常用于统计明细笔数，不能视为左侧实体计数。
            methods = metrics.get(left.alias, set())
            if join.side == "LEFT":
                methods = methods | metrics.get("*", set())
            if not methods:
                continue
            left_keys = {a.name for a, _ in links if a.alias == left.alias}
            both_sums = "SUM" in methods and "SUM" in metrics.get(right, ())
            if _unique(catalog[left.table], left_keys) or both_sums or (paired and join.side == "LEFT"):
                warnings.append(
                    f"{right}.{child.name} 若有多条匹配，{'、'.join(sorted(methods))} 可能重复统计 {left.alias} 的记录，请核对是否需先按关联键汇总。"
                )
                break


def _check_membership(scope, levels, catalog, where, warnings):
    """IN 和 NOT IN 的投影相当于跨层匹配，只提示，不推断任意派生列的来源。"""
    parent = scope.expression.parent
    if not isinstance(parent, exp.Subquery) or not isinstance(parent.parent, exp.In):
        return
    other = parent.parent.this
    if not isinstance(other, exp.Column) or len(scope.expression.selects) != 1:
        return
    column = scope.expression.selects[0].unalias()
    if not isinstance(column, exp.Column):
        return
    owner = _source(scope, column, levels)
    peer = _source(scope.parent, other, levels)
    if owner and owner.scope is scope and peer:
        _check_identity(owner, peer, catalog, where, where, None, warnings)


def _check_path(join, on, scope, catalog, schema, warnings):
    """检查可解析的等值连接是否真正引入了新表。不同实体 ID 不能只因同类型直接相连。"""
    right = join.this.alias_or_name.lower()
    links = [(a, b) for a, b in on.links if a.scope is b.scope is scope]
    if not links:
        clause = join.args.get("on")
        if (isinstance(clause, exp.EQ) and isinstance(clause.this, exp.Column)
                and isinstance(clause.expression, exp.Column)
                and clause.this.table and clause.this.table == clause.expression.table):
            warnings.append(f"关联两端来自同一表别名，请核对 {right} 是否会产生交叉匹配。")
        return
    if not any((a.alias == right) != (b.alias == right) for a, b in links):
        warnings.append(f"连接条件中未找到 {right} 与前序表的等值关联，请核对是否会产生交叉匹配。")
    for a, b in links:
        if a.name == b.name or not a.name.endswith("_id") or not b.name.endswith("_id"):
            continue
        if a.name.endswith("_" + b.name) or b.name.endswith("_" + a.name):
            continue
        if any((catalog[f.table].get(f.name, {}).get("type_discriminator")
                or f.name[:-2] + "type" in catalog[f.table]) for f in (a, b)):
            continue
        if any({e.get("from_table"), e.get("to_table")} == {a.table, b.table}
               for e in schema.get("relationships") or ()):
            continue
        if any(a.name in fields and b.name in fields for name, fields in catalog.items()
               if name not in (a.table, b.table)):
            warnings.append(f"{a.alias}.{a.name} 与 {b.alias}.{b.name} 可能标识不同对象，请核对是否缺少中间表。")


def _risk_in_share(select, scope, levels, field, alias, name, risk, question):
    """比例中的风险条件限定分子，不能用它过滤构成分母的整组。"""
    if not re.search(r"占比|比例|比值|份额|几成|比重", question):
        return False
    # 和已有枚举修正器共用同一个字段注释解析器。
    from .filter_repair import _enum

    value = _enum(field, risk)
    if value is None:
        return False
    for item in select.selects:
        for div in item.find_all(exp.Div):
            for case in div.this.find_all(exp.Case):
                if case.find_ancestor(exp.Select) is not select or not case.find_ancestor(exp.AggFunc):
                    continue
                for branch in case.args["ifs"]:
                    tests = _predicates(branch.this, scope, levels)
                    if tests.values.get((alias.lower(), name)) == value:
                        return True
    return False


def _risk_in_complements(select, scope, levels, field, alias, name, risk, question):
    """分别统计某等级和非该等级的账户时，两列条件不能挪进全局 WHERE。"""
    from .filter_repair import _enum

    code = _enum(field, risk)
    if code is None or re.search(r"(?:只看|只算|只统计|仅限|排除|剔除|不含).{0,6}[高中低]风险", question):
        return False
    requested = re.findall(
        r"风险等级(?:编码)?(为|不为|等于|不等于)([0-9]+)的?(?:账户数|户数|账户数量)", question
    )
    if len(requested) != 2 or {(op.startswith("不"), n) for op, n in requested} != {
        (True, code), (False, code)
    }:
        return False
    seen = set()
    for item in select.selects:
        agg = item.unalias()
        if not isinstance(agg, exp.Sum) or not isinstance(agg.this, exp.Case):
            continue
        case = agg.this
        branches = case.args.get("ifs") or []
        if (case.this is not None or len(branches) != 1
                or case.args.get("default") != exp.Literal.number(0)
                or branches[0].args.get("true") != exp.Literal.number(1)):
            continue
        test = branches[0].this
        if not isinstance(test, (exp.EQ, exp.NEQ)) or test.expression != exp.Literal.number(code):
            continue
        col = test.this
        ref = _source(scope, col, levels) if isinstance(col, exp.Column) else None
        if ref and ref.scope is scope and ref.alias == alias.lower() and ref.name == name:
            seen.add(type(test))
    return seen == {exp.EQ, exp.NEQ}


def _risk_in_subset(select, scope, levels, field, alias, name, question):
    """明确要求总人数和风险子集时，核实同一来源的两次去重及完整的等级集合。"""
    if not re.search(r"总(?:人数|数)[^。；]*其中[^。；，]{0,24}中高风险", question):
        return False
    if re.search(r"(?:仅|只|排除|不含|不计|不算|非|不是|没有|未)[^。；，]{0,10}中高风险", question):
        return False
    from .filter_repair import _enum

    expected = {_enum(field, label) for label in ("中", "高")}
    if None in expected or len(expected) != 2:
        return False
    codes = re.findall(r"风险等级(?:编码)?(?:为|是|=)(\d+)(?:或|和|、)(\d+)", question)
    if any(set(pair) != expected for pair in codes):
        return False
    totals, subsets = set(), set()
    for item in select.selects:
        count = item.unalias()
        if not isinstance(count, exp.Count) or not isinstance(count.this, exp.Distinct):
            continue
        args = count.this.expressions
        if len(args) == 1 and isinstance(args[0], exp.Column):
            totals.add(_source(scope, args[0], levels))
            continue
        conditional = _conditional_count(count)
        if not conditional:
            continue
        col, tests = conditional
        ref = _source(scope, col, levels)
        if not ref or ref.scope is not scope or ref.alias != alias.lower() or len(tests) != 1:
            continue
        test = next(iter(tests))
        if not isinstance(test, exp.In) or not isinstance(test.this, exp.Column):
            continue
        risk = _source(scope, test.this, levels)
        if (risk and risk.scope is scope and risk.alias == ref.alias and risk.name == name
                and all(isinstance(v, exp.Literal) and v.is_int for v in test.expressions)
                and {v.this for v in test.expressions} == expected):
            subsets.add(ref)
    return bool(totals & subsets)


def check_business_conditions(levels, schema, question, warnings):
    """返回有数据库约束依据的错误，其余风险只给用户复核，不能据此授权。"""
    catalog = defaultdict(dict)
    for column in schema.get("columns") or ():
        table, name = column.get("table_name"), column.get("column_name")
        if table and name:
            catalog[table.lower()][name.lower()] = column

    errors = []
    question = (question or "").partition("已有 SQL：")[0]
    exclude_deleted = re.search(
        r"未删|没有删除|(?:忽略|排除|不含|不算|剔除|过滤掉)[^，。；]{0,16}删除|已删除[^，。；]{0,16}不参与", question
    )
    for scope, sources in levels.items():
        select = scope.expression
        clause = select.args.get("where")
        where = _predicates(clause.this if clause else None, scope, levels)
        filters = dict(where.values)
        blocks = [where]
        joins = []
        for join in select.args.get("joins") or ():
            on = _predicates(join.args.get("on"), scope, levels)
            _check_path(join, on, scope, catalog, schema, warnings)
            joins.append((join, on))
            blocks.append(on)
            right = join.this.alias_or_name.lower()
            if join.side == "LEFT":
                if name := where.rejects_null.get(right):
                    warnings.append(f"WHERE 中的 {right}.{name} 筛选会排除 LEFT JOIN 未匹配行，请核对是否应放在 ON 中。")
                filters.update({k: v for k, v in on.values.items() if k[0] == right})
            elif not join.side:
                filters.update(on.values)

        _check_membership(scope, levels, catalog, where, warnings)
        _check_aggregates(scope, levels, catalog, joins, where, question, warnings)
        # “最高风险等级”是求极值；多个等级同组出现通常由 HAVING 核验。
        risks = set(re.findall(r"(?<!最)([高中低])风险", question))
        if scope.parent is None and len(risks) == 1:
            risk = risks.pop()
            having = select.args.get("having")
            for alias, table in scope.sources.items():
                if not isinstance(table, exp.Table):
                    continue
                for name, field in catalog[table.name.lower()].items():
                    if (re.search(r"风[控险]等级", field.get("column_comment") or "")
                            and not (having and any(c.name.lower() == name for c in having.find_all(exp.Column)))
                            and not any((alias.lower(), name) in block.mentioned for block in blocks)
                            and not _risk_in_subset(select, scope, levels, field, alias, name, question)
                            and not _risk_in_complements(select, scope, levels, field, alias, name, risk, question)
                            and not _risk_in_share(select, scope, levels, field, alias, name, risk, question)):
                        warnings.append(f"未找到 {alias}.{name} 的风险等级条件，请核对筛选范围。")
        # 每条连接只依据自身 ON 和当前 WHERE，不能借用另一条连接的类型条件。
        for block in blocks:
            for a, b in block.links:
                for owner, peer in ((a, b), (b, a)):
                    if owner.scope is scope:
                        _check_identity(owner, peer, catalog, block, where, errors, warnings)
        if exclude_deleted:
            for alias, fields in sources.items():
                if (fields and "is_deleted" in fields
                        and any(a.lower() == alias and isinstance(t, exp.Table) for a, t in scope.sources.items())
                        and filters.get((alias, "is_deleted")) not in {"0", "False"}):
                    warnings.append(f"请核对 {alias}.is_deleted 是否已排除逻辑删除记录。")
    warnings[:] = list(dict.fromkeys(warnings))
    return list(dict.fromkeys(errors))
