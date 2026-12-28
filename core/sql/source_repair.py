"""问句明确指定档案与属性来源时，核对宽表是否仍可代替两张资料表。"""

from __future__ import annotations

import re
import unicodedata

from sqlglot import ErrorLevel, exp, parse, parse_one
from sqlglot.errors import SqlglotError

from ..chain.business_intent import BusinessIntent
from .column_binding import validate_column_bindings
from .join_repair import _NAME, _SIMPLE, _catalog, _same_namespace
from .metric_repair import _distinct_arg
from .path_repair import _KEY, _base, _label, _link, _owns, _table, _valid_path
from .rollup_repair import _NUMBER, _restricted
from .validator import internal_tables

_AMBIGUOUS = re.compile(
    r"已有sql|select|宽表|快照|拉链|历史|当时|当天|当日|下单时|截至|版本|分区|跨库|租户|优先|回退|备用|"
    r"收货|发货|配送|多角色|净额|净销售|扣除退款|减去退款|保留全部|无订单|没有订单|"
    r"不(?!同|重复|扣|减|抵)|无需|无须|而非|禁止|忽略|排除|改用|除外|别用|未采用|"
    r"平均|最大值|最小值|中位数"
)
_PROFILE = r"(?:资料|档案|信息|主数据)(?:表)?"


def _source_intent(text, region, buyer, entity, attribute, value):
    """同时确认注册归属、属性来源、筛选值。仅提及商品、城市等实体不足以换源。"""
    if (
        not all(len(x) >= 2 for x in (region, buyer, entity, attribute))
        or not value
        or value not in text
    ):
        return False
    quoted = re.findall(r"""[“‘"'「]([^”’"'」]+)[”’"'」]""", text)
    if quoted and set(quoted) != {value}:
        return False
    person = (
        r"(?:买家|用户|客户|购买者|下单人)"
        if buyer in {"用户", "客户", "买家", "购买者", "下单人"}
        else re.escape(buyer)
    )
    location = rf"{person}的?(?:注册|{_PROFILE}(?:里|中)?)(?:所在|的)?{re.escape(region)}"
    owner = rf"{re.escape(entity)}{_PROFILE}"
    attr = re.escape(attribute)
    basis = (
        rf"{attr}(?:的?来源)?(?:取自?|以|按|来自|用|采用|依据|根据|选择)(?:当前|最新)?{owner}"
        rf"|{owner}(?:里|中|上)?的?{attr}"
    )
    return (
        re.search(location, text)
        and re.search(basis, text)
        and re.search(rf"(?:不同|去重|不重复)(?:的)?{person}|{person}(?:去重|不重复)", text)
    )


def _shape(q):
    allowed = {"expressions", "from_", "joins", "where", "group", "having", "order"}
    if (
        not isinstance(q, exp.Select)
        or any(v and k not in allowed for k, v in q.args.items())
        or not q.args.get("from_")
        or len(q.args.get("joins") or ()) != 1
        or not q.args.get("where")
        or not q.args.get("group")
        or len(q.selects) != 4
    ):
        return None
    for n in q.walk():
        if (
            not isinstance(n, _SIMPLE + (exp.Having,))
            or n.comments
            or isinstance(n, exp.Identifier)
            and (n.quoted or not _NAME.fullmatch(n.name))
            or isinstance(n, exp.Column)
            and (not n.table or n.db or n.catalog)
            or isinstance(n, exp.Select)
            and n is not q
        ):
            return None
    join = q.args["joins"][0]
    sources = [q.args["from_"].this, join.this]
    if (
        join.side
        or join.method
        or join.kind not in ("", "INNER")
        or not all(_table(t) for t in sources)
        or not isinstance(join.args.get("on"), exp.EQ)
    ):
        return None
    group = q.args["group"]
    dims = [s.unalias() for s in q.selects[:2]]
    if (
        dims != group.expressions
        or any(v and k != "expressions" for k, v in group.args.items())
        or not all(isinstance(c, exp.Column) and c.table == dims[0].table for c in dims)
    ):
        return None
    count, total = (s.unalias() for s in q.selects[2:])
    buyer = _distinct_arg(count)
    test = q.args["where"].this
    if (
        not isinstance(buyer, exp.Column)
        or not isinstance(total, exp.Sum)
        or not isinstance(total.this, exp.Column)
        or not isinstance(test, exp.EQ)
        or not isinstance(test.this, exp.Column)
        or not isinstance(test.expression, exp.Literal)
        or not test.expression.is_string
        or test.this.table != buyer.table
        or total.this.table != buyer.table
    ):
        return None
    dim, wide = dims[0].table, buyer.table
    aliases = {t.alias_or_name: t for t in sources}
    if (
        set(aliases) != {dim, wide}
        or len({dim.lower(), wide.lower(), "profile_link", "attribute_link"}) != 4
    ):
        return None
    on = join.args["on"]
    if (
        not all(isinstance(c, exp.Column) for c in (on.this, on.expression))
        or {on.this.table, on.expression.table} != {dim, wide}
        or on.this.name.lower() != on.expression.name.lower()
        or on.this.name.lower() != dims[0].name.lower()
    ):
        return None
    # HAVING 与 ORDER BY 只能复用这些已证明等价的列或指标，保留全部原条件。
    for clause in (q.args.get("having"), q.args.get("order")):
        if clause and any(c not in [*dims, buyer, total.this] for c in clause.find_all(exp.Column)):
            return None
    return aliases[dim], aliases[wide], dims, buyer, total.this, test


def _same_field(a, b, key):
    if key not in a or key not in b:
        return False
    return all(
        (a[key].get(p) or "").strip()
        and a[key][p].strip().casefold() == (b[key].get(p) or "").strip().casefold()
        for p in ("column_type", "column_comment")
    )


def _namespace(schema, tables, fields, names):
    # 图谱 ID 的最后一层可为数仓分层名。只允许同一数据源下的明细层和原始层。
    rows = [schema]
    for name in names:
        for row in (tables[name], *fields[name].values()):
            tid = row.get("table_id")
            if isinstance(tid, str) and tid.startswith("table:"):
                row = dict(
                    row,
                    table_id=re.sub(r"^((?:table:)[^:]+:[^:]+):(?:ods|dwd)\.", r"\1:layer.", tid),
                )
            rows.append(row)
    return _same_namespace(rows)


def _resolve(shape, schema, tables, fields, text, dialect):
    dim, wide, dims, buyer, amount, test = shape
    d, w = dim.name.lower(), wide.name.lower()
    if (
        not fields.get(d)
        or not fields.get(w)
        or not _base(d, fields[d])
        or w in internal_tables(dialect)
        or w in text.casefold()
        or not (
            w.startswith("dwd_")
            or w.endswith("_wide")
            or "宽表" in (tables[w].get("table_comment") or "")
        )
        or re.search(r"snapshot|history|_zip|_agg", w)
        or {"start_date", "end_date"} <= fields[w].keys()
    ):
        return None
    city, who, pay, attr = (c.name.lower() for c in (dims[0], buyer, amount, test.this))
    wide_cols = fields[w]
    title = fields[d][dims[1].name.lower()].get("column_comment") or ""
    measure = re.sub(r"(?:金额|总额|数额)$", "", wide_cols[pay].get("column_comment") or "")
    if (
        not all(_KEY.fullmatch(k) for k in (city, who))
        or not _owns(d, fields[d], city)
        or not _same_field(fields[d], wide_cols, city)
        or title not in {_label(fields[d][city]) + suffix for suffix in ("名", "名称")}
        or len(measure) < 2
        or measure not in text
        or not _NUMBER.match(wide_cols[pay].get("column_type") or "")
    ):
        return None
    bases = [name for name, cols in fields.items() if name not in (d, w) and _base(name, cols)]
    profiles = [
        p
        for p in bases
        if _link(d, p, fields) == city
        and _same_field(fields[p], wide_cols, city)
        and who in fields[p]
        and _owns(p, fields[p], who)
        and _same_field(fields[p], wide_cols, who)
    ]
    if len(profiles) != 1:
        return None
    profile = profiles[0]
    paths = []
    for f in bases:
        fact = fields[f]
        if (
            f == profile
            or _link(profile, f, fields) != who
            or not _same_field(fact, wide_cols, pay)
            or not _same_field(fact, wide_cols, who)
            or city in fact
            or attr in fact
        ):
            continue
        # 明细自身的唯一业务键也必须在宽表中，避免把日汇总或单独的流水当成订单明细。
        own = [
            k
            for k in fact
            if _KEY.fullmatch(k) and _owns(f, fact, k) and _same_field(fact, wide_cols, k)
        ]
        if len(own) != 1 or len(_label(fact[own[0]])) < 2 or _label(fact[own[0]]) not in text:
            continue
        if re.search(re.escape(_label(fact[own[0]])) + r"(?:发生)?时", text):
            continue
        for i in bases:
            if i in {profile, f} or not _same_field(fields[i], wide_cols, attr):
                continue
            key = _link(f, i, fields)
            if (
                not key
                or key in {city, who, own[0]}
                or not _owns(i, fields[i], key)
                or not _same_field(fields[i], wide_cols, key)
                or not _same_field(fact, wide_cols, key)
            ):
                continue
            if _source_intent(
                text,
                _label(fields[d][city]),
                _label(fact[who]),
                _label(fields[i][key]),
                wide_cols[attr]["column_comment"],
                test.expression.this,
            ):
                paths.append((f, i, key))
    if len(paths) != 1:
        return None
    fact, item, key = paths[0]
    names = {d, profile, fact, item, w}
    if (
        len(names) != 5
        or not _valid_path(schema, tables, fields, names - {w}, dialect)
        or not _namespace(schema, tables, fields, names)
        or any(
            _restricted(fields[n])
            or re.search(r"快照|拉链|历史|汇总", tables[n].get("table_comment") or "")
            for n in names
        )
        or any(
            (rel.get(side) or "").lower() == w
            for rel in schema.get("relationships") or ()
            for side in ("from_table", "to_table")
        )
        or any(k.endswith("_" + target) for k in wide_cols for target in (city, who, key))
        or sum(bool(c.get("is_primary_key")) for c in wide_cols.values()) > 1
    ):
        return None
    for name in names:
        cols = fields[name]
        for k in (city, who, key):
            if (
                k in cols
                and sum(
                    c.get("column_comment") == cols[k].get("column_comment") for c in cols.values()
                )
                > 1
            ):
                return None
    return profile, fact, item, city, who, key


def repair_source(
    sql: str, dialect: str, schema: dict, question: str
) -> tuple[str, list[str]] | None:
    if not sql or not question or dialect not in {"sqlite", "hive", "mysql", "spark"}:
        return None
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", question))
    intent = BusinessIntent.from_question(question)
    if (
        _AMBIGUOUS.search(text.casefold())
        or intent.net_refunds
        or intent.keep_unmatched
        or any(x in text.casefold() for x in ("dwd_", "dws_", "dwm_", "ads_", "dim_"))
    ):
        return None
    try:
        statements = parse(sql, read=dialect)
        if len(statements) != 1 or not (shape := _shape(statements[0])):
            return None
        query = statements[0]
        tables, fields = _catalog(schema)
        path = _resolve(shape, schema, tables, fields, text, dialect)
        if not path:
            return None
        profile, fact, item, city, who, key = path
        dim, wide, _, _, _, test = shape
        joins = []
        previous = dim.alias_or_name
        for name, alias, field in (
            (profile, "profile_link", city),
            (fact, wide.alias_or_name, who),
            (item, "attribute_link", key),
        ):
            source = exp.Table(
                this=exp.to_identifier(tables[name]["table_name"]),
                alias=exp.TableAlias(this=exp.to_identifier(alias)),
            )
            joins.append(
                exp.Join(
                    this=source,
                    kind="INNER",
                    on=exp.column(field, table=previous).eq(exp.column(field, table=alias)),
                )
            )
            previous = alias
        query.set("from_", exp.From(this=dim.copy()))
        query.set("joins", joins)
        test.this.set("table", exp.to_identifier("attribute_link"))
        fixed = query.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(fixed, read=dialect) != query or validate_column_bindings(
            fixed, schema, dialect
        ):
            return None
        return fixed, [
            f"按指定资料来源，改用 {profile} 的 {city} 和 {item} 的 {test.this.name}，通过 {fact} 汇总，保留筛选值和分组。"
        ]
    except (SqlglotError, TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return None
