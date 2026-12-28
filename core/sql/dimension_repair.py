"""按问句明确指定的地域编码修正名称分组。只替换同一表上的投影与分组字段。"""

from __future__ import annotations

import re
import unicodedata

from sqlglot import ErrorLevel, exp, parse, parse_one
from sqlglot.errors import SqlglotError

from ..chain.business_intent import BusinessIntent
from .column_binding import validate_column_bindings
from .join_repair import _NAME, _catalog, _same_namespace

_CODE = r"(?:编码|代码|代号)"
_TITLE = r"(?:名称|名字|名|简称)"


def _requested(question):
    region = BusinessIntent.from_question(question).region_code
    if not region:
        return None
    label = r"省份?" if region == "省份" else re.escape(region)
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", question))
    code = rf"{label}的?{_CODE}"
    # 同时要名称，或只在谓词、排序、否定语境提及编码时不替换输出。
    if re.search(
        rf"{label}的?{_TITLE}|{code}(?:和|与|及|、|,|以及)的?{_TITLE}"
        rf"|(?:不(?!同|重复)|无需|无须|禁止|除去|排除|而非|省略|去掉|别(?:列|显示|输出|返回|用|按)|忽略)[^,。;]{{0,12}}{_CODE}"
        rf"|{code}(?:不|无需|无须|除外|为|等于|是|以|非空|大于|小于|在|[=<>])"
        rf"|(?:按|依据|根据|使用|用){_TITLE}|{_TITLE}(?:排序|升序|降序|分组)",
        text,
    ):
        return None
    if not re.search(
        rf"(?:给出|返回|提供|列出|列明|列示|展示|显示|呈现|带上|输出|仅列|只列|包括|包含|只要|给我|需要)[^,。;]{{0,36}}?{code}"
        rf"|(?:按|根据|以){code}(?:分组|汇总|统计|聚合)",
        text,
    ):
        return None
    return label


def _sources(query, schema):
    source = query.args.get("from_")
    joins = query.args.get("joins") or ()
    if not source or any(
        j.side or j.method or j.kind not in ("", "INNER") or not j.args.get("on") for j in joins
    ):
        return None
    tables, columns = _catalog(schema)
    aliases = {}
    rows = [schema]
    for table in [source.this, *(j.this for j in joins)]:
        if (
            not isinstance(table, exp.Table)
            or not isinstance(table.this, exp.Identifier)
            or table.db
            or table.catalog
            or table.alias_column_names
        ):
            return None
        name, alias = table.name.lower(), table.alias_or_name.lower()
        if not columns.get(name) or alias in aliases or name in aliases.values():
            return None
        aliases[alias] = name
        rows.extend([tables[name], *columns[name].values()])
    if not _same_namespace(rows):
        return None
    return {alias: columns[name] for alias, name in aliases.items()}


def _matches(meta, label, suffix):
    return re.fullmatch(
        rf"{label}的?{suffix}", re.sub(r"\s+", "", meta.get("column_comment") or "")
    )


def _pair(cols, label):
    def matches(suffix):
        return [key for key, meta in cols.items() if _matches(meta, label, suffix)]

    names, codes = matches(_TITLE), matches(_CODE)
    if len(names) != 1 or len(codes) != 1:
        return None
    name, code = names[0], codes[0]
    if (
        not _NAME.fullmatch(code)
        or name.endswith("_code")
        or code.endswith("_name")
        or (name.endswith("_name") and code.endswith("_code") and name[:-5] != code[:-5])
        or any(cols[key].get("type_discriminator") for key in (name, code))
    ):
        return None
    return name, code


def _replace(query, fields, label):
    group = query.args.get("group")
    if (
        not group
        or any(v and k != "expressions" for k, v in group.args.items())
        or not all(isinstance(g, exp.Column) for g in group.expressions)
        or not any(isinstance(s.unalias(), exp.AggFunc) for s in query.selects)
        or any(
            s.is_star or not isinstance(s.unalias(), (exp.Column, exp.AggFunc))
            for s in query.selects
        )
    ):
        return None
    pairs = [(alias, pair) for alias, cols in fields.items() if (pair := _pair(cols, label))]
    if len(pairs) != 1:
        return None
    alias, (name, code) = pairs[0]
    outputs = [
        s
        for s in query.selects
        if isinstance(s.unalias(), exp.Column) and s.unalias().name.lower() == name
    ]
    if len(outputs) != 1:
        return None
    output = outputs[0]
    col = output.unalias()
    if (
        output.alias
        or group.expressions.count(col) != 1
        or col.table
        and col.table.lower() != alias
        or not col.table
        and any(name in cols or code in cols for a, cols in fields.items() if a != alias)
    ):
        return None
    # 不改 ON 或 WHERE，包括原本按名称过滤的条件。其他投影、HAVING、ORDER BY
    # 如仍依赖名称或已有编码，则粒度或排序不明确，整条放弃。
    for node in [
        *query.selects,
        *group.expressions,
        query.args.get("having"),
        query.args.get("order"),
    ]:
        if node is None or node is output or node is col or node == col:
            continue
        if node.alias.lower() in {name, code}:
            return None
        for c in node.find_all(exp.Column):
            sources = [fields.get(c.table.lower(), {})] if c.table else fields.values()
            if c.name.lower() in {name, code} or any(
                _matches(cols.get(c.name.lower(), {}), label, rf"(?:{_TITLE}|{_CODE})")
                for cols in sources
            ):
                return None
    order = query.args.get("order")
    if order and any(not isinstance(item.this, exp.Column) for item in order.expressions):
        return None
    replacement = fields[alias][code]["column_name"]
    group_col = next(g for g in group.expressions if g == col)
    previous = col.sql()
    for node in (col, group_col):
        node.set("this", exp.to_identifier(replacement))
    return f"问句要求返回地域编码，已将投影和分组的 {previous} 改为同表的 {col.sql()}，避免同名地域被合并。"


def repair_dimension(
    sql: str, dialect: str, schema: dict, question: str
) -> tuple[str, list[str]] | None:
    if not sql or not question or dialect not in {"mysql", "sqlite", "hive", "spark"}:
        return None
    try:
        if not (label := _requested(question)):
            return None
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            return None
        query = statements[0]
        allowed = {"expressions", "from_", "joins", "where", "group", "having", "order"}
        if (
            any(v and k not in allowed for k, v in query.args.items())
            or query.find(exp.Subquery, exp.CTE, exp.Window, exp.Hint, exp.SetOperation)
            or any(
                n.comments
                or isinstance(n, exp.Identifier)
                and n.quoted
                or isinstance(n, exp.Column)
                and (n.db or n.catalog)
                or isinstance(n, exp.Select)
                and n is not query
                for n in query.walk()
            )
        ):
            return None
        fields = _sources(query, schema)
        if not fields or not (note := _replace(query, fields, label)):
            return None
        fixed = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(fixed, read=dialect) != query or validate_column_bindings(
            fixed, schema, dialect
        ):
            return None
        return fixed, [note]
    except (SqlglotError, TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return None
