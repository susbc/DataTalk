"""在本次可见 Schema 中挑选模型输入，不改变校验、执行使用的元数据。"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from html import escape

from ..database_id import same_database_id
from ..knowledge.visibility import owned, visible_join
from .metric_plan import daily_order_source, metric_plan
from .stored_counts import stored_totals
from .join_paths import candidate_path, is_summary, shared_scopes


@dataclass(eq=False, slots=True)
class _Row:
    text: str
    comment: str = ""
    header: _Row | None = None


@dataclass
class SchemaPrompt:
    # 按优先级分批分配空间，展示时再把列放回所属表头下。
    groups: list[list[_Row]]
    has_window_metric: bool = False
    daily_series: bool = False
    has_join_path: bool = False
    non_ascii_names: bool = False
    grouped_counts: bool = False
    daily_source: bool = False

    @staticmethod
    def _render(rows: dict[_Row, str]) -> str:
        blocks = defaultdict(list)
        for row, value in rows.items():
            blocks[row.header or row].append(value)
        return "\n".join(line for block in blocks.values() for line in block)

    def __str__(self) -> str:
        return self._render({row: row.text + row.comment for group in self.groups for row in group})

    def escaped_length(self, cap: int) -> int:
        """大库只计到上限，避免拼接并转义整库的描述。"""
        used = 0
        for group in self.groups:
            for row in group:
                if used + len(row.text) + len(row.comment) >= cap:
                    return cap
                used += bool(used) + len(escape(row.text + row.comment, quote=False))
                if used >= cap:
                    return cap
        return used

    def bounded(self, limit: int) -> str:
        """不拆字段、转义实体或 JOIN 条件。表头未入选时禁止输出其字段。"""
        marker = "…[内容已截断]"
        kept = {}
        omitted = self.escaped_length(limit + 1) > limit
        remaining = limit - (len(marker) + 1 if omitted else 0)
        for group in self.groups:
            if remaining <= 0:
                break
            comments = []
            for row in group:
                if row.header and row.header not in kept:
                    continue
                if len(row.text) > remaining:
                    continue
                text = escape(row.text, quote=False)
                cost = len(text) + bool(kept)
                if cost <= remaining:
                    kept[row] = text
                    remaining -= cost
                    if row.comment:
                        comments.append(row)
            for row in comments:
                if len(row.comment) <= remaining:
                    suffix = escape(row.comment, quote=False)
                    if len(suffix) <= remaining:
                        kept[row] += suffix
                        remaining -= len(suffix)
            # 本批字段已放不下时，不用零星余量再引入低优先级的空表头。
            if any(row.header and row not in kept for row in group):
                break
        result = self._render(kept)
        if omitted and limit >= len(marker):
            return result + ("\n" if result else "") + marker
        return result


def _weight(relation: dict) -> float:
    try:
        value = float(relation.get("weight") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return value if math.isfinite(value) else 0.0


def _reviewed(edge):
    return edge.get("source") == "manual_review"


def _relationship(relation: dict) -> _Row:
    left, right = relation["from_table"], relation["to_table"]
    details = [str(relation.get("join_type") or relation.get("type") or "关联")]
    source, target = relation.get("from_column"), relation.get("to_column")
    if source and target:
        details.append(f"ON {left}.{source} = {right}.{target}")
        if _reviewed(relation):
            details.append("人工确认")
    if extra := relation.get("extra_condition"):
        details.append(f"extra: {extra}")
    if weight := _weight(relation):
        details.append(f"weight={weight:.2f}")
    return _Row(f"{left} -> {right} ({', '.join(details)})")


def _field(column: dict, header: _Row) -> _Row:
    # 字段名只写一次，省去重复的排序规则和字符宽度，保留枚举、主键与数值精度。
    dtype = column.get("column_type") or "未知类型"
    dtype = re.split(r"\s+COLLATE\s+", dtype, maxsplit=1, flags=re.I)[0]
    dtype = re.sub(r"^((?:N?VAR)?CHAR)\(\d+\)$", r"\1", dtype, flags=re.I)
    pk = " PK" if column.get("is_primary_key") else ""
    comment = column.get("column_comment")
    if discriminator := column.get("type_discriminator"):
        comment = f"与 {discriminator} 联合唯一 " + (comment or "")
    return _Row(
        f"{column.get('column_name')}:{dtype}{pk}", f" {comment}" if comment else "", header
    )


def _terms(value: str, *, query: bool = False) -> set[str]:
    """中文用相邻双字，英文用完整单词，避免分词字典依赖和单字误匹配。"""
    value = str(value or "").casefold()
    # 时间窗口可直接对应已有聚合列，例如「近 7 天」和 visits_7d。
    terms = {n + "d" for n in re.findall(r"(?<!\d)(\d+)\s*(?:天|days?\b|d(?![a-z]))", value)}
    # “最近 N 天”限定统计范围，并不表示查询某个实体的“最近一次”属性。
    if query:
        value = re.sub(r"(?:最近|过去|近)\s*\d+\s*天", " ", value)
    # 显式标识符按整体匹配。拆分问题中的复合列名会召回所有含相同前缀的表。
    if not query:
        value = value.replace("_", " ")
    words = re.findall(r"[a-z][a-z0-9_$]+|[一-鿿]+", value)
    for word in words:
        if word.isascii():
            terms.add(word)
        else:
            terms.update(word[i : i + 2] for i in range(len(word) - 1))
    return terms


def _interleave(columns) -> list[_Row]:
    """多张宽表按列轮流取，避免第一张表独占预算。"""
    pending = deque(iter(group) for group in columns)
    result = []
    while pending:
        group = pending.popleft()
        if (row := next(group, None)) is not None:
            result.append(row)
            pending.append(group)
    return result


def _retrieval_hits(knowledge_results, headers, owners):
    """只接受本次目录中存在的表及字段，保留首次命中的相对排名。"""
    rank = {}
    hits = set()
    for i, (node, _) in enumerate(knowledge_results or ()):
        if node.get("node_type") == "column":
            name, field = node.get("table_name"), node.get("name")
            if name not in owners.get(field, ()):
                continue
            hits.add((name, field))
        elif node.get("node_type") == "table":
            name = node.get("name")
        else:
            continue
        if name in headers:
            rank.setdefault(name, i)
    return rank, hits


def _verified_path(edges, endpoints, relevance):
    """只查两端之间的完整路径。检索命中的其他表及不带键的边不能抢占路径。"""
    if not endpoints:
        return []
    direct = []
    bridges = defaultdict(lambda: defaultdict(list))
    for edge in edges:
        if not edge.get("from_column") or not edge.get("to_column"):
            continue
        a, b = edge["from_table"], edge["to_table"]
        if a == b:
            continue
        if a in endpoints and b in endpoints:
            direct.append(edge)
        elif a in endpoints:
            bridges[b][a].append(edge)
        elif b in endpoints:
            bridges[a][b].append(edge)
    if direct:
        return direct

    def score(middle):
        # 每一侧按权重排序。保留同一端点的其他关系，避免丢失复合条件或角色。
        legs = [bridges[middle][name][0] for name in endpoints]
        weights = [_weight(edge) for edge in legs]
        return sum(map(_reviewed, legs)), relevance.get(middle, 0), min(weights), max(weights)

    middle = max((m for m in bridges if len(bridges[m]) == 2), key=score, default=None)
    if middle is not None:
        return [edge for name in endpoints for edge in bridges[middle][name]]

    # 对长路径只遍历已有边，分别检查其两侧是否可达指定端点。
    left, right = endpoints
    centers = defaultdict(list)
    for edge in edges:
        a, b = edge["from_table"], edge["to_table"]
        if a == b or not edge.get("from_column") or not edge.get("to_column"):
            continue
        if left in bridges.get(b, {}) and right in bridges.get(a, {}):
            a, b = b, a
        if left in bridges.get(a, {}) and right in bridges.get(b, {}):
            centers[a, b].append(edge)
    if not centers:
        return []

    def path_score(pair):
        a, b = pair
        legs = (bridges[a][left], centers[pair], bridges[b][right])
        return (sum(_reviewed(leg[0]) for leg in legs), relevance.get(a, 0) + relevance.get(b, 0),
                min(_weight(leg[0]) for leg in legs))

    a, b = max(centers, key=path_score)
    return [*bridges[a][left], *centers[a, b], *bridges[b][right]]


def _rank_relationships(relationships, active, endpoints, relevance, entities):
    """先保留能连通两个业务端点的已知路径，再展示其他命中关系。"""
    edges = sorted(relationships or (), key=lambda e: (_reviewed(e), _weight(e)), reverse=True)
    reviewed = [e for e in edges if _reviewed(e)]
    if reviewed:
        # 仅在提示中消除同一表对的冲突来源，保留全部已审核角色和原始连接方向。
        # 历史长条件若和审核键共用一行，预算不足时会连审核键一起丢失。
        def pair(edge):
            return frozenset((edge["from_table"], edge["to_table"]))

        confirmed = {pair(e) for e in reviewed}
        edges = [e for e in edges if _reviewed(e) or pair(e) not in confirmed]

    def find_path(targets):
        return (reviewed and _verified_path(reviewed, targets, relevance)
                or _verified_path(edges, targets, relevance))

    path = find_path(endpoints)
    chosen = {id(edge) for edge in path}
    if path:
        for target in entities:
            connected = {e[side] for e in path for side in ("from_table", "to_table")}
            if target in connected or len(connected) >= 4:
                continue
            branches = [find_path((start, target)) for start in sorted(connected)]
            branch = min((b for b in branches if b),
                         key=lambda b: (not all(map(_reviewed, b)), len(b)), default=[])
            if len(connected | {e[k] for e in branch for k in ("from_table", "to_table")}) <= 4:
                path.extend(e for e in branch if id(e) not in chosen)
                chosen.update(id(e) for e in branch)
    direct, adjacent, other = [], [], []
    neighbors = {}
    for edge in edges:
        if id(edge) in chosen:
            continue
        left, right = edge["from_table"], edge["to_table"]
        if left in active and right in active:
            direct.append(edge)
        elif left in active or right in active:
            neighbors[right if left in active else left] = None
            adjacent.append(edge)
        else:
            other.append(_relationship(edge))
    if not path and not direct and adjacent:
        direct.append(adjacent.pop(0))
    return path, direct, adjacent, other, neighbors


def _anchors(focus, explicit, matches):
    """两个独立的业务需求才需要提示关联。避免把检索噪声或重复命中当成关联依据。"""
    if len(focus) < 2 or not focus[0]:
        return None
    left = focus[0]
    if len(explicit) > 1:
        return left, focus[1]
    ignored = {"id", "删除", "已删", "未删", "时间", "类型", "状态", "编码", "金额"}
    for right in focus[1:]:
        if (
            right
            and not is_summary(right)
            and matches[right] - matches[left] - ignored
            and matches[left] - matches[right] - ignored
        ):
            return left, right
    return None


def _detail_path(catalog, matches, query):
    """宽表、快照和原始实体表并存时，先尝试用原始表完整覆盖独立的业务对象。"""
    if not any(is_summary(name) or name.lower().startswith("dwd_") for name in catalog):
        return []
    base = {
        name: fields for name, fields in catalog.items()
        if not is_summary(name) and not name.lower().startswith(("dim_", "dwd_"))
        and not {"start_date", "end_date"} <= fields.keys()
    }
    owners = defaultdict(set)
    requested = set()
    for name, fields in base.items():
        for word in matches[name] - {"id", "编码", "金额", "时间", "状态", "日期", "类型", "名称", "dt"}:
            owners[word].add(name)
        for field, column in fields.items():
            if not field.lower().endswith(("_id", "_code", "_no")):
                continue
            stem = field.lower().rsplit("_", 1)[0]
            if name.lower() not in {stem, stem + "_info"} and not name.lower().endswith("_" + stem):
                continue
            label = re.fullmatch(r"([一-鿿]{2,}?)单?(?:ID|单号|编码|编号)", column.get("column_comment") or "", re.I)
            if label and label[1] in query:
                requested.add(name)
    for names in owners.values():
        if len(names) == 1:
            requested.update(names)
    if not 2 <= len(requested) <= 4:
        return []
    first, second, *others = sorted(requested, key=lambda n: (-len(matches[n]), n))
    path = candidate_path(first, second, base, requested, query, entities=others)
    included = {table for edge in path for table in (edge.left, edge.right)}
    return path if requested <= included else []


def _catalog_scope(tables, columns):
    """外部适配器可以只提供字段。若同名表涉及多个库，不按字段返回顺序选库。"""
    databases = {}
    blocked = set()
    names = Counter(str(t.get("table_name", "unknown")).casefold() for t in tables)
    for table in tables:
        name, db = table.get("table_name", "unknown"), table.get("database_id")
        if names[str(name).casefold()] > 1 or not owned(table, db):
            blocked.add(name)
        databases[name] = db
    explicit = {name for name, db in databases.items() if db is not None}
    counts = Counter()
    for column in columns:
        name, db = column.get("table_name"), column.get("database_id")
        counts[name, str(column.get("column_name")).casefold()] += 1
        if name in explicit:
            continue
        if databases.get(name) is None:
            databases[name] = db
        elif db is not None and not same_database_id(databases[name], db):
            blocked.add(name)
    return {name: db for name, db in databases.items() if name not in blocked}, counts


def schema_prompt(
    tables,
    columns,
    relationships=None,
    notes=None,
    *,
    query="",
    knowledge_results=None,
) -> SchemaPrompt:
    """显式名称和字段描述可独立召回。检索只影响排序，不能引入外部表或列。"""
    text = query.casefold()
    identifiers = set(re.findall(r"[a-z0-9_$]+", text))
    terms = _terms(text, query=True)
    windows = set(re.findall(r"(?:近|过去)\s*([1-9]\d{0,4})\s*天", text))
    daily = bool(windows and re.search(r"每天|每日|按天|按日|逐日", text))
    if "标价" in text:
        terms.update(("单价", "价格", "price"))

    def named(name) -> bool:
        key = str(name or "").casefold()
        return key in identifiers or (
            bool(key) and not re.fullmatch(r"[a-z0-9_$]+", key) and key in text
        )

    headers = {}
    matches = defaultdict(set)
    table_matches = {}
    tables, columns = tuple(tables), tuple(columns)
    databases, counts = _catalog_scope(tables, columns)
    for table in tables:
        name = table.get("table_name", "unknown")
        if name not in databases:
            continue
        comment = table.get("table_comment")
        headers[name] = _Row(f"表 [{name}]", f" ({comment})" if comment else "")
        matches[name].update(terms & (_terms(name) | _terms(comment)))
        table_matches[name] = matches[name].copy()

    fields = defaultdict(list)
    owners = defaultdict(set)
    key_terms = defaultdict(set)
    catalog = defaultdict(dict)
    requested_entities = set()
    window_columns = {}
    primary = defaultdict(set)
    unavailable = set()
    for column in columns:
        name, field = column.get("table_name"), column.get("column_name")
        if name not in databases:
            continue
        db = databases[name]
        if counts[name, str(field).casefold()] > 1 or not owned(column, db):
            unavailable.add((name, field))
            continue
        if db is not None and column.get("database_id") is None:
            column = dict(column, database_id=db)
        if name not in headers:
            headers[name] = _Row(f"表 [{name}]" if name else "字段")
        overlap = terms & (_terms(field) | _terms(column.get("column_comment")))
        if name and field:
            catalog[name][field] = column
            period = re.search(r"_(\d+)d$", field, re.I) if windows and not daily else None
            if period and period[1] in windows:
                window_columns[name, field] = period[1]
            # “某某记录/流水”优先取带有该实体单号的明细，避免只命中同名汇总金额。
            title = column.get("column_comment") or ""
            entity = re.fullmatch(r"([一-鿿]{2,}?)单?(?:ID|单号|编码)", title, re.I)
            if entity and field.lower().endswith(("_id", "_no", "_code")):
                stem = field.lower().rsplit("_", 1)[0]
                if daily and entity[1] in text and name.lower().endswith(f"_{stem}"):
                    requested_entities.add(name)
                for suffix in ("记录", "流水", "资料", "档案", "目录", "表"):
                    phrase = entity[1] + suffix
                    if phrase in text:
                        overlap.add(phrase)
                        if name.lower().endswith((f"_{stem}", f"{stem}_info")):
                            requested_entities.add(name)
        matches[name].update(overlap)
        fields[name].append((column, len(overlap)))
        owners[field].add(name)
        if str(field).lower().endswith(("_id", "_no", "_key", "_code")):
            key_terms[field].update(overlap)
            if column.get("is_primary_key"):
                primary[name].add(field)

    relationships = [
        edge for edge in relationships or ()
        if visible_join(edge, databases, catalog, partial=True)
        and not any((edge[f"{s}_table"], edge.get(f"{s}_column")) in unavailable for s in ("from", "to"))
    ]
    totals = stored_totals(query, (c for entries in fields.values() for c, _ in entries))
    rank, hits = _retrieval_hits(knowledge_results, headers, owners)
    named_tables = {name for name in headers if named(name)}
    explicit = named_tables.copy()
    for field, names in owners.items():
        if named(field):
            # 多表共有的 id 等列名不能视为用户点名了所有这些表。
            if len(names) == 1:
                explicit.update(names)
            else:
                for name in names:
                    matches[name].add(field.casefold())
    # 同一业务键在其他表的说明可协助定位没有注释的实体表。只用于排序，
    # 不移植注释、不推断关联。普通 id 不参与。
    entity_hits = set()
    for name, keys in primary.items():
        for field in keys:
            if key_terms[field]:
                matches[name].update(key_terms[field])
                entity_hits.add(name)

    # 按覆盖的不同词排序，列数多、反复提及同一词的表不会获得额外加分。
    summary_requested = re.search(r"大盘|日报|每日排名|汇总表|报表", text)
    history_requested = re.search(r"拉链|版本|历史|有效期|快照", text)

    # 单一维度的日报优先选键与输出指标均明确的专用汇总表。
    # 宽表可能为每个用户、类目重复同一维度的日金额，仍保留候选和显式表名优先级。
    if summary_requested and "日报" in text and not re.search(r"大盘|看板|综合|全局", text):
        for name, cols in catalog.items():
            keys = [c for k, c in cols.items() if k.lower().endswith(("_id", "_code", "_no"))]
            if not is_summary(name) or len(keys) != 1 or not ({"dt", "stat_date"} & cols.keys()):
                continue
            label = keys[0].get("column_comment") or ""
            if label and label in text and any(
                re.fullmatch(r"[一-鿿]{2,}(?:额|量|数)", title) and title in text
                for c in cols.values() if (title := c.get("column_comment"))
            ):
                requested_entities.add(name)

    daily_owner = None
    if metric_plan(query).after_first_day and not (explicit or history_requested or requested_entities):
        daily_owner = daily_order_source(catalog)
        if daily_owner:
            requested_entities.add(daily_owner)
            hits.update((daily_owner, field) for field in catalog[daily_owner])

    def detail_cost(name):
        if not summary_requested and is_summary(name):
            return 2
        if not history_requested and {"start_date", "end_date"} <= catalog[name].keys():
            return 1
        return 0

    ranked = sorted(
        (name for name in headers if name in explicit or name in rank or matches[name] or (daily_owner and name == daily_owner)),
        key=lambda name: (
            name not in explicit,
            name not in requested_entities,
            detail_cost(name) - len(matches[name]),
            detail_cost(name),
            name not in entity_hits,
            rank.get(name, math.inf),
        ),
    )
    # 泛化词可能命中数百张表。控制首批表头数量，给明确点名的列和关系留空间。
    initial = max(5, len(rank), len(explicit))
    later = ranked[initial:]
    focus = ranked[:initial]
    active = set(focus)
    # 显式点名的两张表是关联目标，第三张表仅有某个列名命中时不替代端点。
    if len(named_tables) == 2:
        endpoints = tuple(name for name in ranked if name in named_tables)
    else:
        endpoints = _anchors(ranked, explicit or requested_entities, matches)
    relevance = {}
    entities = []
    if endpoints:
        covered = matches[endpoints[0]] | matches[endpoints[1]]
        relevance = {
            name: len(matches[name] - covered) - detail_cost(name)
            - int(name not in explicit and name.lower().startswith("dwd_"))
            for name in catalog
        }
        entities = [name for name in ranked if name in named_tables and name not in endpoints][:2]
        # 额外维度需有明确命名或独立的表级业务词，不能只凭召回排名或重复字段。
        for name in ranked:
            if len(entities) == 2:
                break
            if name in endpoints or name in entities or detail_cost(name):
                continue
            extra = table_matches.get(name, set()) - covered - {"id", "明细", "记录", "信息", "状态"}
            if name in explicit or name in requested_entities or extra:
                entities.append(name)
                covered.update(matches[name])
    verified, direct, adjacent, other, neighbors = _rank_relationships(
        relationships, active, endpoints, relevance, entities
    )
    candidates = []
    detail_path = []
    if not (relationships or explicit or summary_requested or history_requested or daily or windows or daily_owner):
        detail_path = _detail_path(catalog, matches, text)
    if not verified and not daily_owner and (endpoints or detail_path):
        path = detail_path or candidate_path(*endpoints, catalog, ranked, text, relevance=relevance, entities=entities)
        # 已知的半条路径可能有不同键、角色或附加条件，不能用同名键重写它。
        known = {frozenset((e["from_table"], e["to_table"])) for e in relationships or ()}
        if any(frozenset((pair.left, pair.right)) in known for pair in path):
            path = []
        if path:
            if detail_path:
                focus = list(dict.fromkeys(name for pair in path for name in (pair.left, pair.right)))
                active = set(focus)
            # 整条路径共用一行，字段和表头先于推断，预算不足时不拆成半条。
            scopes = set()
            for pair in path:
                if pair.type_field:
                    hits.add((pair.left, pair.type_field))
                for field, label in shared_scopes(pair, catalog):
                    hits.update(((pair.left, field), (pair.right, field)))
                    scopes.add(label)
                for name, field in ((pair.left, pair.source), (pair.right, pair.target)):
                    hits.add((name, field))
                    if name not in active:
                        focus.append(name)
                        active.add(name)
            hints = "，".join(pair.describe() for pair in path)
            if scopes:
                hints += f"（另需核对{'、'.join(sorted(scopes))}范围）"
            candidates.append(_Row(f"候选关联键（未验证，仅按需使用） {hints}"))
    for edge in [*verified, *direct]:
        for side in ("from", "to"):
            name = edge[f"{side}_table"]
            hits.add((name, edge.get(f"{side}_column")))
            if name in headers and name not in active:
                focus.append(name)
                active.add(name)

    rest = [
        n for n in dict.fromkeys([*neighbors, *later, *headers]) if n in headers and n not in active
    ]
    compact_owner = None
    # 唯一窗口列已覆盖所有命中词时，其他表只展示表名。明确点名、关系和
    # 不同业务对象优先，不能为了减少噪声隐藏关联所需的字段。
    if len(window_columns) == 1 and not relationships and not candidates:
        owner, _ = next(iter(window_columns))
        if (
            owner in active
            and not explicit - {owner}
            and all(words <= matches[owner] for words in matches.values())
        ):
            rest = [name for name in focus + rest if name != owner]
            focus = [owner]
            active = {owner}
            compact_owner = owner
    if not focus:
        # 无直接命中时让所有表名先于普通字段出现，避免目录末尾的表消失。
        focus, rest = rest, []
    shared = {field for field in key_terms if len(owners[field] & active) > 1}

    detail_series = daily and requested_entities and not (
        summary_requested or verified or direct or candidates
    )
    covered_terms = set().union(*(matches[name] for name in active)) if detail_path else set()

    def show_columns(name):
        if detail_path and name and name not in active and matches[name] <= covered_terms:
            return not (is_summary(name) or name.lower().startswith(("dim_", "dwd_")))
        if compact_owner:
            return name == compact_owner
        # 已命中具体业务对象的逐日查询，避免掺入额外维度的汇总表。
        return not (detail_series and is_summary(name) and name not in explicit)

    exact, priority, regular = defaultdict(list), defaultdict(list), defaultdict(list)
    for name in focus:
        if not show_columns(name):
            continue
        for column, score in sorted(fields[name], key=lambda item: -item[1]):
            field = column.get("column_name")
            row = _field(column, headers[name])
            if period := window_columns.get((name, field)):
                # 突出窗口列的归属，避免模型把列名理解为第二张表。
                row.text += f"（{name} 表已统计的近 {period} 天数值）"
                target = exact
            elif named(field) or (name, field) in hits:
                target = exact
            elif score or column.get("is_primary_key") or field in shared:
                target = priority
            else:
                target = regular
            if metric := totals.get((name, field)):
                required = "，先筛选此列 > 0" if metric.positive else ""
                row.text += f"（已统计的{metric.label}数{required}，按组求和）"
                target = exact
            target[name].append(row)

    if daily and len(windows) == 1 and not re.search(r"截至|截止|不含|不包括|昨天|昨日", text):
        days = int(next(iter(windows)))
        candidates.append(_Row(f"默认逐日区间：今天前 {days - 1} 天至今天，含首尾，共 {days} 天。"))

    lineage = []
    if notes and notes.strip():
        lineage.append(
            _Row("数仓知识（来自血缘图谱检索，括号内为来源与可信度标注）:\n" + notes.strip())
        )
    # 两跳和每一条附加条件共用预算。先放表头和完整路径，最后才填可选的表注释。
    leading = [headers[name] for name in focus]
    if verified:
        leading.append(_Row("\n".join(_relationship(edge).text for edge in verified)))
    return SchemaPrompt(
        [
            leading,
            [_relationship(edge) for edge in direct],
            _interleave(exact.values()),
            candidates,
            _interleave(priority.values()),
            _interleave(regular.values()),
            [_relationship(edge) for edge in adjacent],
            lineage,
            [headers[name] for name in rest],
            _interleave(
                [
                    [_field(c, headers[name]) for c, _ in fields[name]]
                    for name in rest
                    if show_columns(name)
                ]
            ),
            other,
        ],
        has_window_metric=bool(compact_owner),
        grouped_counts=bool(totals and set(t for t, _ in totals).issubset(active)),
        daily_series=daily,
        daily_source=daily_owner is not None and daily_owner in active,
        has_join_path=bool(verified or candidates),
        non_ascii_names=any(not str(k).isascii() for names in (headers, owners) for k in names),
    )
