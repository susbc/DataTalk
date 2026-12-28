"""普通生成中的双表错列修复。只提交候选，授权、字段和业务校验必须重新执行。"""
from __future__ import annotations

import re
from collections import defaultdict

from sqlglot import ErrorLevel, exp, parse, parse_one
from sqlglot.errors import SqlglotError

from .validator import _parse_dialect, internal_tables


_KEY = re.compile(r"([a-z][a-z0-9_]*)_(?:id|no|key)$")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")
_SCOPE = re.compile(r"(?:^|_)(?:tenant|workspace|organization|org|company)(?:_|$)")
_SIMPLE = (
    exp.Select, exp.From, exp.Table, exp.TableAlias, exp.Join, exp.Column, exp.Identifier,
    exp.Alias, exp.Count, exp.Sum, exp.Avg, exp.Max, exp.Min, exp.Distinct, exp.Group,
    exp.Where, exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Literal, exp.Boolean,
    exp.And, exp.Paren, exp.Order, exp.Ordered, exp.Limit,
)


def _owner(name, primary, key):
    """单列主键优先。无主键标记时要求实体名与业务键词干严格对应。"""
    if primary:
        return primary == {key}
    if not (match := _KEY.fullmatch(key)):
        return False
    stem = match[1]
    return name in {stem, stem + "s", stem + "_info"} or name.endswith("_" + stem)


def _catalog(schema):
    tables = {}
    fields = defaultdict(dict)
    for table in schema.get("tables") or ():
        name = (table.get("table_name") or "").lower()
        if not name or name in tables:
            return {}, {}
        tables[name] = table
    for column in schema.get("columns") or ():
        name = (column.get("table_name") or "").lower()
        field = (column.get("column_name") or "").lower()
        if name in tables and field:
            if field in fields[name] or column["table_name"] != tables[name]["table_name"]:
                return {}, {}
            fields[name][field] = column
    return tables, fields


def _same_namespace(rows):
    for key in ("database_id", "database_name", "schema", "table_schema", "schema_name", "catalog"):
        if len({r[key] for r in rows if r.get(key) not in (None, "")}) > 1:
            return False
    # 图谱表 ID 有时是唯一带库名的元数据，普通自增 ID 不携带命名空间。
    prefixes = {
        tid.rsplit(".", 1)[0] for row in rows
        if isinstance(tid := row.get("table_id"), str) and tid.startswith("table:") and "." in tid
    }
    return len(prefixes) <= 1


def _bridge(schema, tables, fields, source, target, key, entity, dialect):
    # 不把快照、聚合表或拼接后的宽表当作业务键的唯一持有者。
    choices = [
        name for name, cols in fields.items()
        if key in cols and entity in cols
        and not name.startswith(("dwd_", "dwm_", "dws_", "ads_", "dim_"))
        and not {"start_date", "end_date"} <= cols.keys()
    ]
    if len(choices) != 1:
        return None
    middle = choices[0]
    path = {source, middle, target}
    primary = {
        name: {f for f, col in fields[name].items() if col.get("is_primary_key")}
        for name in path
    }
    if (len(path) != 3 or path & internal_tables(dialect)
            or not _NAME.fullmatch(tables[middle]["table_name"])
            or not _owner(middle, primary[middle], key)
            or not _owner(target, primary[target], entity)
            or not any(k != key and _owner(source, primary[source], k) for k in fields[source])):
        return None
    rows = [row for name in path for row in (tables[name], *fields[name].values())]
    if not _same_namespace([schema, *rows]):
        return None
    # 有已知关系时不另造路径或丢弃附加条件。范围键、复合键、角色列需人工判断。
    for edge in schema.get("relationships") or ():
        if any((edge.get(side) or "").lower() in path for side in ("from_table", "to_table")):
            return None
    for name in path:
        cols = fields[name]
        if any(_SCOPE.search(f) or f.endswith(("_" + key, "_" + entity)) for f in cols):
            return None
        for field in (key, entity):
            if field in cols and (cols[field].get("type_discriminator")
                                  or field.rsplit("_", 1)[0] + "_type" in cols):
                return None
    for a, b, expected in ((source, middle, {key}), (middle, target, {entity}), (source, target, set())):
        common = fields[a].keys() & fields[b].keys()
        if {f for f in common if _KEY.fullmatch(f) or f.endswith("_code")} != expected:
            return None
        for field in expected:
            left, right = fields[a][field], fields[b][field]
            kind = (left.get("column_type") or "").strip().upper()
            if not kind or kind != (right.get("column_type") or "").strip().upper():
                return None
            comments = {(col.get("column_comment") or "").strip().casefold() for col in (left, right)}
            if len(comments - {""}) > 1:
                return None
    return tables[middle]["table_name"]


def _count_events(query, alias, fields, question):
    """统计某事件的记录数及累计金额，内连接已保证有记录，不能额外要求金额为正。"""
    where = query.args.get("where")
    if not where or not isinstance(where.this, exp.GT) or where.this.expression != exp.Literal.number(0):
        return None
    amount = where.this.this
    if (not isinstance(amount, exp.Column) or amount.table != alias
            or re.search(r"正|负|零|[0-9><≥≤]|非空|超过|高于|低于|大于|小于|不含|不计|排除|有效|实付|成功|筛选", question)):
        return None
    title = fields.get(amount.name.lower(), {}).get("column_comment") or ""
    label = re.fullmatch(r"([一-鿿]{2,10})金额", title)
    if (not label or "有" + label[1] not in question or label[1] + "记录数" not in question
            or not re.search(r"(?:累计|合计)" + label[1] + r"(?:金)?额", question)):
        return None
    totals = [s.this for s in query.find_all(exp.Sum)]
    if totals != [amount]:
        return None
    for count in query.find_all(exp.Count):
        record = count.this
        if not isinstance(record, exp.Column) or record.table != alias:
            continue
        meta = fields.get(record.name.lower(), {})
        if re.fullmatch(label[1] + r"(?:单|记录)?(?:ID|编号|单号)", meta.get("column_comment") or "", re.I):
            query.set("where", None)
            return f"已按{label[1]}记录是否存在计数，去掉额外的金额大于零限制，零金额记录也参与统计。"
    return None


def repair_join(sql: str, dialect: str, schema: dict, question: str) -> tuple[str, list[str]] | None:
    """仅修复 A.x=B.x 中 B 缺 x，且 SELECT A.y 的 y 只属于 B 的交叉错列。"""
    dialect = _parse_dialect(dialect or "")
    if dialect not in {"hive", "spark", "mysql", "sqlite"} or not (question or "").strip():
        return None
    if re.search(r"已有 SQL|\bselect\b|跨库|跨数据库|租户|对手方|双方|多角色", question, re.I):
        return None
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            return None
        query = statements[0]
        joins = query.args.get("joins") or []
        if len(joins) != 1 or not query.args.get("from_"):
            return None
        for node in query.walk():
            if not isinstance(node, _SIMPLE) or node.comments:
                return None
            if isinstance(node, exp.Identifier) and (node.quoted or not _NAME.fullmatch(node.name)):
                return None
        join = joins[0]
        on = join.args.get("on")
        if (join.side or join.method or join.kind not in ("", "INNER")
                or not isinstance(on, exp.EQ)
                or not all(isinstance(c, exp.Column) for c in (on.this, on.expression))
                or on.this.name.lower() != on.expression.name.lower()):
            return None
        pair = (query.args["from_"].this, join.this)
        if not all(isinstance(t, exp.Table) and not t.db and not t.catalog
                   and not t.alias_column_names for t in pair):
            return None
        aliases = {t.alias_or_name: t.name.lower() for t in pair}
        if (len({a.lower() for a in aliases}) != 2 or len(set(aliases.values())) != 2
                or {on.this.table, on.expression.table} != aliases.keys()):
            return None
        tables, fields = _catalog(schema)
        key = on.this.name.lower()
        if not _KEY.fullmatch(key) or not all(fields.get(n) for n in aliases.values()):
            return None
        owners = [a for a, t in aliases.items() if key in fields[t]]
        if len(owners) != 1:
            return None
        source = owners[0]
        target = next(a for a in aliases if a != source)
        misplaced = []
        projected = set()
        for col in query.find_all(exp.Column):
            if col.db or col.catalog or col.table not in aliases:
                return None
            if col.parent is on:
                continue
            if col.name.lower() in fields[aliases[col.table]]:
                if not col.find_ancestor(exp.Where, exp.Group, exp.Order):
                    projected.add(col.table)
                continue
            if (col.table != source or col.name.lower() not in fields[aliases[target]]
                    or not isinstance(col.parent, (exp.Select, exp.Group, exp.Alias))):
                return None
            misplaced.append(col)
        if (len({c.name.lower() for c in misplaced}) != 1 or projected != aliases.keys()
                or not any(c.parent is query or isinstance(c.parent, exp.Alias) for c in misplaced)):
            return None
        entity = misplaced[0].name.lower()
        if not _KEY.fullmatch(entity):
            return None
        middle = _bridge(schema, tables, fields, aliases[source], aliases[target], key, entity, dialect)
        if not middle:
            return None
        link = "join_link"
        if link in {a.lower() for a in aliases}:
            return None
        for col in misplaced:
            col.set("table", exp.to_identifier(target))
        repaired = []
        bridge = exp.Table(this=exp.to_identifier(middle), alias=exp.TableAlias(this=exp.to_identifier(link)))
        for table, alias in ((bridge, pair[0].alias_or_name), (pair[1], pair[1].alias_or_name)):
            field = key if alias == source else entity
            test = exp.column(field, table=alias).eq(exp.column(field, table=link))
            repaired.append(exp.Join(this=table, kind="INNER", on=test))
        query.set("joins", repaired)
        event_note = _count_events(query, source, fields[aliases[source]], question)
        candidate = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(candidate, read=dialect) != query:
            return None
        notes = [
            f"按字段归属将 {source}.{entity} 改为 {target}.{entity}，推断通过 {middle} 关联。"
            f"请核对 {middle}.{key} 与 {aliases[target]}.{entity} 是否唯一，避免重复计数。"
        ]
        if event_note:
            notes.append(event_note)
        elif where := query.args.get("where"):
            positive = [
                pred.this.sql(dialect=dialect) for pred in where.find_all(exp.GT)
                if isinstance(pred.this, exp.Column) and pred.expression == exp.Literal.number(0)
            ]
            if positive and not re.search(r"大于\s*[零0]|正数|正值|>\s*0", question):
                notes.append(f"保留了原 SQL 中 {'、'.join(positive)} 大于零的条件。"
                             "这会排除零值和负值，请确认是否符合统计口径。")
            else:
                notes.append("保留了原 SQL 的 WHERE 条件，请确认筛选范围与提问一致。")
        return candidate, notes
    except (SqlglotError, ValueError, TypeError, AttributeError):
        return None


def repair_counterparty(sql, dialect, schema, question):
    """对方编号被重复输出为持有人 ID。仅在反查自身角色的键和主表均唯一时补查。"""
    if (dialect not in ("mysql", "sqlite") or not re.search(r"对方|对端|收款方", question)
            or not re.search(r"自己没|自身未|自身没有", question) or "未删除" not in question
            or re.search(r"含已删|保留已删|只排除|不关联|不用|不需要|只使用流水", question)):
        return None
    from .aggregate_repair import _unique_key
    from .business_conditions import _conjuncts

    query = parse_one(sql, read=dialect)
    if (not isinstance(query, exp.Select) or not query.args.get("from_") or not query.args.get("where")
            or not query.args.get("distinct") or len(query.selects) != 2 or len(list(query.find_all(exp.Table))) != 2
            or any(v for k, v in query.args.items() if k not in {"distinct", "from_", "expressions", "where", "group"})
            or query.find(exp.Subquery, exp.Join, exp.CTE, exp.Window, exp.SetOperation, exp.Or, exp.Hint)
            or any(n.comments or isinstance(n, exp.Identifier) and (n.quoted or not _NAME.fullmatch(n.name))
                   for n in query.walk())):
        return None
    source = query.args["from_"].this
    role, projected = query.selects
    key = role.unalias()
    group = query.args.get("group")
    if (not isinstance(source, exp.Table) or source.db or source.catalog or source.alias_column_names
            or not isinstance(key, exp.Column) or key.table != source.alias_or_name or key.db or key.catalog
            or projected.unalias() != key or not projected.alias.lower().endswith("_id")
            or group and group.expressions != [key]):
        return None
    field = projected.alias.lower()
    where = list(_conjuncts(query.args["where"].this))
    exclusions = [n.this for n in where if isinstance(n, exp.Not) and isinstance(n.this, exp.Exists)]
    if len(exclusions) != 1 or len(list(query.find_all(exp.Exists))) != 1:
        return None
    inner = exclusions[0].this
    if not isinstance(inner, exp.Select) or not inner.args.get("from_") or not inner.args.get("where"):
        return None
    peer = inner.args["from_"].this
    if (not isinstance(peer, exp.Table) or peer.name != source.name or peer.alias_or_name == source.alias_or_name
            or peer.db or peer.catalog or peer.alias_column_names):
        return None
    pairs = [test.this for test in _conjuncts(inner.args["where"].this)
             if isinstance(test, exp.EQ) and test.expression == key and isinstance(test.this, exp.Column)
             and test.this.table == peer.alias_or_name]
    if len(pairs) != 1 or not key.name.endswith("_" + pairs[0].name):
        return None
    entity = pairs[0].name
    tables, fields = _catalog(schema)
    fact = source.name.lower()
    cols = fields.get(fact, {})
    if (field in cols or not _KEY.fullmatch(entity) or not re.search(
            r"对方|对端|收款方", cols.get(key.name, {}).get("column_comment") or "")
            or exp.column("is_deleted", table=source.alias_or_name).eq(0) not in where):
        return None
    owners = [name for name, attrs in fields.items() if entity in attrs and field in attrs
              and _unique_key(attrs, entity)]
    if len(owners) != 1:
        return None
    target = owners[0]
    attrs = fields[target]
    name = tables[target]["table_name"]
    flag = attrs.get("is_deleted") or {}
    types = {c.get("column_type") for c in (attrs[entity], cols.get(entity, {}), cols.get(key.name, {}))}
    words = re.sub(r"\s", "", question).casefold()
    label = re.sub(r"平台|唯一", "", attrs[field].get("column_comment") or "").casefold()
    if (not label or label not in words or entity not in cols or not _NAME.fullmatch(name)
            or not re.match(r"^(?:tiny|small|big)?int", flag.get("column_type") or "", re.I)
            or not re.search(r"(?<![\d-])0\s*[-=：:]\s*未删", flag.get("column_comment") or "")
            or len(types) != 1 or not all(types) or {fact, target} & internal_tables(dialect)
            or any(_SCOPE.search(k) for k in cols.keys() | attrs.keys())
            or not _same_namespace([schema, tables[fact], tables[target], *cols.values(), *attrs.values()])
            or any((row.get(side) or "").lower() in (fact, target)
                   for row in schema.get("relationships") or [] for side in ("from_table", "to_table"))):
        return None
    alias = "role_owner"
    if any(t.alias_or_name.lower() == alias for t in (source, peer)):
        return None
    owner = exp.Table(this=exp.to_identifier(name), alias=exp.TableAlias(this=exp.to_identifier(alias)))
    on = exp.and_(key.eq(exp.column(entity, table=alias)), exp.column("is_deleted", table=alias).eq(0))
    query.set("joins", [exp.Join(this=owner, kind="INNER", on=on)])
    value = exp.column(field, table=alias)
    projected.set("this", value)
    if group:
        group.append("expressions", value.copy())
    candidate = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
    if parse_one(candidate, read=dialect) == query:
        return candidate, [f"按对方角色关联 {name}.{entity}，从该表取得 {field}，排除已删除主体。"]
    return None
