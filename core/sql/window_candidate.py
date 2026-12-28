"""只把可独立拆出的窗口筛选移到外层，不推断分区、排序或排名口径。"""

from __future__ import annotations

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError
from sqlglot.helper import find_new_name

from .business_conditions import _conjuncts
from .candidate_plan import Candidate
from .validator import _parse_dialect, is_safe_read_query


_CLAUSES = {
    "with_",
    "expressions",
    "from_",
    "joins",
    "where",
    "group",
    "having",
    "qualify",
    "order",
    "limit",
    "offset",
}
_RANKS = (exp.RowNumber, exp.DenseRank, exp.Rank)


def _operand(term: exp.Expr) -> exp.Expr:
    """条件只允许一个待绑定表达式，避免把同一条件内的普通字段一起提前或延后。"""
    if isinstance(term, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
        if isinstance(term.expression, exp.Literal):
            return term.this
        if isinstance(term.this, exp.Literal):
            return term.expression
    if isinstance(term, exp.Between) and all(
        isinstance(term.args[k], exp.Literal) for k in ("low", "high")
    ):
        return term.this
    raise ValueError("筛选不能独立外提")


def _supported(inner: exp.Select, dialect: str) -> bool:
    if (
        not inner.selects
        or not inner.args.get("from_")
        or any(v for k, v in inner.args.items() if k not in _CLAUSES)
        or inner.find(exp.Subquery, exp.Hint, exp.Anonymous, exp.Placeholder, exp.Parameter)
        or any(node.comments for node in inner.walk())
        or any(
            q is not inner and not isinstance(q.parent, exp.CTE) for q in inner.find_all(exp.Select)
        )
        or any(q.parent is not inner for q in inner.find_all(exp.Qualify))
        or dialect == "postgres"
        and any(i.quoted for i in inner.find_all(exp.Identifier))
    ):
        return False
    for key in ("limit", "offset"):
        if clause := inner.args.get(key):
            if not isinstance(clause.expression, exp.Literal) or not clause.expression.is_int:
                return False
    # 窗口内引用同层计算列时，不能假定其与底表列同义，也不展开别名。
    aliases = {
        p.alias.lower()
        for p in inner.selects
        if p.alias
        and not (isinstance(p.this, exp.Column) and p.this.name.lower() == p.alias.lower())
    }
    for window in inner.find_all(exp.Window):
        if window.find_ancestor(exp.Select) is not inner:
            continue
        if (
            window.find_ancestor(exp.Window)
            or window.args.get("alias")
            or isinstance(window.this, _RANKS)
            and not window.args.get("order")
            or any(not c.table and c.name.lower() in aliases for c in window.find_all(exp.Column))
        ):
            return False
    return True


def _lift(inner: exp.Select) -> exp.Select | None:
    names = {}
    windows = set()
    for item in inner.selects:
        if item.is_star or not isinstance(item, (exp.Column, exp.Alias)):
            return None
        key = item.output_name.lower()
        if not key or key in names:
            return None
        names[key] = item.args.get("alias") or item.this
        if item.unalias().unnest().find(exp.Window):
            if not isinstance(item.unalias().unnest(), exp.Window):
                return None
            windows.add(key)

    if any(
        name.lower() in windows
        for cte in inner.ctes
        for name in (cte.alias_column_names or cte.this.named_selects)
    ):
        return None

    outer = exp.select(*(exp.column(name.copy()) for name in names.values()))
    taken = {i.name.lower() for i in inner.find_all(exp.Identifier)}
    for clause in ("with_", "order", "limit", "offset"):
        outer.set(clause, inner.args.get(clause))
        inner.set(clause, None)

    # 只在内层增加辅助列，避免暴露排名或排序键、覆盖原来的输出名。
    def reference(value: exp.Expr) -> exp.Column:
        if isinstance(value, exp.Column) and not value.table and value.name.lower() in names:
            return exp.column(names[value.name.lower()].copy())
        for item in inner.selects:
            if value == item.unalias().unnest():
                return exp.column((item.args.get("alias") or item.this).copy())
        if not isinstance(value, (exp.Window, exp.Column)) or value.is_star:
            raise ValueError("外层无法绑定表达式")
        key = find_new_name(taken, "_window_key")
        taken.add(key)
        inner.append("expressions", value.copy().as_(key))
        return exp.column(key)

    moved = []
    has_window_filter = False
    for key in ("where", "having", "qualify"):
        clause = inner.args.get(key)
        if not clause:
            continue
        kept = []
        for term in _conjuncts(clause.this):
            related = term.find(exp.Window) is not None or any(
                c.name.lower() in windows for c in term.find_all(exp.Column)
            )
            if not related and key != "qualify":
                kept.append(term)
                continue
            operand = _operand(term)
            value = operand.unnest()
            if isinstance(value, exp.Window):
                if not isinstance(value.this, _RANKS):
                    return None
            elif not isinstance(value, exp.Column) or (related and value.table):
                return None
            has_window_filter |= related
            operand.replace(reference(value))
            moved.append(term)
        inner.set(key, type(clause)(this=exp.and_(*kept)) if kept else None)

    if not has_window_filter:
        return None
    if order := outer.args.get("order"):
        for item in order.expressions:
            value = item.this.unnest()
            if (
                isinstance(value, exp.Literal)
                and value.is_int
                and 1 <= int(value.this) <= len(names)
            ):
                continue
            item.set("this", reference(value))

    # 限定列、分组键或窗口定义还在引用同名字段时，无法判断它是否指底表列。
    if any(c.name.lower() in windows for c in inner.find_all(exp.Column)):
        return None
    outer.set("where", exp.Where(this=exp.and_(*moved)))
    return outer.from_(inner.subquery("_ranked"))


def lift_window(sql: str, dialect: str) -> Candidate | None:
    """为单条只读查询生成分层候选，来源与实际列名仍由调用方校验。"""
    if not isinstance(sql, str) or "over" not in sql.lower() or not isinstance(dialect, str):
        return None
    dialect = _parse_dialect(dialect)
    if dialect not in {"sqlite", "mysql", "hive", "spark", "postgres"}:
        return None
    try:
        statements = parse(sql, read=dialect)
        if (
            len(statements) != 1
            or not isinstance(statements[0], exp.Select)
            or not is_safe_read_query(sql, dialect)
            or not _supported(statements[0], dialect)
        ):
            return None
        query = _lift(statements[0])
        if query is None:
            return None
        rendered = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse(rendered, read=dialect) != [query] or not is_safe_read_query(rendered, dialect):
            return None
        return Candidate(
            rendered,
            "先在内层计算窗口值，再在外层筛选，保留原输出列、排序和分页。",
            len(query.selects),
            stages=("计算窗口值", "按窗口值筛选"),
        )
    except (SqlglotError, ValueError, KeyError, TypeError, AttributeError):
        return None


def lift_derived_rank(sql, dialect):
    """若唯一输入是显式聚合的派生表，错误限定到该表的排名也能确定其作用域。"""
    try:
        if not is_safe_read_query(sql, dialect):
            return
        (tree,) = parse(sql, read=dialect)
        if (
            not isinstance(tree, exp.Select)
            or not tree.args.get("from_")
            or tree.args.get("joins")
            or tree.ctes
        ):
            return
        where = tree.args.get("where")
        source = tree.args["from_"].this
        if (
            not where
            or not isinstance(source, exp.Subquery)
            or not isinstance(source.this, exp.Select)
            or not source.alias
            or source.alias_column_names
            or not source.this.args.get("group")
            or len(list(tree.find_all(exp.Select))) != 2
            or any(x.is_star or not x.output_name for x in source.this.selects)
            or any(c.comments for c in tree.walk())
        ):
            return
        exposed = {x.output_name.lower() for x in source.this.selects}
        ranks = {
            x.alias.lower()
            for x in tree.selects
            if x.alias
            and isinstance(x.unalias(), exp.Window)
            and isinstance(x.unalias().this, _RANKS)
        }
        if not ranks or ranks & exposed or len(exposed) != len(source.this.selects):
            return
        changed = False
        for col in where.find_all(exp.Column):
            if col.name.lower() in ranks:
                if col.table.lower() != source.alias.lower() or col.db or col.catalog:
                    return
                col.set("table", None)
                changed = True
        if not changed:
            return
        # 与普通窗口候选共用筛选提取、排序和冲突校验，内部分组保持不动。
        key = find_new_name(
            {v.name.lower() for v in tree.find_all(exp.Identifier)}, "_window_input"
        )
        replacement = exp.Table(this=exp.to_identifier(key), alias=source.args["alias"].copy())
        source.replace(replacement)
        tree.set(
            "with_",
            exp.With(
                expressions=[
                    exp.CTE(this=source.this, alias=exp.TableAlias(this=exp.to_identifier(key)))
                ]
            ),
        )
        return lift_window(tree.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE), dialect)
    except (TypeError, ValueError, AttributeError, SqlglotError, KeyError, RecursionError):
        return
