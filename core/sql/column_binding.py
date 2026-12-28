"""用本次请求的完整列元数据检查生成 SQL，库表权限仍由 validate_query_scope 处理。"""

from collections import defaultdict

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import Scope, traverse_scope

from .business_conditions import check_business_conditions
from .validator import _parse_dialect, _visible_cte_names

# 未反射的表、无法静态推断输出名的派生表都用 None 表示，不能据此判定缺列。
_Sources = dict[str, set[str] | None]
_PSEUDOCOLUMNS = {
    "sqlite": {"rowid", "_rowid_", "oid"},
    "oracle": {"rowid", "rownum", "level", "connect_by_isleaf", "connect_by_iscycle"},
    "postgres": {"ctid", "tableoid", "xmin", "xmax", "cmin", "cmax"},
    "hive": {"input__file__name", "block__offset__inside__file", "row__id"},
}


def _projection(scope: Scope, sources: _Sources) -> set[str] | None:
    """推断 CTE / 子查询实际投影，不能直接将底表字段暴露给外层。"""
    selections = scope.expression.selects
    if scope.outer_columns:
        # 部分重命名与 * 混用时无法从无序列集合恢复位置。
        if len(scope.outer_columns) < len(selections) or any(s.is_star for s in selections):
            return None
        return {name.lower() for name in scope.outer_columns}
    names = set()
    for item in selections:
        if item.is_star:
            if isinstance(item, exp.Column):
                columns = sources.get(item.table.lower())
                if columns is None:
                    return None
                names.update(columns)
            else:
                for columns in sources.values():
                    if columns is None:
                        return None
                    names.update(columns)
        elif item.output_name:
            names.add(item.output_name.lower())
        else:
            return None
    return names or None


def _is_projection_alias(column: exp.Column, scope: Scope, dialect: str) -> bool:
    if column.table:
        return False
    clause = column.find_ancestor(
        exp.Group, exp.Having, exp.Order, exp.Qualify, exp.Where, exp.Join, exp.Select
    )
    if isinstance(clause, exp.Order) and clause.parent is scope.expression:
        # SQLite 多表排序中的同名字段仍需限定，显式输出别名除外。
        return any(
            (item.alias if dialect == "sqlite" else item.output_name).lower() == column.name.lower()
            for item in scope.expression.selects
        )
    if not any(item.alias.lower() == column.name.lower() for item in scope.expression.selects):
        return False
    # 窗口函数中的 ORDER BY 不属于外层排序。
    if isinstance(clause, (exp.Group, exp.Having, exp.Qualify)):
        return clause.parent is scope.expression
    if dialect == "spark" and clause is scope.expression:
        return True  # Spark 允许 SELECT 列引用前面定义的别名。
    return dialect == "sqlite" and isinstance(clause, (exp.Where, exp.Join))


def _using_errors(scope: Scope, sources: _Sources) -> list[str]:
    """USING 的键是 Identifier，并不会出现在 Column 遍历结果中。"""
    errors = []
    left = scope.expression.args.get("from_")
    if not left:
        return errors
    seen = [sources.get(left.this.alias_or_name.lower())]
    for join in scope.expression.args.get("joins") or []:
        right = sources.get(join.this.alias_or_name.lower())
        for key in join.args.get("using") or []:
            name = key.name.lower()
            if right is not None and name not in right:
                errors.append(f"USING 字段不存在：{join.this.alias_or_name}.{key.name}")
            if all(fields is not None and name not in fields for fields in seen):
                errors.append(f"USING 左侧不存在字段：{key.name}")
        seen.append(right)
    return errors


def _binding_error(
    column: exp.Column, scope: Scope, levels: dict[Scope, _Sources], dialect: str
) -> str | None:
    name, owner = column.name.lower(), column.table.lower()
    if dialect == "oracle" and not owner and name == "user":
        return None
    if _is_projection_alias(column, scope, dialect):
        return None

    # 只向相关子查询开放外层来源。同名别名在内层遮蔽外层。
    pseudo = name in _PSEUDOCOLUMNS.get(dialect, ())
    has_sources = False
    while scope:
        sources = levels.get(scope, {})
        has_sources |= bool(sources)
        matches = [alias for alias, fields in sources.items() if fields and name in fields]
        if owner:
            if owner in sources:
                fields = sources[owner]
                if fields is None or column.is_star or name in fields or pseudo:
                    return None
                # ON 内替换限定符可能使关联条件变成同一列的自比较。
                hint = ""
                if len(matches) == 1 and matches[0] and not column.find_ancestor(exp.Join):
                    hint = f"，请核对 {matches[0]}.{column.name}"
                return f"字段不存在：{column.table}.{column.name}{hint}"
            # Hive / Spark 的结构体字段路径也可能被解析为限定列名。
            if dialect in {"hive", "spark"} and any(
                fields is None or owner in fields for fields in sources.values()
            ):
                return None
        elif len(matches) > 1:
            joins = scope.expression.args.get("joins") or []
            merged = sum(
                any(key.name.lower() == name for key in join.args.get("using") or [])
                for join in joins
            )
            if len(matches) - merged <= 1 or any(join.method == "NATURAL" for join in joins):
                return None
            return f"字段有歧义：{column.name}，请指定表别名（{'、'.join(matches)}）"
        elif matches or None in sources.values() or (dialect == "postgres" and name in sources):
            return None
        if not scope.can_be_correlated:
            break
        scope = scope.parent
        if dialect == "sqlite" and scope in levels and _is_projection_alias(column, scope, dialect):
            return None

    if owner:
        return f"未定义表或别名：{column.table}（引用 {column.table}.{column.name}）"
    if not has_sources and dialect in {"sqlite", "mysql"} and not column.this.quoted:
        return f"未找到字段来源：{column.name}，请检查 FROM 子句"
    if has_sources and not pseudo:
        return f"当前查询来源中不存在字段：{column.name}"
    return None


def validate_column_bindings(sql: str, schema_info: dict, dialect: str, *,
                             business_warnings: list[str] | None = None, user_query: str = "") -> list[str]:
    """仅报告能由该请求元数据证实的字段错误，不执行、改写 SQL 或查询其他库。"""
    catalog = defaultdict(set)
    for row in schema_info.get("columns") or []:
        table, name = row.get("table_name"), row.get("column_name")
        if table and name:
            catalog[table.lower()].add(name.lower())
    if not catalog:
        return []

    dialect = _parse_dialect(dialect)
    try:
        statement = parse_one(sql, read=dialect)
        if statement.find(exp.CTE):
            normalize_identifiers(statement, dialect=dialect)
        scopes = traverse_scope(statement)
    except (SqlglotError, ValueError):
        # 语法错误由上游的只读和表范围校验统一拒绝。
        return []

    # 后序先构造每层的可见列，再检查引用，相关子查询也能访问外层的完整定义。
    projections: dict[Scope, set[str] | None] = {}
    levels: dict[Scope, _Sources] = {}
    errors = []
    for scope in scopes:
        if isinstance(scope.expression, exp.SetOperation):
            projections[scope] = projections.get(scope.union_scopes[0])
            continue
        if not isinstance(scope.expression, exp.Select) or scope.pivots:
            continue
        sources: _Sources = {}
        aliases = set()
        cte_names = _visible_cte_names(scope, dialect, str.lower)
        for alias, node in scope.references:
            source = scope.sources.get(alias)
            if alias.lower() in sources:
                # 引号标识符可能仅大小写不同，不能把两个来源折叠成一张表。
                if alias and alias in aliases and node.alias:
                    errors.append(f"同层表别名重复：{alias}")
                sources[alias.lower()] = None
                continue
            aliases.add(alias)
            if node.alias_column_names:
                fields = None
            elif isinstance(source, Scope):
                fields = projections.get(source)
            elif isinstance(source, exp.Table):
                fields = catalog.get(source.name.lower())
                if not source.db and not source.catalog and source.name.lower() in cte_names:
                    fields = None
            else:
                fields = None
            sources[alias.lower()] = fields
        levels[scope] = sources
        projections[scope] = _projection(scope, sources)

    for scope, sources in levels.items():
        if scope.semi_or_anti_join_tables:
            continue
        errors.extend(_using_errors(scope, sources))
        for column in scope.find_all(exp.Column):
            if column.find_ancestor(exp.Hint, exp.Star, exp.Lambda):
                continue
            error = _binding_error(column, scope, levels, dialect)
            if error and error not in errors:
                errors.append(error)
    if not errors and business_warnings is not None:
        errors.extend(check_business_conditions(levels, schema_info, user_query, business_warnings))
    return errors
