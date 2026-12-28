"""将模型给出的分层关系计划编译为只读候选。此模块不执行 SQL，不接收样本数据。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field as data_field

from sqlglot import ErrorLevel, exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from .candidate_plan import Candidate, Catalog
from .column_binding import validate_column_bindings
from .validator import internal_tables, is_safe_read_query, validate_query_scope


# 模型只能提供单个子句的表达式。关系、连接、层次、行数和别名由编译器创建。
_NODES = frozenset(
    """identifier column literal boolean null star alias distinct paren
    add sub mul div mod neg eq neq gt gte lt lte nullsafeeq and or not is
    in between like case if coalesce nullif cast trycast datatype datatypeparam
    lower upper trim length concat substring replace round abs floor ceil
    count sum avg max min window order ordered windowspec rownumber rank denserank
    lag lead firstvalue lastvalue ntile date year month day timetostr timestrtotime
    tsordstodate tsordstotimestamp dateadd datesub tsordsadd interval var""".split()
)
_NAME = r"[A-Za-z_][A-Za-z_0-9]{0,63}"
_RESERVED = frozenset(
    "select with as from where into join on using union having group order by limit offset "
    "distinct insert create drop delete update set lock for table alter".split()
)
_KEYS = {
    "join": "joins",
    "from": "source",
    "where": "filter",
    "group_by": "group",
    "order_by": "order",
}
_FIELDS = frozenset(
    "name source joins filter group having select order limit distinct grain".split()
)


def _require(test):
    if not test:
        raise ValueError("计划存在歧义或包含未支持的结构")


def _unique(items):
    data = {}
    for key, value in items:
        _require(key not in data)
        data[key] = value
    return data


def _identifier(value):
    _require(
        isinstance(value, str) and re.fullmatch(_NAME, value) and value.lower() not in _RESERVED
    )
    return exp.to_identifier(value)


def _steps(content):
    _require(isinstance(content, str) and 0 < len(content) <= 8192)
    text = content.strip()
    if fence := re.fullmatch(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S | re.I):
        text = fence[1]
    plan = json.loads(text, object_pairs_hook=_unique)
    _require(isinstance(plan, dict) and plan.keys() <= {"steps", "intent", "final_select"})
    _require(isinstance(plan.get("intent", ""), str))
    steps = plan["steps"]
    _require(isinstance(steps, list) and 1 <= len(steps) <= 6)
    if "final_select" in plan:
        # 最终投影和其他层接受完全相同的校验，计入总步数。
        _require(len(steps) < 6 and isinstance(plan["final_select"], dict))
        steps = [*steps, plan["final_select"]]
    for i, raw in enumerate(steps, 1):
        _require(isinstance(raw, dict))
        step = _unique((_KEYS.get(k, k), v) for k, v in raw.items())
        _require(step.keys() <= _FIELDS and isinstance(step.get("grain", ""), str))
        name = _identifier(step.get("name", f"s{i}")).name
        yield name, step


def _check_expression(expr, clause):
    for node in expr.walk():
        _require(node.key in _NODES and not node.comments)
        if isinstance(node, exp.Identifier):
            _identifier(node.name)
        elif isinstance(node, exp.Column):
            _require(not node.db and not node.catalog)
        elif isinstance(node, exp.Alias):
            _require(node is expr and clause == "select")
        elif isinstance(node, exp.Star):
            _require(isinstance(node.parent, exp.Count))
        elif isinstance(node, exp.Var):
            _require(node.name.upper() in {"DAY", "MONTH", "YEAR", "HOUR", "MINUTE", "SECOND"})
        elif isinstance(node, exp.Window):
            _require(
                clause in ("select", "order") and not node.find_ancestor(exp.Window, exp.AggFunc)
            )
        elif isinstance(node, exp.AggFunc):
            _require(clause not in ("filter", "group", "on"))
            if aggregate := node.find_ancestor(exp.AggFunc):
                _require(
                    isinstance(aggregate.parent, exp.Window) and aggregate.parent.this is aggregate
                )


def _expressions(value, clause, dialect):
    # 各片段分别解析。若模型在表达式后插入其他子句，必须在组合前拒绝。
    key, prefix = {
        "select": ("expressions", "SELECT "),
        "filter": ("where", "SELECT 1 WHERE "),
        "on": ("where", "SELECT 1 WHERE "),
        "having": ("having", "SELECT 1 HAVING "),
        "group": ("group", "SELECT 1 GROUP BY "),
        "order": ("order", "SELECT 1 ORDER BY "),
    }[clause]
    values = [value] if isinstance(value, str) else value
    _require(isinstance(values, list) and 1 <= len(values) <= 24)
    out = []
    for fragment in values:
        _require(isinstance(fragment, str) and 0 < len(fragment.strip()) <= 1024)
        fragment.encode("utf-8")
        _require(not re.search(r";|--|/\*|\*/|#|[\x00-\x08\x0b\x0c\x0e-\x1f]", fragment))
        tree = parse_one(prefix + fragment, read=dialect)
        _require(isinstance(tree, exp.Select) and not tree.comments)
        _require({k for k, v in tree.args.items() if v} == {"expressions", key})
        if key == "expressions":
            items = tree.expressions
        elif key in ("group", "order"):
            part = tree.args[key]
            _require(not any(v for k, v in part.args.items() if k != "expressions"))
            items = part.expressions
        else:
            items = [tree.args[key].this]
        _require(items and (isinstance(value, str) or len(items) == 1))
        for item in items:
            _check_expression(item, clause)
            out.append(item)
    _require(len(out) <= 24)
    return out


def _join(data):
    if isinstance(data, dict):
        row = _unique(({"table": "source", "kind": "type"}.get(k, k), v) for k, v in data.items())
        _require(row.keys() <= {"source", "type", "on"})
        data = [row.get("type", "inner"), row["source"], row["on"]]
    _require(isinstance(data, list) and len(data) == 3 and isinstance(data[0], str))
    kind = " ".join(data[0].lower().split()).removesuffix(" join").removesuffix(" outer")
    _require(kind in ("left", "inner", "join"))
    return "LEFT" if kind == "left" else "", data[1], data[2]


def _connected(term, right):
    """每个 OR 分支都要约束两侧关系，不把两个单表筛选当成连接键。"""
    term = term.unnest()
    if isinstance(term, exp.And):
        return _connected(term.this, right) or _connected(term.expression, right)
    if isinstance(term, exp.Or):
        return _connected(term.this, right) and _connected(term.expression, right)
    if not isinstance(term, (exp.EQ, exp.NullSafeEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
        return False
    sides = [
        {c.table.lower() for c in expr.find_all(exp.Column) if c.table}
        for expr in (term.this, term.expression)
    ]
    return all(sides) and {right} in sides and any(right not in owners for owners in sides)


def _aggregate(node):
    # SUM(...) OVER 不折叠输入行，但 SUM(SUM(...)) OVER 的内层 SUM 仍是普通聚合。
    return isinstance(node, exp.AggFunc) and not (
        isinstance(node.parent, exp.Window) and node.parent.this is node
    )


def _check_grain(query, sources):
    """按单个 SELECT 的来源和表达式检查粒度，避免宽松执行器任取组内某行。"""
    group = query.args.get("group")
    having = query.args.get("having")
    aliases = {item.alias.lower(): item.unalias() for item in query.expressions if item.alias}
    _require(len(aliases) == sum(bool(item.alias) for item in query.expressions))
    if not group and not any(_aggregate(a) for a in query.find_all(exp.AggFunc)):
        if having:
            # 当前层无分组、聚合、窗口且谓词仅引用已绑定的输入字段时才可移至行过滤。
            columns = list(having.find_all(exp.Column))
            _require(columns and not query.find(exp.Window, exp.AggFunc))
            _require(all(c.table or c.name.lower() not in aliases for c in columns))
            predicate = exp.Paren(this=having.this.copy())
            if where := query.args.get("where"):
                predicate = exp.And(this=exp.Paren(this=where.this.copy()), expression=predicate)
            query.set("where", exp.Where(this=predicate))
            query.set("having", None)
        return

    def canonical(expr, clause):
        def resolve(node):
            if not isinstance(node, exp.Column):
                return node
            field = node.name.lower()
            if node.table:
                return exp.column(field, table=node.table.lower())
            owners = [alias for alias, columns in sources.items() if field in columns]
            if (
                clause != "select"
                and field in aliases
                and not node.find_ancestor(exp.Window, exp.AggFunc)
            ):
                target = canonical(aliases[field], "select")
                # 同名投影和来源列可能被不同引擎以不同优先级解析。
                if owners:
                    _require(len(owners) == 1 and target == exp.column(field, table=owners[0]))
                if clause != "order":
                    _require(not target.find(exp.Window))
                return target
            _require(len(owners) == 1)
            return exp.column(field, table=owners[0])

        return expr.transform(resolve).unnest()

    keys = set()
    for item in group.expressions if group else ():
        key = canonical(item, "group")
        _require(key.find(exp.Column) and not key.find(exp.Window, exp.AggFunc))
        keys.add(key)

    def check(node):
        if _aggregate(node) or node.unnest() in keys:
            return
        _require(not isinstance(node, exp.Column))
        for part in node.iter_expressions():
            check(part)

    for item in query.expressions:
        check(canonical(item.unalias(), "select"))
    if having:
        check(canonical(having.this, "having"))
    if order := query.args.get("order"):
        check(canonical(order, "order"))


def _layers(tree, catalog):
    """自底向上绑定物理列与派生层。每层的本地计算不包含子查询体。"""
    outputs = {}
    for i, scope in enumerate(traverse_scope(tree)):
        node = scope.expression
        _require(isinstance(node, exp.Select) and not scope.outer_columns)
        sources = {}
        relations = []
        for j, (alias, (_, source)) in enumerate(scope.selected_sources.items()):
            key = alias.lower()
            _require(key not in sources)
            if isinstance(source, exp.Table):
                fields = catalog.columns[source.name.lower()]
                columns = {name: name for name in fields}
                relations.append(tuple(x.name.lower() for x in source.parts))
            else:
                num, columns = outputs[id(source)]
                relations.append(num)
            _require(columns)
            sources[key] = {name: (j, ref) for name, ref in columns.items()}
        names = [item.output_name.lower() for item in node.expressions]
        if node is not tree:
            _require(len(set(names)) == len(names))
        outputs[id(scope)] = i, {name: k for k, name in enumerate(names) if name and name != "*"}
        yield node, sources, relations


def _validate_layer(node, sources):
    # 复用关系计划的分组检查，只验证此层。不能借窗口内聚合或子查询中聚合替外层作证。
    local = exp.Select(expressions=[item.copy() for item in node.expressions])
    for clause in ("group", "order", "having"):
        if part := node.args.get(clause):
            local.set(clause, part.copy())
    _require(not any(item.is_star for item in local.expressions))
    _require(not any(isinstance(item, exp.Query) and item is not local for item in local.walk()))
    _check_grain(local, sources)
    # 独立 SQL 只能校验，不能悄悄移动 HAVING 后仍然返回未经移动的原文。
    _require(not node.args.get("having") or local.args.get("having"))


@dataclass(frozen=True)
class _Unbound:
    field: str
    owner: int | None


def _shape(node, sources, relations):
    """校验每一层的来源和子句，按关系位置、字段名或上层投影位置对齐别名。"""
    tree = node.copy()
    tree.set("with_", None)
    aliases = {
        item.alias.lower(): k
        for k, item in enumerate(tree.expressions)
        if item.alias
        and not (
            isinstance(item.unalias(), exp.Column)
            and item.unalias().name.lower() == item.alias.lower()
        )
    }
    tree.set("expressions", [item.unalias() for item in tree.expressions])
    inputs = [tree.args["from_"], *(tree.args.get("joins") or ())]
    _require(len(inputs) == len(relations))
    for k, source in enumerate(inputs):
        target = source.this
        _require(isinstance(target, (exp.Table, exp.Subquery)))
        _require(
            not any(
                v for a, v in target.args.items() if a not in {"this", "alias", "db", "catalog"}
            )
        )
        source.set("this", exp.to_table(f"t{k}"))
        if isinstance(source, exp.Join) and source.kind == "INNER":
            source.set("kind", None)
    _require(not any(isinstance(n, exp.Query) and n is not tree for n in tree.walk()))
    for agg in tree.find_all(exp.Count):
        # COUNT(1) 与 COUNT(*) 都包括空值行。COUNT(列) 不能当作 COUNT(*)。
        if isinstance(agg.this, exp.Literal) and not agg.expressions:
            agg.set("this", exp.Star())

    refs = []

    def bind(part):
        if isinstance(part, exp.Column):
            owner, field = part.table.lower(), part.name.lower()
            if (
                not owner
                and field in aliases
                and part.find_ancestor(exp.Group, exp.Having, exp.Order)
                and not part.find_ancestor(exp.Window, exp.AggFunc)
            ):
                ref = ("alias", aliases[field])
            else:
                owners = [
                    cols
                    for alias, cols in sources.items()
                    if (not owner or owner == alias) and field in cols
                ]
                if not owners:
                    # ON 中修正限定符可能使关联键退化为自比较。
                    _require(not part.find_ancestor(exp.Join))
                    # 表限定写错但列仍可唯一识别时，保留该列。
                    owners = [cols for cols in sources.values() if field in cols]
                _require(len(owners) <= 1)
                if owners:
                    ref = owners[0][field]
                else:
                    _require(not part.find_ancestor(exp.Where, exp.Having))
                    pos = list(sources).index(owner) if owner in sources else None
                    ref = _Unbound(field, pos)
            refs.append(ref)
            return exp.Placeholder()
        if isinstance(part, exp.Star) and isinstance(part.parent, exp.Count):
            refs.append("*")
            return exp.Placeholder()
        return part

    return tree.transform(bind, copy=False), refs


def _same_layer(old, new):
    _require(old[2] == new[2])
    left, known = _shape(*old)
    right, actual = _shape(*new)
    _require(left == right)
    bindings = {}
    for prior, fixed in zip(known, actual, strict=True):
        # 同一缺列的修复必须一致，已知的关系角色不能改变。
        _require(not isinstance(fixed, _Unbound))
        if isinstance(prior, _Unbound):
            if prior.owner is not None:
                _require(fixed[0] == prior.owner or (fixed == "*" and len(old[2]) == 1))
            _require(bindings.setdefault(prior, fixed) == fixed)
        else:
            _require(fixed == prior)


def valid_grain(sql, dialect, schema, *, original=None):
    """验证每一层粒度。仅修复绑定时，要求等价的计算结构和已绑定的列保持不变。"""
    try:
        proposed = parse_one(sql, read=dialect)
        _require(isinstance(proposed, exp.Select))
        catalog = Catalog(schema, dialect)
        layers = list(_layers(proposed, catalog))
        _require(layers)
        for node, sources, _ in layers:
            _validate_layer(node, sources)
        if original:
            prior = parse_one(original, read=dialect)
            _require(isinstance(prior, exp.Select))
            for old, new in zip(_layers(prior, catalog), layers, strict=True):
                _same_layer(old, new)
        return True
    except (
        SqlglotError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        RecursionError,
        OverflowError,
        IndexError,
    ):
        return False


def _relation(text):
    _require(isinstance(text, str))
    spec = re.fullmatch(rf"({_NAME})(?:\s+(?:as\s+)?({_NAME}))?", text.strip(), re.I | re.ASCII)
    _require(spec)
    key = _identifier(spec[1]).name.lower()
    return key, _identifier(spec[2]).name if spec[2] else None


def _sources(step, previous):
    joins = step.get("joins", [])
    if isinstance(joins, dict) or (isinstance(joins, list) and joins and isinstance(joins[0], str)):
        joins = [joins]
    _require(isinstance(joins, list) and len(joins) <= 5)
    parsed = [_join(j) for j in joins]
    refs = [_relation(step["source"]), *(_relation(t) for _, t, _ in parsed)]
    names = [name for name, _ in refs]
    aliases = [(alias or name).lower() for name, alias in refs]
    if len(set(aliases)) < len(aliases):
        # 仅在各步骤名本就能独立区分所有角色时，允许模型把另一步名重复写成别名。
        # 重新以步骤名绑定全部列，ON 也必须按原始名字关联。物理表、自关联一律拒绝。
        _require(len(set(names)) == len(names) and set(aliases) <= set(names) <= previous.keys())
        # 不能借重复别名纠正交换角色的别名链。
        _require(all(aliases[names.index(alias)] == alias for alias in aliases))
        refs = [(name, None) for name in names]
        aliases = names
    # 模型给某步加了别名却继续用步骤名限定字段。仅允许同一作用域内的唯一来源。
    remap = {
        name: alias
        for name, alias in refs
        if name in previous and names.count(name) == 1 and name not in aliases
    }
    return refs, parsed, remap


def _primary_key(fields, dialect):
    # Hive 的元数据约束未必实际强制。缺少完整的主键标记也不能证明每组仅一行。
    if dialect == "hive" or not all(type(c.get("is_primary_key")) is bool for c in fields.values()):
        return set()
    keys = {name for name, c in fields.items() if c["is_primary_key"]}
    return keys if all(fields[k].get("is_nullable") is False for k in keys) else set()


def _project_key(q, fields, unique):
    """单一来源时，沿直接投影传递键。只消除能证明每组至多一行的冗余分组。"""
    if q.args.get("joins"):
        return set()
    group = q.args.get("group")
    if group:
        if not all(isinstance(k, exp.Column) for k in group.expressions):
            return set()
        keys = {k.name.lower() for k in group.expressions}
        # 不能以同名输出别名代替输入的唯一性证明。
        if not keys <= set(fields) or any(
            term.alias.lower() in keys
            and not (
                isinstance(term.unalias(), exp.Column)
                and term.unalias().name.lower() == term.alias.lower()
            )
            for term in q.expressions
        ):
            return set()
        if unique and unique <= keys and not q.find(exp.Having, exp.Window, exp.AggFunc):
            # 已能按原样编译的分组不动，仅修复遗漏非键投影的明细层。
            if any(
                c.name.lower() not in keys
                for item in q.expressions
                for c in item.find_all(exp.Column)
            ):
                q.set("group", None)
        else:
            unique = keys
    elif q.find(exp.AggFunc):
        return set()
    projected = {
        item.unalias().name.lower(): item.output_name.lower()
        for item in q.expressions
        if isinstance(item.unalias(), exp.Column)
    }
    return {projected[k] for k in unique} if unique <= projected.keys() else set()


@dataclass
class Compilation:
    """只报告步骤、规则及已完成的修正，禁止回传原始片段或异常文本。"""

    step: int = 0
    phase: str = "format"
    repairs: list[tuple[int, str]] = data_field(default_factory=list)
    candidate: Candidate | None = None

    def record(self):
        return dict(step=self.step, phase=self.phase, repairs=[list(x) for x in self.repairs])

    def repaired(self, reason):
        if (self.step, reason) not in self.repairs:
            self.repairs.append((self.step, reason))


def _collapse_duplicates(query, diagnostic):
    # 中间关系的完全相同的同名表达式只暴露一次。最终列数和顺序不能擅改。
    seen = {}
    for item in query.expressions:
        key = item.output_name.lower()
        _require(key)
        if key in seen:
            _require(seen[key] == item)
            diagnostic.repaired("duplicate")
        seen[key] = item
    query.set("expressions", list(seen.values()))


def _complete_group(query, grain, diagnostic):
    # 只补完整缺失的分组，要求已声明的结果键与全部非聚合投影一一对应。
    if not grain or query.args.get("group") or query.find(exp.Window, exp.Join, exp.Distinct):
        return
    keys = [item.unalias() for item in query.expressions if not item.find(exp.AggFunc)]
    if (
        query.find(exp.AggFunc)
        and all(isinstance(k, exp.Column) for k in keys)
        and tuple(k.name.lower() for k in keys) == grain
    ):
        query.set("group", exp.Group(expressions=[k.copy() for k in keys]))
        diagnostic.repaired("group")


def _build(step, catalog, allowed, previous, used, diagnostic, grain):
    diagnostic.phase = "source"
    dialect = catalog.dialect
    sources = {}
    refs, joins, remap = _sources(step, previous)

    def relation(spec):
        key, raw_alias = spec
        if key in previous:
            used.add(key)
            name, fields, unique = previous[key]
        else:
            _require(key in allowed)
            base = catalog.table(source=key)
            name, fields = base.name, base.fields.keys()
            unique = _primary_key(base.fields, dialect)
        alias = (raw_alias or name).lower()
        _require(alias not in sources)
        sources[alias] = fields
        table = exp.Table(this=_identifier(name))
        if raw_alias:
            table.set("alias", exp.TableAlias(this=_identifier(raw_alias)))
        return table, unique

    # 模型把真实表名当作别名。只在本层的物理表唯一且已有别名时可重定向。
    aliases = {(alias or name).lower() for name, alias in refs}
    for name, alias in refs:
        if alias and name not in aliases and sum(k == name for k, _ in refs) == 1:
            remap[name] = alias

    def bind(terms, projection=()):
        # 每层仅暴露前层的投影。禁止未知伪列和提前使用后续连接中的字段。
        for item in terms:
            for col in item.find_all(exp.Column):
                owner = col.table.lower()
                field = col.name.lower()
                if owner:
                    if owner in remap:
                        diagnostic.repaired("qualifier")
                        col.set("table", _identifier(remap[owner]))
                        owner = col.table.lower()
                    _require(field in sources.get(owner, ()))
                elif field not in projection:
                    _require(sum(field in fields for fields in sources.values()) == 1)

    def terms(field):
        return _expressions(step[field], field, dialect)

    diagnostic.phase = "projection"
    q = exp.Select(expressions=terms("select"))
    diagnostic.phase = "source"
    first, unique = relation(refs[0])
    q.set("from_", exp.From(this=first))
    diagnostic.phase = "join"
    for spec, (side, _, conditions) in zip(refs[1:], joins, strict=True):
        right, _ = relation(spec)
        on = exp.and_(*_expressions(conditions, "on", dialect))
        bind([on])
        _require(_connected(on, right.alias_or_name.lower()))
        q.append("joins", exp.Join(this=right, side=side, on=on))
    diagnostic.phase = "binding"
    bind(q.expressions)
    projected = {term.alias.lower() for term in q.expressions if term.alias}
    for field, key, cls in (("filter", "where", exp.Where), ("having", "having", exp.Having)):
        if step.get(field) not in (None, [], ""):
            diagnostic.phase = field
            values = terms(field)
            bind(values, projected if field == "having" else ())
            q.set(key, cls(this=exp.and_(*values)))
    for field, cls in (("order", exp.Order), ("group", exp.Group)):
        if step.get(field) not in (None, [], ""):
            diagnostic.phase = field
            values = terms(field)
            bind(values, projected)
            q.set(field, cls(expressions=values))
    diagnostic.phase = "limit"
    _require(isinstance(step.get("distinct", False), bool))
    if step.get("distinct"):
        q.set("distinct", exp.Distinct())
    if step.get("limit") is not None:
        n = step["limit"]
        _require(type(n) is int and 1 <= n <= 10000)
        q.set("limit", exp.Limit(expression=exp.Literal.number(n)))
    diagnostic.phase = "grain"
    key = _project_key(q, sources[first.alias_or_name.lower()], unique)
    if step.get("grain") == "aggregate":
        _complete_group(q, grain, diagnostic)
    moved = q.args.get("having")
    _check_grain(q, sources)
    if moved and not q.args.get("having"):
        diagnostic.repaired("row_filter")
    # 兼容旧版自由文本描述。新协议要求声明的计算类型与实际表达式相符。
    if step.get("grain") in ("rows", "aggregate", "window"):
        window = bool(q.find(exp.Window))
        grouped = bool(
            q.args.get("group")
            or any(not f.find_ancestor(exp.Window) for f in q.find_all(exp.AggFunc))
        )
        _require(not (window and grouped))
        _require(step["grain"] == ("window" if window else "aggregate" if grouped else "rows"))
    return q, key


def compile_detailed(
    content: str, dialect: str, schema: dict, allowed_tables: list[str], *, grain=()
) -> Compilation:
    """按层停止于首个不可证明的约束。局部修复也必须通过后续的完整校验。"""
    diagnostic = Compilation()
    try:
        _require(
            dialect in ("mysql", "hive", "sqlite")
            and isinstance(allowed_tables, (list, tuple, set))
        )
        allowed = {t.lower() for t in allowed_tables} - internal_tables(dialect)
        catalog = Catalog(schema, dialect)
        stages = list(_steps(content))
        previous = {}
        used = set()
        ctes = []
        for i, (name, step) in enumerate(stages):
            diagnostic.step, diagnostic.phase = i + 1, "source"
            key = name.lower()
            _require(key not in previous)
            query, unique = _build(
                step,
                catalog,
                allowed,
                previous,
                used,
                diagnostic,
                grain if i + 1 == len(stages) else (),
            )
            if i + 1 < len(stages):
                diagnostic.phase = "outputs"
                _collapse_duplicates(query, diagnostic)
                _require(key not in catalog.tables and key not in internal_tables(dialect))
                names = [item.output_name.lower() for item in query.expressions]
                _require(len(set(names)) == len(names) and all(names))
                ctes.append(exp.CTE(this=query, alias=exp.TableAlias(this=_identifier(name))))
                previous[key] = name, set(names), unique
        diagnostic.phase = "dependency"
        _require(used == set(previous) and 1 <= len(catalog.bound) <= 8)
        if ctes:
            query.set("with_", exp.With(expressions=ctes))
        diagnostic.phase = "scope"
        sql = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        _require(len(sql) <= 4096 and is_safe_read_query(sql, dialect))
        scope = validate_query_scope(
            sql, allowed_tables=list(allowed), allowed_schemas=[], dialect=dialect
        )
        _require(scope["valid"] and set(scope["tables"]) == catalog.bound)
        _require(not validate_column_bindings(sql, schema, dialect))
        diagnostic.candidate = Candidate(
            sql,
            "依据模型分层计划绑定字段并组合只读查询。",
            len(query.expressions),
            tuple(f"关系层 {i + 1}" for i in range(len(stages))),
        )
    except (
        SqlglotError,
        ValueError,
        TypeError,
        IndexError,
        AttributeError,
        KeyError,
        RecursionError,
        OverflowError,
    ):
        return diagnostic
    diagnostic.phase = "ok"
    return diagnostic


def compile_plan(
    content: str, dialect: str, schema: dict, allowed_tables: list[str]
) -> Candidate | None:
    return compile_detailed(content, dialect, schema, allowed_tables).candidate
