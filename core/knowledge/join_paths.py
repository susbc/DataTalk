"""在现有单库详情中找简单 JOIN 路径。只读，保留每条边原来的连接方向。"""

from __future__ import annotations

import heapq
import json
from collections import Counter, defaultdict, deque
from dataclasses import asdict, dataclass

from . import join_discovery
from .details import join_column_type, valid_database_id
from .graph_scope import GraphConflict
from .visibility import owned, visible_join

MAX_HOPS = 4
MAX_PATHS = 5
MAX_TABLES = 5_000
MAX_COLUMNS = 50_000
MAX_LINKS = 30_000
MAX_EXPANSIONS = 20_000

# 来源只分排序层级，不代表统计概率。未知来源不显示图中的原始值。
_SOURCES = ("manual_review", "ddl_foreign_key", "ddl_rule", "history_extracted", "ddl_ai", "other")
_RANK = {s: i for i, s in enumerate((*_SOURCES, "candidate"))}
_JOIN_TYPES = {
    "JOIN", "INNER JOIN", "LEFT JOIN", "LEFT OUTER JOIN", "RIGHT JOIN", "RIGHT OUTER JOIN",
    "FULL JOIN", "FULL OUTER JOIN",
}


@dataclass(frozen=True)
class Step:
    from_table: str
    from_column: str
    to_table: str
    to_column: str
    join_type: str | None
    source: str
    candidate_score: int | None = None


@dataclass(frozen=True)
class Path:
    tables: tuple[str, ...]
    steps: tuple[Step, ...]

    @property
    def weakest_source(self) -> str:
        return max((step.source for step in self.steps), key=_RANK.get)

    @property
    def preview_only(self) -> bool:
        return self.weakest_source == "candidate"


@dataclass(frozen=True)
class PathReport:
    source: str
    target: str
    max_hops: int
    include_candidates: bool
    paths: tuple[Path, ...]
    truncated: bool
    search_limited: bool
    candidates_limited: bool
    ambiguous_pairs: int


def _name(obj):
    value = obj.get("name")
    return value if isinstance(value, str) and len(value) <= 128 and value.isidentifier() else ""


def _uid(obj):
    uid = obj.get("uid")
    return uid if isinstance(uid, str) and uid.strip() else ""


def _catalog(data):
    db = data.get("database_id")
    if not valid_database_id(db) or not owned(data, db):
        raise GraphConflict("知识库归属无效或已停用")
    tables = data["tables"]
    if len(tables) > MAX_TABLES or sum(len(t["columns"]) for t in tables) > MAX_COLUMNS:
        raise OverflowError
    nodes = [n for t in tables for n in (t, *t["columns"])]
    if sum(len(n.get("links") or ()) for n in nodes) > MAX_LINKS:
        raise OverflowError

    # 与 SQL 可见性一致，同名即排除，不能先过滤掉停用的重名对象再猜测。
    ids = Counter(_uid(n) for n in nodes)
    ids[_uid(data)] += 1
    table_names = Counter(_name(t).casefold() for t in tables)
    internal = join_discovery.internal_table_names(data)
    by_id, catalog = {}, {}
    for table in tables:
        name, uid = _name(table), _uid(table)
        if (not name or not uid or ids[uid] != 1 or name.casefold() in internal or table_names[name.casefold()] != 1
                or table.get("detached") is not False or table.get("hidden_columns")
                or not owned(table, db)):
            continue
        by_id[uid] = name
        columns = catalog[name] = {}
        fields = Counter(_name(c).casefold() for c in table["columns"])
        composite = sum(c.get("is_primary_key") is True for c in table["columns"]) > 1
        for col in table["columns"]:
            field = _name(col)
            if (not field or not _uid(col) or ids[col["uid"]] != 1 or fields[field.casefold()] != 1
                    or not owned(col, db) or col.get("table_name") not in (None, name)
                    or col.get("is_partition") or col.get("is_partition_key")):
                continue
            kind = join_column_type(col)
            columns[field] = {"column_type": kind, "partial_key": composite and col.get("is_primary_key")}
    return by_id, catalog


def available_tables(data: dict) -> list[str]:
    """只提供在本库中能唯一定位的在用表。"""
    return sorted(_catalog(data)[1])


def _compatible(catalog, left, a, right, b):
    if left == right or not isinstance(a, str) or not isinstance(b, str):
        return False
    source = catalog.get(left, {}).get(a)
    target = catalog.get(right, {}).get(b)
    return bool(source and target and not target["partial_key"] and join_discovery.compatible_types(
        source["column_type"], target["column_type"]
    ))


def _stored(data, by_id, catalog):
    databases = {name: data["database_id"] for name in catalog}
    for table in data["tables"]:
        left = by_id.get(_uid(table))
        if not left:
            continue
        for edge in table.get("links") or ():
            if edge.get("kind") != "CONNECTS":
                continue
            target = edge.get("target")
            right = by_id.get(target) if isinstance(target, str) else None
            a, b = edge.get("from_column"), edge.get("to_column")
            if not _compatible(catalog, left, a, right, b):
                continue
            if not visible_join(dict(edge, from_table=left, to_table=right), databases, catalog):
                continue
            join = edge.get("join_type")
            join = " ".join(join.upper().split()) if isinstance(join, str) and len(join) <= 32 else ""
            if join not in _JOIN_TYPES:
                continue
            source = edge.get("source")
            if source == "historical":
                source = "history_extracted"
            step = Step(left, a, right, b, join, source if source in _SOURCES else "other")
            yield step, bool(edge.get("has_extra_condition") or edge.get("extra_condition"))


def _graph(data, by_id, catalog, include_candidates):
    groups = defaultdict(list)
    for edge, conditional in _stored(data, by_id, catalog):
        groups[tuple(sorted((edge.from_table, edge.to_table)))].append((edge, conditional))
    pairs = {}
    for pair, edges in groups.items():
        # 与 SQL 提示相同，人工审核优先于同表对的其他来源。仍有多个业务角色时不任选一条。
        relevant = [row for row in edges if row[0].source == "manual_review"] or edges
        # 有附加条件的审核关系不能被旧的无条件历史边替代。
        if any(conditional for _, conditional in relevant):
            continue
        choices = [e for e, _ in relevant]
        if len({(e.from_table, e.from_column, e.to_column, e.join_type) for e in choices}) == 1:
            pairs[pair] = min(choices, key=lambda e: _RANK[e.source])
    ambiguous = len(groups) - len(pairs)

    limited = False
    if include_candidates:
        suggestions = join_discovery.discover_report(data)
        limited = suggestions.truncated
        for item in suggestions.candidates:
            keys = item.from_table, item.from_column, item.to_table, item.to_column
            pair = tuple(sorted((item.from_table, item.to_table)))
            if pair not in groups and _compatible(catalog, *keys):
                pairs[pair] = Step(*keys, None, "candidate", item.score)

    graph = defaultdict(list)
    for edge in pairs.values():
        graph[edge.from_table].append((edge.to_table, edge))
        graph[edge.to_table].append((edge.from_table, edge))
    for neighbors in graph.values():
        neighbors.sort(key=lambda n: (_RANK[n[1].source], -(n[1].candidate_score or 0), n[0]))
    return graph, ambiguous, limited


def _distances(graph, target, max_hops):
    """从终点反向求最短距离，以便提前剪掉剩余跳数内一定到不了的分支。"""
    distances, todo = {target: 0}, deque([target])
    while todo:
        node = todo.popleft()
        if distances[node] < max_hops:
            for neighbor, _ in graph.get(node, ()):
                if neighbor not in distances:
                    distances[neighbor] = distances[node] + 1
                    todo.append(neighbor)
    return distances


def _priority(path):
    # 以最弱的一跳为准，再比较候选数量、长度和其余边的可靠性。扩展路径不会提高优先级。
    ranks = [_RANK[s.source] for s in path.steps]
    scores = [s.candidate_score for s in path.steps if s.candidate_score is not None]
    return (max(ranks, default=-1), len(scores), len(ranks), sum(ranks), -sum(scores), path.tables)


def find_paths(data: dict, source: str, target: str, *, max_hops: int = MAX_HOPS,
               include_candidates: bool = False) -> PathReport:
    """按可靠性优先枚举无环路径，逆向浏览不交换源/目标键或改变外连接方向。"""
    if type(max_hops) is not int or not 1 <= max_hops <= MAX_HOPS or type(include_candidates) is not bool:
        raise ValueError("无效的路径分析范围")
    by_id, catalog = _catalog(data)
    if (not isinstance(source, str) or not isinstance(target, str) or source == target
            or source not in catalog or target not in catalog):
        raise GraphConflict("路径端点不属于本库或无法唯一定位")
    graph, ambiguous, limited = _graph(data, by_id, catalog, include_candidates)
    distances = _distances(graph, target, max_hops)
    initial = Path((source,), ())
    queue = [(_priority(initial), initial)] if source in distances else []
    found, scanned, stopped = [], 0, False
    while queue and len(found) <= MAX_PATHS:
        _, path = heapq.heappop(queue)
        node = path.tables[-1]
        if node == target:
            found.append(path)
            continue
        if stopped:
            continue
        for neighbor, edge in graph[node]:
            if scanned >= MAX_EXPANSIONS:
                # 不再扩展，只取出已入队的完整路径。堆大小也受总扫描步数限制。
                stopped = True
                break
            scanned += 1
            if neighbor in path.tables or len(path.tables) + distances.get(neighbor, max_hops) > max_hops:
                continue
            candidate = Path((*path.tables, neighbor), (*path.steps, edge))
            heapq.heappush(queue, (_priority(candidate), candidate))

    return PathReport(source, target, max_hops, include_candidates, tuple(found[:MAX_PATHS]),
                      len(found) > MAX_PATHS, stopped, limited, ambiguous)


def export_report(report: PathReport) -> bytes:
    """仅导出受限名称、固定来源和连接方向。没有节点 ID、说明、SQL、连接参数。"""
    payload = asdict(report)
    payload.update(format="text2sql_join_paths", version=1, read_only=True,
                   candidate_usage="preview_only")
    for path, row in zip(report.paths, payload["paths"]):
        row.update(preview_only=path.preview_only, weakest_source=path.weakest_source)
        for index, step in enumerate(row["steps"]):
            step["traversed_reverse"] = step["from_table"] != path.tables[index]
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
