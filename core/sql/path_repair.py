"""只修复有完整字段、实体和问句证据的短内连接链。候选仍须走生成链的全部校验。"""
from __future__ import annotations

import re
import unicodedata

from sqlglot import ErrorLevel, exp, parse, parse_one
from sqlglot.errors import SqlglotError

from ..chain.business_intent import BusinessIntent
from .business_conditions import _conjuncts
from .column_binding import validate_column_bindings
from .join_repair import _catalog, _NAME, _same_namespace, _SCOPE, _SIMPLE
from .validator import internal_tables


_KEY = re.compile(r"([a-z][a-z0-9_]*)_(?:id|no|key|code)$")
_ALLOWED = (*_SIMPLE, exp.Not, exp.Is, exp.Null, exp.Having, exp.With, exp.CTE,
            exp.Subquery, exp.Window, exp.RowNumber)


def _base(table, cols):
    return (cols and not table.startswith(("dwd_", "dws_", "dwm_", "dim_", "ads_"))
            and not re.search(r"(?:^|_)(?:snapshot|history|zip)(?:_|$)", table)
            and not {"start_date", "end_date"} <= cols.keys())


def _valid_path(schema, tables, fields, names, dialect):
    if names & internal_tables(dialect) or any(
        (edge.get(side) or "").lower() in names
        for edge in schema.get("relationships") or () for side in ("from_table", "to_table")
    ):
        return False
    rows = [schema]
    for name in names:
        if not _NAME.fullmatch(name) or not _base(name, fields.get(name)):
            return False
        cols = fields[name]
        if (any(_SCOPE.search(f) or col.get("type_discriminator") for f, col in cols.items())
                or sum(bool(c.get("is_primary_key")) for c in cols.values()) > 1):
            return False
        rows.extend([tables[name], *cols.values()])
    return _same_namespace(rows)


def _owns(name, cols, key):
    primary = {k for k, c in cols.items() if c.get("is_primary_key")}
    if primary:
        return primary == {key}
    stem = _KEY.fullmatch(key)[1]
    return name in {stem, stem + "s", stem + "_info"} or name.endswith("_" + stem)


def _shared(a, b):
    return {k for k in a.keys() & b.keys() if _KEY.fullmatch(k)}


def _link(a, b, fields):
    """两个端点只能有一个同类型的公共业务键，不以普通属性、角色或范围推断关联。"""
    common = _shared(fields[a], fields[b])
    if len(common) != 1:
        return None
    key = next(iter(common))
    descriptions, kinds = set(), set()
    for table in (a, b):
        cols = fields[table]
        if any(f.endswith("_" + key) for f in cols) or key.rsplit("_", 1)[0] + "_type" in cols:
            return None
        kinds.add((cols[key].get("column_type") or "").strip().upper())
        if label := (cols[key].get("column_comment") or "").strip().casefold():
            descriptions.add(label)
    if len(kinds) != 1 or "" in kinds or len(descriptions) > 1:
        return None
    return key


def _label(col):
    title = (col.get("column_comment") or "").strip()
    return re.sub(r"\s*(?:ID|编号|编码|单号|名称|标识)$", "", title, flags=re.I)


def _mentions(field, meta, text):
    label = _label(meta)
    return (len(label) >= 2 and label in text) or _KEY.fullmatch(field)[1] in re.findall(
        r"[a-z][a-z0-9]*", text
    )


def _table(node):
    return (isinstance(node, exp.Table) and isinstance(node.this, exp.Identifier)
            and not node.db and not node.catalog and not node.alias_column_names)


def _lookup(sub):
    """只识别从另一实体按单键取单个属性的相关子查询，附带其他条件时拒绝展开。"""
    q = sub.this
    if (not isinstance(q, exp.Select) or len(q.selects) != 1
            or any(v and k not in {"from_", "expressions", "where", "limit"} for k, v in q.args.items())
            or not q.args.get("limit") or q.args["limit"].expression != exp.Literal.number(1)
            or not q.args.get("where") or not q.args.get("from_")):
        return None
    table, col, test = q.args["from_"].this, q.selects[0], q.args["where"].this
    if (not _table(table) or not isinstance(col, exp.Column) or col.table not in ("", table.alias_or_name)
            or not isinstance(test, exp.EQ)
            or not all(isinstance(x, exp.Column) for x in (test.this, test.expression))):
        return None
    local, foreign = test.this, test.expression
    if local.table not in ("", table.alias_or_name):
        local, foreign = foreign, local
    if (local.table not in ("", table.alias_or_name) or foreign.table in ("", table.alias_or_name)
            or local.name != foreign.name):
        return None
    return table.name.lower(), col.name.lower(), foreign


def _unrequested_null_filter(where, partition, meta, question):
    """只识别可空分组列自身的独立非空过滤。条件或业务口径不明确时保留原筛选。"""
    if not where or meta.get("is_nullable") is not True or meta.get("is_primary_key"):
        return False
    test = where.this.unnest()
    if not isinstance(test, exp.Not) or test.this.unnest() != exp.Is(
        this=partition.copy(), expression=exp.Null()
    ):
        return False
    label = r"省份?" if _label(meta) in {"省", "省份"} else re.escape(_label(meta))
    return not re.search(
        r"""空|null|''|""|“”|‘’|「」|『』|[<>=≠]|缺|不详|未知|已知|明确|有效|完整|齐全|齐备"""
        r"|有值|有内容|有记录|填|存在|必须提供|录入|查到|查得|查出"
        r"|剔除|排除|去掉|忽略|过滤|不含|不计|不要|不包括|无法|未匹配|未分配"
        r"|(?:能|可|已)(?:够|以)?(?:定位|确定|识别|归属|匹配|关联|映射)"
        rf"|(?:(?<!所)有|带|确定的){label}|{label}(?:编码|编号)?(?:已|确定|可用)|有(?:编码|编号)",
        question,
    )


def _first_by_count(question, partition, tie):
    """题意需同时确认分组、去重计数、最高值和唯一的同分取舍。"""
    intent = BusinessIntent.from_question(question)
    if (intent.keep_ties or re.search(
        r"都保留|全部保留|全部列出|全局|最少|最低|倒数|前[二三四五六七八九十\d]"
        r"|(?:不(?:要|需|能|用|必)?|无需)(?:选|取|按|用|优先|去重)|按次数|按笔"
        r"|(?:金额|价格|销售额|成交额|订单数|笔数|件数|销量|单价|总额|收入)(?:最多|最高|最大|居首)",
        question,
    )):
        return False
    region = "省份" if partition == "省" else partition
    if (intent.distinct_buyers and intent.highest and intent.per_region == region
            and intent.smallest_key == tie):
        return True
    # 非地域分组等其他业务场景仍须有原有的完整文字证据。
    return (len(partition) >= 2 and re.search(r"(?:每个?|各个?)" + re.escape(partition), question)
            and re.search(r"(?:人数|去重.{1,8}数|不同.{1,8}数|数量)(?:最多|最高|第一名)", question)
            and re.search(r"(?:并列|相同|同数|同额).{0,10}" + re.escape(tie)
                          + r"(?:id|编号|编码|单号|标识)?(?:最小|升序)", question))


def _best_per_group(q, fact, key, fields, aliases, question, notes):
    """全局 LIMIT 1 仅在明确指定每组最大值及唯一并列顺序时改成组内排名。"""
    group, order, limit = (q.args.get(k) for k in ("group", "order", "limit"))
    if (not group or not order or not limit or limit.expression != exp.Literal.number(1)
            or q.args.get("offset") or q.args.get("having") or len(order.expressions) != 3
            or any(v and k != "expressions" for k, v in group.args.items())):
        return None
    part, measure, tie = order.expressions
    output = q.selects[-1]
    count = output.unalias()
    if (not isinstance(count, exp.Count) or not isinstance(count.this, exp.Distinct)
            or len(count.this.expressions) != 1 or not output.alias
            or not isinstance(measure.this, exp.Column) or measure.this.table
            or measure.this.name != output.alias or not measure.args.get("desc")
            or tie.args.get("desc") or not isinstance(tie.this, exp.Column)
            or not isinstance(part.this, exp.Column) or part.this.table == tie.this.table
            or part.this not in group.expressions or tie.this not in group.expressions
            or [s.unalias() for s in q.selects[:-1]] != group.expressions):
        return None
    column = count.this.expressions[0]
    if (not isinstance(column, exp.Column) or column.name.lower() != key
            or column.table != part.this.table or key in fields[aliases[column.table]]):
        return None
    partition_meta = fields[aliases[part.this.table]][part.this.name.lower()]
    p = _label(partition_meta)
    t = _label(fields[aliases[tie.this.table]][tie.this.name.lower()])
    question = unicodedata.normalize("NFKC", question).casefold()
    if (not p or len(t) < 2 or not _KEY.fullmatch(tie.this.name.lower())
            or not _first_by_count(question, p, t)):
        return None
    names = [s.output_name for s in q.selects]
    if len({n.lower() for n in names}) != len(names) or not all(_NAME.fullmatch(n) for n in names):
        return None
    rank_name = "group_position"
    if rank_name in {n.lower() for n in names}:
        return None
    column.set("table", exp.to_identifier(fact))
    rank_order = measure.copy()
    rank_order.set("this", count.copy())
    window = exp.Window(this=exp.RowNumber(), partition_by=[part.this.copy()],
                        order=exp.Order(expressions=[rank_order, tie.copy()]), over="OVER")
    q.set("order", None)
    q.set("limit", None)
    notes.append(f"已按 {fact}.{key} 去重计数。按每组计数降序、并列键升序取第一名。")
    if _unrequested_null_filter(q.args.get("where"), part.this, partition_meta, question):
        q.set("where", None)
        notes.append(f"问句未要求排除 {part.this.sql()} 为空的记录，已保留空值组参与排名。")
    q.select(window.as_(rank_name), append=True, copy=False)
    return exp.select(*(exp.column(n) for n in names)).from_(q.subquery("ranked_groups")).where(
        exp.column(rank_name).eq(1)
    )


def _ranked_cte(root, q, aliases, fields, tables, text):
    """仅核对单层、逐组取第一的明细查询，投影错误必须有唯一的真实字段来源。"""
    windows = list(q.find_all(exp.Window))
    if (len(windows) != 1 or not isinstance(windows[0].this, exp.RowNumber)
            or not isinstance(windows[0].parent, exp.Alias)
            or q.args.get("group") or q.args.get("limit") or root.find(exp.Subquery)
            or not root.args.get("from_") or root.args["from_"].this.name != root.ctes[0].alias
            or any(v and k not in {"expressions", "from_", "where", "with_"} for k, v in root.args.items())):
        return None
    window = windows[0]
    where = root.args.get("where")
    if (not where or where.this != exp.column(window.parent.alias).eq(1)
            or len(window.args.get("partition_by") or []) != 1 or not window.args.get("order")
            or len(window.args["order"].expressions) != 2):
        return None
    partition = window.args["partition_by"][0]
    measure, tie = window.args["order"].expressions
    if (not measure.args.get("desc") or tie.args.get("desc")
            or not all(isinstance(c, exp.Column) and c in q.selects
                       for c in (partition, measure.this, tie.this))
            or tie.this.table != measure.this.table or not _KEY.fullmatch(tie.this.name.lower())):
        return None
    group = _label(fields[aliases[partition.table]][partition.name.lower()])
    key = _label(fields[aliases[tie.this.table]][tie.this.name.lower()])
    if (not group or not key or not re.search(r"(?:各个?|每个?)" + re.escape(group), text)
            or not re.search(r"第一名|最高|最大", text)
            or not re.search(re.escape(key) + r"(?:id|编号|号|编码)?最小", text)):
        return None
    missing = [p for p in q.selects if isinstance(p, exp.Column)
               and p.table in aliases and p.name.lower() not in fields[aliases[p.table]]]
    if len(missing) != 1:
        return None
    bad = missing[0]
    owners = [a for a, t in aliases.items() if bad.name.lower() in fields[t]]
    if len(owners) != 1:
        return None
    owner = owners[0]
    label = _label(fields[aliases[owner]][bad.name.lower()])
    if not label or label not in text:
        return None
    notes = [f"已根据同一排名查询内的唯一字段来源，将 {bad.sql()} 改为 {owner}.{bad.name}。"]
    bad.set("table", exp.to_identifier(owner))
    # 只处理两条边上重复出现、无业务说明的分区日期等式。任何其他 ON 附加条件均不动。
    seen = {q.args["from_"].this.alias_or_name}
    partitions = []
    for join in q.args["joins"]:
        alias = join.this.alias_or_name
        count = len(partitions)
        links = []
        for test in _conjuncts(join.args.get("on")):
            if not isinstance(test, exp.EQ) or not all(
                isinstance(c, exp.Column) and c.table in aliases for c in (test.this, test.expression)
            ):
                return None
            a, b = test.this, test.expression
            if a.table == alias:
                a, b = b, a
            if b.table != alias or a.table not in seen or a.name != b.name:
                return None
            x, y, field = aliases[a.table], aliases[b.table], b.name.lower()
            if field == _link(x, y, fields) and (
                _owns(x, fields[x], field) or _owns(y, fields[y], field)
            ):
                links.append(test)
            elif re.fullmatch(r"(?:dt|ds|part(?:ition)?_date)", field):
                partitions.append(test)
            else:
                return None
        if len(links) != 1 or len(partitions) > count + 1:
            return None
        seen.add(alias)
        join.set("on", links[0])
    if partitions:
        field = partitions[0].this.name.lower()
        if (len(partitions) != 2 or any(t.this.name.lower() != field for t in partitions)
                or {c.table for t in partitions for c in (t.this, t.expression)} != aliases.keys()
                or re.search(r"同期|同天|同日|日期|时间|历史|截至|当天|按日|每天|月|年|最近|过去|近\d", text)
                or field in text or any(c.name.lower() == field for c in q.find_all(exp.Column))):
            return None
        for name in aliases.values():
            meta = fields[name][field]
            if (tables[name].get("partition_keys") or meta.get("column_comment") or meta.get("is_primary_key")
                    or meta.get("is_partition_key") or meta.get("is_partition")):
                return None
        notes.append(f"按实体键排名，移除模型额外添加的跨表 {field} 同日限制，请核实各表的分区口径。")
    return root, notes


def _bridge_query(q, aliases, fields, tables, schema, text, dialect, *, ranked_count=None):
    joins = q.args["joins"]
    broken = []
    # 两层排名时，另一条已确认的实体关联位于排名之后的外层查询。
    known = {ranked_count.table} if ranked_count is not None else set()
    seen = {q.args["from_"].this.alias_or_name}
    for i, join in enumerate(joins):
        on = join.args.get("on")
        if not isinstance(on, exp.EQ):
            return None
        a, b = on.this, on.expression
        if isinstance(a, exp.Subquery):
            a, b = b, a
        lookup = None
        if isinstance(b, exp.Subquery):
            lookup = _lookup(b)
            if not lookup or not isinstance(a, exp.Column) or lookup[1] != a.name.lower():
                return None
            b = lookup[2]
        if not isinstance(a, exp.Column) or not isinstance(b, exp.Column):
            return None
        new = join.this.alias_or_name
        if a.table == new:
            a, b = b, a
        if a.table not in seen or b.table != new:
            return None
        seen.add(new)
        x, y = aliases[a.table], aliases[b.table]
        k1, k2 = a.name.lower(), b.name.lower()
        if (not lookup and k1 == k2 and k1 == _link(x, y, fields)
                and (_owns(x, fields[x], k1) or _owns(y, fields[y], k1))):
            known.update((a.table, b.table))
        else:
            broken.append((i, a, b, lookup))
    if len(broken) != 1:
        return None
    index, a, b, lookup = broken[0]
    x, y = aliases[a.table], aliases[b.table]
    if (_shared(fields[x], fields[y]) or len(list(q.find_all(exp.Subquery))) != int(bool(lookup))
            or (not lookup and q.args.get("limit"))):
        return None
    # 一侧为明细，另一侧为维度，且还有一条已成立的实体关联指向同一明细。
    paths = []
    for mid, cols in fields.items():
        if mid in aliases.values() or not _base(mid, cols):
            continue
        ka, kb = _link(x, mid, fields), _link(y, mid, fields)
        if not ka or not kb or ka == kb:
            continue
        if a.name.lower() not in {ka, kb} or b.name.lower() not in {ka, kb}:
            continue
        if a.name.lower() != b.name.lower() and (ka != a.name.lower() or kb != b.name.lower()):
            continue
        if _owns(mid, cols, ka) and _owns(y, fields[y], kb):
            fact, foreign, dimension = a.table, ka, kb
        elif _owns(mid, cols, kb) and _owns(x, fields[x], ka):
            fact, foreign, dimension = b.table, kb, ka
        else:
            continue
        source = aliases[fact]
        if ranked_count is not None and foreign != ranked_count.name.lower():
            continue
        buyer = ((ranked_count is not None or lookup) and _label(cols[foreign]) in {"用户", "客户", "买家", "购买者", "下单人"}
                 and BusinessIntent.from_question(text).distinct_buyers)
        if (fact not in known or not _mentions(dimension, cols[dimension], text)
                or not (buyer or _mentions(foreign, cols[foreign], text))
                or not any(k != foreign and _KEY.fullmatch(k) and _owns(source, fields[source], k)
                           for k in fields[source])):
            continue
        paths.append((mid, ka, kb, fact, foreign, dimension))
    if len(paths) != 1:
        return None
    mid, ka, kb, fact, foreign, dimension = paths[0]
    if lookup and (lookup[:2] != (mid, dimension) or lookup[2].table != fact):
        return None
    if not _valid_path(schema, tables, fields, {*aliases.values(), mid}, dialect):
        return None
    link = "path_link"
    if link in {a.lower() for a in aliases}:
        return None
    table = exp.Table(this=exp.to_identifier(tables[mid]["table_name"]),
                      alias=exp.TableAlias(this=exp.to_identifier(link)))
    insertion = [
        exp.Join(this=t, kind="INNER", on=exp.column(k, table=alias).eq(exp.column(k, table=link)))
        for t, k, alias in ((table, ka, a.table), (joins[index].this, kb, b.table))
    ]
    q.set("joins", [*joins[:index], *insertion, *joins[index + 1:]])
    notes = [f"按两个实体键推断经 {mid} 关联，分别核对 {ka} 和 {kb}。请确认关联键唯一性和数据粒度。"]
    if lookup:
        q = _best_per_group(q, fact, foreign, fields, aliases, text, notes)
        if q is None:
            return None
    return q, notes


def _select_shape(q, allowed):
    return (isinstance(q, exp.Select) and q.args.get("from_") and _table(q.args["from_"].this)
            and not any(v and k not in allowed | {"expressions", "from_"} for k, v in q.args.items()))


def _ranked_counts(root, fields, tables, schema, text, dialect):
    """限定为聚合、组内排名、外层补名称三步。只改变第一步的实体绑定。"""
    first, second = root.ctes
    agg, ranked = first.this, second.this
    if (root.args["with_"].args.get("recursive") or first.alias_column_names or second.alias_column_names
            or first.alias.lower() == second.alias.lower() or first.alias.lower() in tables
            or second.alias.lower() in tables or root.find(exp.Subquery)
            or not _select_shape(agg, {"joins", "group", "where"}) or len(agg.selects) != 3
            or not _select_shape(ranked, set()) or len(ranked.selects) != 2
            or not _select_shape(root, {"with_", "joins", "where"}) or len(root.selects) != 4
            or ranked.args["from_"].this != exp.to_table(first.alias)
            or root.args["from_"].this.name != second.alias
            or len(agg.args.get("joins") or ()) != 1 or len(root.args.get("joins") or ()) != 1):
        return None
    inner, outer = agg.args["joins"][0], root.args["joins"][0]
    if any(not _table(j.this) or j.side or j.method or j.kind not in ("", "INNER")
           or not isinstance(j.args.get("on"), exp.EQ) for j in (inner, outer)):
        return None
    sources = [agg.args["from_"].this, inner.this, outer.this]
    aliases = {s.alias_or_name: s.name.lower() for s in sources}
    if (len({a.lower() for a in aliases}) != 3 or len(set(aliases.values())) != 3
            or not all(fields.get(n) for n in aliases.values())):
        return None
    dim, fact, item = (s.alias_or_name for s in sources)
    d, f, i = (aliases[a] for a in (dim, fact, item))
    part, wrong, total = agg.selects
    group = agg.args.get("group")
    if (not all(isinstance(c, exp.Column) and c.table == dim for c in (part, wrong))
            or not group or group.expressions != [part, wrong]
            or any(v and k != "expressions" for k, v in group.args.items())
            or not total.alias or not isinstance(total.this, exp.Count)
            or not isinstance(total.this.this, exp.Distinct) or len(total.this.this.expressions) != 1):
        return None
    counted = total.this.this.expressions[0]
    key = wrong.name.lower()
    if (not isinstance(counted, exp.Column) or counted.table != fact or key in fields[d]
            or key != _link(f, i, fields) or not _owns(i, fields[i], key)
            or counted.name.lower() == key or part.name.lower() not in fields[d]):
        return None
    region = fields[d][part.name.lower()]
    entity = _label(fields[i][key])
    intent = BusinessIntent.from_question(text)
    label = _label(region)
    if (not intent.distinct_buyers or not intent.highest or not intent.per_region
            or intent.per_region != ("省份" if label == "省" else label)
            or not entity or intent.smallest_key != entity or not _first_by_count(text, label, entity)):
        return None
    # 逐列核对排名字段与顺序，禁止用第二个 CTE 中的另一套规则证明第一层猜测。
    star, pos = ranked.selects
    window = pos.unalias()
    if (star != exp.Star() or not pos.alias or not isinstance(window, exp.Window)
            or not isinstance(window.this, exp.RowNumber) or window.args.get("spec")
            or window.args.get("alias") or window.args.get("partition_by") != [exp.column(part.name)]
            or not window.args.get("order") or len(window.args["order"].expressions) != 2
            or len({n.lower() for n in (part.name, wrong.name, total.alias, pos.alias)}) != 4):
        return None
    metric, tie = window.args["order"].expressions
    if (metric.this != exp.column(total.alias) or not metric.args.get("desc")
            or tie.this != exp.column(wrong.name) or tie.args.get("desc")):
        return None
    out = root.args["from_"].this.alias_or_name
    title = root.selects[2]
    item_id = exp.column(wrong.name, table=out)
    if (out.lower() == item.lower() or not isinstance(title, exp.Column) or title.table != item
            or title.name.lower() == key or _label(fields[i][title.name.lower()]) != entity
            or root.selects != [exp.column(part.name, table=out), item_id, title, exp.column(total.alias, table=out)]
            or outer.args["on"] != item_id.copy().eq(exp.column(wrong.name, table=item))
            or not root.args.get("where") or root.args["where"].this != exp.column(pos.alias, table=out).eq(1)):
        return None
    on = inner.args["on"]
    if (not isinstance(on.this, exp.Column) or on.this.table != dim or on.expression != counted
            or on.this.name.lower() == counted.name.lower()):
        return None
    result = _bridge_query(agg, aliases, fields, tables, schema, text, dialect, ranked_count=counted)
    if not result:
        return None
    bridge = agg.args["joins"][0].this.name.lower()
    if key in fields[bridge] or any(k.endswith("_" + key) for k in fields[bridge]):
        return None
    _, notes = result
    for col in (wrong, group.expressions[1]):
        col.set("table", exp.to_identifier(fact))
    notes.append(f"按外层实体键和计数来源，将分组及投影的 {dim}.{wrong.name} 改为 {fact}.{wrong.name}。")
    if _unrequested_null_filter(agg.args.get("where"), part, region, text):
        agg.set("where", None)
        notes.append(f"问句未要求排除 {part.sql()} 为空的记录，已保留空值组参与排名。")
    return root, notes


def _checked_result(result, schema, dialect):
    if not result:
        return None
    fixed, notes = result
    candidate = fixed.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
    if (parse_one(candidate, read=dialect) != fixed
            or validate_column_bindings(candidate, schema, dialect)):
        return None
    return candidate, notes


def repair_path(sql: str, dialect: str, schema: dict, question: str) -> tuple[str, list[str]] | None:
    """处理只有一条关联错接或缺少中间实体的三表查询，无法确认时沿用原结果。"""
    if not sql or not question or dialect not in {"hive", "mysql", "sqlite", "spark"}:
        return None
    text = re.sub(r"\s+", "", question.casefold())
    if re.search(r"已有sql|select|跨库|租户|对手方|双方|多角色|快照|拉链|版本|分区|直接关联|直接连接|相等|不经过|不要关联|不关联|不要通过", text):
        return None
    try:
        stmts = parse(sql, read=dialect)
        if len(stmts) != 1 or not isinstance(stmts[0], exp.Select):
            return None
        root = stmts[0]
        for n in root.walk():
            if (not (isinstance(n, _ALLOWED) or len(root.ctes) == 2 and isinstance(n, exp.Star)) or n.comments
                    or isinstance(n, exp.Identifier) and (n.quoted or not _NAME.fullmatch(n.name))
                    or isinstance(n, exp.Column) and (n.db or n.catalog)):
                return None
        tables, fields = _catalog(schema)
        if len(root.ctes) == 2:
            result = _ranked_counts(root, fields, tables, schema,
                                    unicodedata.normalize("NFKC", text).casefold(), dialect)
            return _checked_result(result, schema, dialect)
        if len(root.ctes) > 1:
            return None
        q = root.ctes[0].this if root.ctes else root
        joins = q.args.get("joins") or []
        if (len(joins) != 2 or not q.args.get("from_") or q.find(exp.CTE)
                or (not root.ctes and q.find(exp.Window))):
            return None
        sources = [q.args["from_"].this, *(j.this for j in joins)]
        if (not all(_table(t) for t in sources)
                or any(j.side or j.method or j.kind not in ("", "INNER") for j in joins)):
            return None
        aliases = {t.alias_or_name: t.name.lower() for t in sources}
        if (len({a.lower() for a in aliases}) != 3 or len(set(aliases.values())) != 3
                or not all(fields.get(n) for n in aliases.values())):
            return None
        if not _valid_path(schema, tables, fields, set(aliases.values()), dialect):
            return None
        if root.ctes:
            result = _ranked_cte(root, q, aliases, fields, tables, text)
        else:
            result = _bridge_query(q, aliases, fields, tables, schema, text, dialect)
        return _checked_result(result, schema, dialect)
    except (SqlglotError, TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return None
