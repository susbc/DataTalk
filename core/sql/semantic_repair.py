"""对普通生成只尝试一次可解释的结构修正，候选必须重新走全套校验。"""
from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse_one
from sqlglot.errors import SqlglotError

from .account_consistency import repair_account
from .analytical_consistency import repair_analytical
from .ledger_consistency import repair_ledger
from .transaction_consistency import repair_transaction
from .aggregate_repair import repair_aggregate
from .business_conditions import _conjuncts
from .contract_repair import repair_contract
from .flow_repair import repair_flow
from .warehouse_consistency import repair_reporting
from .warehouse_repair import repair_warehouse
from .constraint_repair import repair_constraints
from .derived_consistency import repair_derived
from .detail_repair import repair_detail
from .dimension_repair import repair_dimension
from .entity_repair import repair_entity
from .filter_repair import repair_filters
from .grain_repair import repair_grain
from .group_extrema import repair_extrema
from .group_scope_repair import repair_group_scope
from .intersection_repair import repair_intersection
from .join_repair import repair_counterparty, repair_join
from .layer_repair import repair_layer
from .metric_repair import repair_metric
from .output_repair import repair_output
from .path_repair import repair_path
from .ratio_repair import repair_ratio
from .role_scope_repair import repair_role_scope
from .rollup_repair import repair_rollup
from .series_repair import repair_series
from .source_repair import repair_source
from .stored_repair import repair_stored


def _repair_projection(sql, dialect, schema):
    """仅在外层内连接中调整投影及其分组、排序引用，绝不改 ON 或过滤条件。"""
    stmt = parse_one(sql, read=dialect)
    if (not isinstance(stmt, exp.Select) or not 1 <= len(stmt.args.get("joins") or ()) <= 3
            or stmt.find(exp.SetOperation, exp.CTE, exp.Window, exp.Exists, exp.Hint)
            or any(n.comments or (isinstance(n, exp.Identifier) and n.quoted) for n in stmt.walk())):
        return None
    source = stmt.args.get("from_")
    tables = [source and source.this, *(join.this for join in stmt.args["joins"])]
    if not all(isinstance(t, exp.Table) and isinstance(t.this, exp.Identifier)
               and not t.db and not t.catalog and not t.alias_column_names for t in tables):
        return None
    # 同一物理表的不同角色、跨表金额运算都需先核实业务口径。
    repeated = len({t.name.casefold() for t in tables}) != len(tables)
    if any(len({col.table for col in agg.find_all(exp.Column)}) > 1 for agg in stmt.find_all(exp.AggFunc)):
        return None
    fields = {
        t.alias_or_name: {c["column_name"] for c in schema.get("columns") or ()
                          if c.get("column_name") and c.get("table_name") == t.name}
        for t in tables
    }
    if not all(fields.values()) or len(fields) != len(tables):
        return None

    # 标量聚合可作为外层的比较条件。内层投影、连接和相关引用均保持原样，
    # 只允许外层直接投影从唯一来源取值，不能穿过同名别名或尝试修复内层错误。
    subqueries = list(stmt.find_all(exp.Subquery))
    if subqueries:
        sub = subqueries[0]
        inner = sub.this
        if (len(subqueries) != 1 or repeated or not isinstance(inner, exp.Select)
                or not sub.find_ancestor(exp.Where) or not isinstance(sub.parent, (exp.GT, exp.LT, exp.GTE, exp.LTE))
                or len(inner.selects) != 1 or not isinstance(inner.selects[0].unalias(), (exp.Avg, exp.Min, exp.Max))
                or inner.args.get("group") or any(t.alias_or_name.lower() in {k.lower() for k in fields}
                                                  for t in inner.find_all(exp.Table))):
            return None

    # 同名列只有在内连接的等值约束下才可互换，避免混淆两个角色或未匹配的维表行。
    equal = set()
    connected = {tables[0].alias_or_name}
    for join in stmt.args["joins"]:
        if join.side or join.kind not in ("", "INNER") or join.method or not join.args.get("on"):
            return None
        target = join.this.alias_or_name
        linked = False
        for edge in _conjuncts(join.args["on"]):
            if not isinstance(edge, exp.EQ) or not all(isinstance(c, exp.Column) for c in (edge.this, edge.expression)):
                return None
            a, b = edge.this, edge.expression
            if a.name not in fields.get(a.table, ()) or b.name not in fields.get(b.table, ()):
                return None
            if (a.table == target and b.table in connected) or (b.table == target and a.table in connected):
                linked = True
                if a.name == b.name:
                    equal.add((a.name, frozenset((a.table, b.table))))
        if not linked:
            return None
        connected.add(target)
    fixes = {}
    for col in stmt.find_all(exp.Column):
        if col.find_ancestor(exp.Select) is not stmt:
            continue
        if not col.table or col.is_star or col.name in fields.get(col.table, ()):
            continue
        if (col.table not in fields or col.db or col.catalog or not isinstance(col.this, exp.Identifier)
                or col.find_ancestor(exp.Join, exp.Where, exp.Having, exp.Qualify, exp.Case, exp.If)):
            return None
        owners = [alias for alias, names in fields.items() if col.name in names]
        if subqueries and (len(owners) != 1 or not isinstance(col.parent, (exp.Select, exp.Alias))):
            return None
        # 多角色维表不能互换。COUNT 引用了不存在的列，且仅有一张明细表
        # 拥有该标识时，修正计数对象不改变角色、连接条件或分组。
        if repeated and (len(owners) != 1 or not isinstance(col.parent, exp.Count)
                         or not col.name.lower().endswith(("_id", "_no"))):
            return None
        if len(owners) != 1 and not (len(owners) == 2 and (col.name, frozenset(owners)) in equal):
            return None
        fixes[col.table, col.name] = owners[0]
        col.set("table", exp.to_identifier(owners[0]))
    if len(fixes) != 1:
        return None
    (alias, name), owner = next(iter(fixes.items()))
    notes = [f"已按当前联表中的字段归属，将 {alias}.{name} 修正为 {owner}.{name}。"]
    group = stmt.args.get("group")
    if repeated and group:
        dims = {p.alias: p.unalias() for p in stmt.selects if p.alias and isinstance(p.unalias(), exp.Column)}
        if (len(dims) != len(stmt.selects) - 1 or len(dims) != len(group.expressions)
                or not all(isinstance(key, exp.Column) and not key.table and key.name in dims
                           for key in group.expressions)):
            return None
        if any(key in columns for key in dims for columns in fields.values()):
            # 输入表同名列在 GROUP BY 中可能遮蔽投影别名。
            group.set("expressions", [dims[key.name].copy() for key in group.expressions])
            notes.append("按各角色的原始列分组，避免输出别名与输入字段重名。")
    candidate = stmt.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
    if parse_one(candidate, read=dialect) == stmt:
        return candidate, notes
    return None


def repair_generation(sql, dialect, schema, question, *, binding_errors, allow_bridge):
    if (dialect not in ("mysql", "sqlite", "hive") or not question
            or re.search(r"已有\s*SQL|\bselect\b|\bwith\b", question, re.I)):
        return None
    try:
        if allow_bridge and all(
            e.startswith(("当前查询来源中不存在字段：", "未定义表或别名：", "字段不存在："))
            for e in binding_errors
        ):
            # 保留操作数的角色，避免常规列纠错将付款人和收款人绑定到同一别名。
            for repair in (repair_ledger, repair_analytical):
                if candidate := repair(sql, dialect, question, schema):
                    return candidate
            if candidate := repair_derived(sql, question, dialect, schema):
                return candidate
            adjusted, notes = repair_reporting(sql, question, dialect, schema)
            if notes and adjusted != sql:
                return adjusted, notes
        if allow_bridge and all(e.startswith(("未定义表或别名：", "字段不存在：")) for e in binding_errors):
            for check in (repair_transaction, repair_account):
                adjusted, notes = check(sql, question, dialect, schema)
                if notes and adjusted != sql:
                    return adjusted, notes
            for repair in (repair_flow, repair_warehouse):
                if candidate := repair(sql, dialect, schema, question):
                    return candidate
        # 仅在首次校验已定位到单个错误字段时，允许连同其所在分组一次性校正。
        if (allow_bridge and len(binding_errors) == 1 and binding_errors[0].startswith("字段不存在：")
                and (candidate := repair_group_scope(sql, dialect, schema, question))):
            return candidate
        if not binding_errors:
            for repair in (repair_group_scope, repair_ratio, repair_output, repair_layer):
                if candidate := repair(sql, dialect, schema, question):
                    return candidate
        if allow_bridge and all(e.startswith(("未定义表或别名：", "字段不存在：")) for e in binding_errors):
            for repair in (repair_role_scope, repair_entity):
                if candidate := repair(sql, dialect, schema, question):
                    return candidate
        if not binding_errors or all(e.startswith("未定义表或别名：") for e in binding_errors):
            if candidate := repair_stored(sql, dialect, schema, question):
                return candidate
        if (allow_bridge and len(binding_errors) == 1
                and binding_errors[0].startswith("未定义表或别名：")):
            return repair_rollup(sql, dialect, schema, question)
        if binding_errors and not all(e.startswith("字段不存在：") for e in binding_errors):
            return None
        # 只在有完整授权目录时推断新路径。多个结构变换不能互相递归触发。
        if allow_bridge:
            if not binding_errors and (candidate := repair_source(sql, dialect, schema, question)):
                return candidate
            if binding_errors and (candidate := repair_join(sql, dialect, schema, question)):
                return candidate
            for repair in (repair_path, repair_rollup, repair_counterparty):
                if candidate := repair(sql, dialect, schema, question):
                    return candidate
        base = (repair_intersection(sql, dialect, schema, question)
                or repair_extrema(sql, dialect, schema, question)
                or repair_detail(sql, dialect, schema, question))
        if binding_errors and not base:
            base = _repair_projection(sql, dialect, schema)
            if not base:
                return None
        elif not base:
            for repair in (repair_constraints, repair_dimension, repair_grain, repair_metric, repair_aggregate, repair_series):
                if base := repair(sql, dialect, schema, question):
                    break
        # 字段归属和筛选遗漏可以同时发生。只提交一个完整候选，统一重新校验。
        current, notes = base or (sql, [])
        if extra := repair_filters(current, dialect, schema, question):
            return extra[0], notes + extra[1]
        # 从已经恢复的投影和角色继续检查范围与单位，避免先补软删条件而漏掉主错误。
        if allow_bridge and not binding_errors and (extra := repair_contract(current, dialect, schema, question)):
            return extra[0], notes + extra[1]
        return base
    except (ValueError, SqlglotError, RecursionError):
        # 候选修正不支持当前语法时沿用原始校验结论。
        return None
