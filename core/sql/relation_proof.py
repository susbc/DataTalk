"""从投影逆推字段来源，并沿连接传播可能重复的度量。只处理能解析作用域的查询。"""

from __future__ import annotations

from dataclasses import dataclass, replace

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from .candidate_plan import Catalog
from .aggregate_repair import _unique_key
from .structured_plan import _primary_key

Origin = tuple[str, str]


@dataclass(frozen=True)
class Field:
    values: frozenset[Origin]
    repeated: bool = False
    unsafe: bool = False


@dataclass(frozen=True)
class RelationProof:
    columns: dict[str, Field]
    # 空集合表示至多一行，None 表示无唯一性证据。
    key: frozenset[str] | None
    joins: tuple[str, ...] = ()
    alternate: frozenset[str] = frozenset()

    @property
    def unsafe(self):
        return any(f.unsafe for f in self.columns.values())

    @property
    def outputs(self):
        return frozenset().union(*(f.values for f in self.columns.values()))

    def record(self):
        return dict(
            paths=[len(f.values) for f in self.columns.values()],
            joins=list(self.joins),
            fanout=self.unsafe,
        )


def _owner(col, sources):
    if col.table:
        return col.table.lower()
    owners = [k for k, v in sources.items() if col.name.lower() in v.columns]
    if len(owners) != 1:
        raise ValueError("字段来源不唯一")
    return owners[0]


def _merge(fields):
    fields = tuple(fields)
    return Field(
        frozenset().union(*(f.values for f in fields)),
        any(f.repeated for f in fields),
        any(f.unsafe for f in fields),
    )


def _value(expr, sources):
    if isinstance(expr, exp.Column):
        return sources[_owner(expr, sources)].columns[expr.name.lower()]
    if isinstance(expr, exp.Query):
        raise ValueError("相关子查询需要单独验证")
    if isinstance(expr, exp.Window):
        # 排序键、分区键不是所返回的值。
        return _value(expr.this, sources)
    if isinstance(expr, exp.Case):
        items = [i.args["true"] for i in expr.args["ifs"]]
        if expr.args.get("default"):
            items.append(expr.args["default"])
        return _merge(_value(i, sources) for i in items)
    if isinstance(expr, exp.If):
        return _merge(_value(expr.args[k], sources) for k in ("true", "false") if expr.args.get(k))
    result = _merge(_value(k, sources) for k in expr.iter_expressions())
    if isinstance(expr, (exp.Sum, exp.Avg, exp.Count)) and result.repeated:
        # COUNT(DISTINCT key) 可以挡住复制；SUM(DISTINCT amount) 会误合并同值的不同主体。
        if not (isinstance(expr, exp.Count) and isinstance(expr.this, exp.Distinct)):
            result = replace(result, unsafe=True)
    if isinstance(expr, exp.AggFunc) and not isinstance(expr.parent, exp.Window):
        return replace(result, repeated=False)
    return result


def _keys(on, left, right):
    if on is None:
        return set(), set()
    on = on.unnest()
    if isinstance(on, exp.And):
        a, b = _keys(on.this, left, right)
        c, d = _keys(on.expression, left, right)
        return a | c, b | d
    if isinstance(on, exp.EQ):
        for x, y in ((on.this, on.expression), (on.expression, on.this)):
            if (
                isinstance(x, exp.Column)
                and isinstance(y, exp.Column)
                and x.table.lower() in left
                and y.table.lower() == right
            ):
                return {(x.table.lower(), x.name.lower())}, {y.name.lower()}
    return set(), set()


def _multiply(proof):
    return replace(
        proof, columns={k: replace(v, repeated=True) for k, v in proof.columns.items()}, key=None
    )


def _combine(node, sources):
    first = node.args["from_"].this.alias_or_name.lower()
    bound = {first: sources[first]}
    key = sources[first].key
    preserved = {(first, k) for k in key} if key is not None else None
    unique = {(first, k) for k in sources[first].alternate}
    joins = []
    # 同一分组内恒定的键也能约束右侧匹配数，例如 DISTINCT(主体,场景) 后按场景分组。
    group = node.args.get("group")
    fixed = set()
    if group and not set(group.args) - {"expressions"}:
        fixed = {
            (_owner(k, sources), k.name.lower())
            for k in group.expressions
            if isinstance(k, exp.Column)
        }
    for join in node.args.get("joins", ()):
        name = join.this.alias_or_name.lower()
        partner = sources[name]
        a, b = _keys(join.args.get("on"), bound, name)
        left = (preserved is not None and preserved <= a) or bool(unique & a)
        right = (partner.key is not None and partner.key <= b) or bool(partner.alternate & b)
        joins.append(("1" if left else "?") + ":" + ("1" if right else "?"))
        per_group = partner.key is not None and partner.key <= b | {
            col for t, col in fixed if t == name
        }
        if not right:
            if not per_group:
                bound = {k: _multiply(v) for k, v in bound.items()}
            preserved = None
            unique.clear()
        if left and not join.side:
            unique.update((name, k) for k in partner.alternate)
        if left and not join.side and partner.key is not None and preserved is None:
            preserved = {(name, k) for k in partner.key}
        bound[name] = partner if left else _multiply(partner)
    if set(bound) != set(sources):
        raise ValueError("关联范围不完整")
    return bound, preserved, joins, unique


def _project(node, sources):
    bound, key, joins, unique = _combine(node, sources)
    columns = {}
    direct = {}
    for i, item in enumerate(node.expressions):
        if item.is_star:
            raise ValueError("星号投影不能证明值来源")
        name = item.output_name.lower()
        if not name or name in columns:
            name = f"#{i}"
        expr = item.unalias().unnest()
        columns[name] = _value(expr, bound)
        if isinstance(expr, exp.Column):
            direct[(_owner(expr, bound), expr.name.lower())] = name
    if group := node.args.get("group"):
        key = {
            (_owner(k, bound), k.name.lower())
            for k in group.expressions
            if isinstance(k, exp.Column)
        }
        if len(key) != len(group.expressions) or set(group.args) - {"expressions"}:
            key = None
    elif any(
        not f.find_ancestor(exp.Window) and f.find_ancestor(exp.Select) is node
        for c in node.expressions
        for f in c.find_all(exp.AggFunc)
    ):
        key = set()
    projected = (
        frozenset(direct[k] for k in key) if key is not None and key <= direct.keys() else None
    )
    if node.args.get("distinct"):
        projected = frozenset(columns)
    alternate = frozenset(direct[k] for k in unique if k in direct) if not group else frozenset()
    return RelationProof(columns, projected, tuple(joins), alternate)


def trace(query, schema, dialect):
    """无约束元数据时只承认显式 GROUP BY / DISTINCT 证明的键。失败时不出具证明。"""
    try:
        cat = Catalog(schema, dialect)
        outputs = {}
        joins = []
        for scope in traverse_scope(
            parse_one(query, read=dialect) if isinstance(query, str) else query
        ):
            node = scope.expression
            if not isinstance(node, exp.Select) or scope.outer_columns:
                return
            sources = {}
            for alias, (_, source) in scope.selected_sources.items():
                if isinstance(source, exp.Table):
                    table = source.name.lower()
                    fields = cat.columns[table]
                    key = _primary_key(fields, dialect)
                    cols = {k: Field(frozenset({(table, k)})) for k in fields}
                    # 沿用图谱的非空单列唯一业务键约定。普通字段说明及不强制约束的 Hive 均不作证。
                    alternate = frozenset(
                        k
                        for k, c in fields.items()
                        if dialect != "hive"
                        and c.get("is_primary_key") is False
                        and c.get("is_nullable") is False
                        and _unique_key(fields, k)
                    )
                    ref = RelationProof(cols, frozenset(key) if key else None, alternate=alternate)
                else:
                    ref = outputs[id(source)]
                sources[alias.lower()] = ref
            result = _project(node, sources)
            outputs[id(scope)] = result
            joins.extend(result.joins)
        if outputs:
            return replace(result, joins=tuple(joins))
    except (
        SqlglotError,
        TypeError,
        AttributeError,
        ValueError,
        KeyError,
        RecursionError,
        IndexError,
    ):
        return


def conflicts(proof, contract):
    """只有投影里出现竞争指标，且指定来源没有流向结果时，才判为偷换口径。"""
    if not proof or not contract:
        return ()
    families = (
        {"balance", "balance_after", "frozen_balance"},
        {"trans_amount", "fee_amount", "actual_amount"},
        {"pay_amount", "refund_amount", "net_sales_amount"},
        {"total_net_amount", "total_pay_amount"},
        {"category_net_sales", "city_net_sales", "global_net_sales"},
    )
    names = {k for _, k in proof.outputs}
    # 同族多指标可能用其中一项分桶，另一项取平均。只有竞争字段未被要求时才视作替代。
    requested = {m.field for m in contract.measures}
    return tuple(
        m.field
        for m in contract.measures
        if (m.source, m.column) not in proof.outputs
        and m.operation in {"sum", "avg", "max", "min"}
        and any(m.field in group and (group - requested) & names for group in families)
    )
