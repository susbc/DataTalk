"""只证明单层原稿的一次分层。先绑定关系角色，再把外层列展开回底层表达式。"""

from collections import Counter

from sqlglot import Dialect, ErrorLevel, exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.helper import find_new_name

from .business_conditions import _conjuncts
from .candidate_plan import Catalog
from .plan_constraints import _scope_conflicts
from .structured_plan import _NODES, _aggregate, _layers, _require, _validate_layer
from .validator import is_safe_read_query
from .window_candidate import _supported

_ERRORS = (
    SqlglotError,
    ValueError,
    TypeError,
    AttributeError,
    KeyError,
    IndexError,
    RecursionError,
    OverflowError,
)
_CLAUSES = set(
    "select table tablealias from join where group having limit offset with cte subquery".split()
)


_ORDERED_WINDOWS = {
    "lag",
    "lead",
    "rownumber",
    "rank",
    "denserank",
    "firstvalue",
    "lastvalue",
    "ntile",
}


def _bind(node, sources, previous):
    def resolve(col):
        if not isinstance(col, exp.Column):
            return col
        _require(not col.db and not col.catalog)
        field = col.name.lower()
        choices = [
            s[field]
            for k, s in sources.items()
            if field in s and (not col.table or col.table.lower() == k)
        ]
        _require(len(choices) == 1)
        role, ref = choices[0]
        return previous[ref].copy() if previous else exp.column(ref, table=f"r{role}")

    values = [p.unalias().transform(resolve) for p in node.selects]
    aliases = {p.alias.lower(): v for p, v in zip(node.selects, values, strict=True) if p.alias}
    _require(len(aliases) == sum(bool(p.alias) for p in node.selects))

    def expand(col):
        if isinstance(col, exp.Column) and not col.table and col.name.lower() in aliases:
            name = col.name.lower()
            if any(name in s for s in sources.values()):
                _require(aliases[name] == resolve(col))
            return aliases[name].copy()
        return resolve(col)

    return values, resolve, expand


def _parse(sql, dialect):
    _require(dialect in {"mysql", "sqlite", "hive"})
    _require(isinstance(sql, str) and len(sql) <= 4096 and is_safe_read_query(sql, dialect))
    tree = parse_one(sql, read=dialect)
    _require(all(n.key in _NODES or n.key in _CLAUSES for n in tree.walk()))
    _require(not any(n.comments for n in tree.walk()))
    _require(not any(n.args.get("recursive") for n in tree.find_all(exp.With)))
    _require(not any(a.columns for a in tree.find_all(exp.TableAlias)))
    _require(sum(1 for _ in tree.find_all(exp.Column)) <= 64)
    _require(not any(x.this.unnest().is_int for x in tree.find_all(exp.Ordered)))
    for window in tree.find_all(exp.Window):
        if window.this.key in _ORDERED_WINDOWS:
            _require(window.args.get("order"))
    return tree


def _signature(sql, catalog, window, original):
    tree = _parse(sql, catalog.dialect)
    layers = list(_layers(tree, catalog))
    _require(len(layers) == (1 if original else 2))
    base, _, relations = layers[0]
    _require(relations and not base.args.get("distinct"))
    tables = [base.args["from_"].this, *(j.this for j in base.args.get("joins") or ())]
    for t in tables:
        _require(isinstance(t.this, exp.Identifier))
        _require(all(k in {"this", "alias", "db", "catalog"} or not v for k, v in t.args.items()))
    relations = [t.parts for t in tables]
    if window:
        _require(not tree.find(exp.Group, exp.Having))
        _require(not any(_aggregate(a) for a in tree.find_all(exp.AggFunc)))
    else:
        # 不猜测缺失的内层聚合粒度，也不把 GROUP BY 序号跨投影搬运。
        _require(not tree.find(exp.Window))
        group = base.args["group"]
        _require(group and all(k.find(exp.Column) for k in group.expressions))
    if not original:
        _require(layers[-1][2] == [0] and not any(_scope_conflicts(tree)))
        _require(not any(tree.args.get(k) for k in ("joins", "group", "having", "distinct")))
        _require(not any(base.args.get(k) for k in ("limit", "offset", "order")))
        _require(not any(w.find_ancestor(exp.Select) is tree for w in tree.find_all(exp.Window)))

    early, late = Counter(), Counter()
    lifted = False
    previous = []
    for i, (node, sources, _) in enumerate(layers):
        _require(not any(p.is_star for p in node.selects))
        if not original:
            _validate_layer(node, sources)

        values, resolve, expand = _bind(node, sources, previous)
        if not i:
            # 连接类型、条件及同表在各位置的角色都必须保留。表名由 relations 单独比较。
            joins = []
            for item in node.args.get("joins") or ():
                join = item.transform(resolve)
                join.set("this", None)
                joins.append(join)
            keys = node.args.get("group")
            grain = keys.transform(resolve) if keys else None
        for key in ("where", "having"):
            if clause := node.args.get(key):
                for part in _conjuncts(clause.this):
                    term = part.transform(expand if original else resolve)
                    moved = term.find(exp.Window if window else exp.AggFunc)
                    after = i or key == "having"
                    if not original:
                        _require(after or not moved)
                        _require(not part.find(exp.Window, exp.AggFunc) or key == "having")
                    lifted |= not after and moved is not None
                    (late if after or moved else early)[term] += 1
        order = node.args.get("order")
        ordering = order.transform(expand) if order else None
        previous = values
    if original:
        _require(lifted or not window and any(_scope_conflicts(tree)))
    elif not window and any(
        a.find_ancestor(exp.Select) is tree for a in tree.find_all(exp.AggFunc)
    ):
        # 仅允许外层对每组的单项指标再做一次汇总，避免把计数对象从明细改成分组。
        _require(len(values) == 1 and isinstance(values[0], exp.AggFunc))
        _require(isinstance(values[0].this, exp.AggFunc))
    page = tree.args.get("limit"), tree.args.get("offset")
    return relations, joins, grain, early, late, values, ordering, page


def scope_preserves(original, proposed, dialect, schema, report) -> bool:
    """仅供已通过授权、字段校验及试算的候选使用。无法证明整棵表达式等价时拒绝。"""
    try:
        gaps = {report.outcome, *report.missing}
        kinds = gaps & {"window_scope", "aggregate_scope"}
        _require(len(kinds) == 1 and "binding" not in gaps)
        catalog = Catalog(schema, dialect)
        window = "window_scope" in kinds
        return _signature(original, catalog, window, True) == _signature(
            proposed, catalog, window, False
        )
    except _ERRORS:
        return False


def lift_window_filter(original, dialect) -> str | None:
    """按完整窗口表达式建立中间列。普通谓词先于窗口，含窗口的整项谓词后置。"""
    try:
        inner = _parse(original, dialect)
        _require(_supported(inner, dialect) and not inner.find(exp.With, exp.Group, exp.Having))
        _require(not any(_aggregate(a) for a in inner.find_all(exp.AggFunc)))
        _require(not any(p.is_star for p in inner.selects))
        _require(not any(j.find(exp.Window) for j in inner.find_all(exp.Join)))
        where = inner.args["where"]
        aliases = {p.alias.lower() for p in inner.selects if p.alias}
        _require(len(aliases) == sum(bool(p.alias) for p in inner.selects))
        _require(
            not any(not c.table and c.name.lower() in aliases for c in where.find_all(exp.Column))
        )
        taken = {i.name.lower() for i in inner.find_all(exp.Identifier)}
        fields = {}

        def reference(value):
            if not isinstance(value, (exp.Column, exp.Window)):
                return value
            if value not in fields:
                alias = find_new_name(taken, f"_v{len(fields)}")
                fields[value] = alias
                taken.add(alias)
            return exp.column(fields[value])

        early, late = [], []
        for term in _conjuncts(where.this):
            if term.find(exp.Window):
                late.append(term.transform(reference))
            else:
                early.append(term)
        _require(late)
        outer = exp.Select()
        for item in inner.selects:
            value = item.transform(reference)
            if isinstance(item, exp.Column):
                value = value.as_(item.this.copy())
            outer.append("expressions", value)
        if order := inner.args.get("order"):

            def order_key(node):
                if isinstance(node, exp.Column) and not node.table and node.name.lower() in aliases:
                    return node
                return reference(node)

            outer.set("order", order.transform(order_key))
        inner.set("order", None)
        for key in ("limit", "offset"):
            outer.set(key, inner.args.get(key))
            inner.set(key, None)
        inner.set("expressions", [item.copy().as_(name) for item, name in fields.items()])
        inner.set("where", exp.Where(this=exp.and_(*early)) if early else None)
        outer.set("where", exp.Where(this=exp.and_(*late)))
        query = outer.from_(inner.subquery(find_new_name(taken, "_values_by_row")))
        renderer = Dialect.get_or_raise(dialect).generator(unsupported_level=ErrorLevel.RAISE)
        if dialect == "sqlite":
            # SQLite 生成器默认把 DECIMAL 改成 REAL。仅本次渲染保留声明类型。
            renderer.TYPE_MAPPING = {}
        sql = renderer.generate(query)
        _require(_parse(sql, dialect) == query)
        return sql
    except _ERRORS:
        return None
