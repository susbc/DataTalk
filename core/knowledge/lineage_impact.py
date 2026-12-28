"""只使用单库详情中的表或字段做有界广度优先遍历，不补查库外端点。"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field

from core.knowledge.details import belongs_to, valid_database_id
from core.knowledge.graph_scope import GraphConflict

MAX_HOPS = 5
MAX_NODES = 24
MAX_EDGES = 40
MAX_SCAN_NODES = 10_000
MAX_SCAN_EDGES = 20_000


@dataclass(frozen=True)
class Hit:
    name: str
    inactive: bool
    # 图中序号从 0 开始。无论检索方向如何，路径和边始终按数据流向排列。
    path: tuple[int, ...]
    path_inactive: bool


@dataclass
class Impact:
    hits: list[Hit] = field(default_factory=list)
    edges: list[tuple[int, int, bool]] = field(default_factory=list)
    excluded_inactive: bool = False
    depth_limited: bool = False
    size_limited: bool = False


def _objects(data: dict, columns: bool) -> dict:
    db = data["database_id"]
    if not valid_database_id(db):
        raise GraphConflict("无效的知识库 ID")
    if (len(data["tables"]) > MAX_SCAN_NODES
            or (columns and sum(len(t["columns"]) for t in data["tables"]) > MAX_SCAN_NODES)):
        raise OverflowError
    objects = {}
    for table in data["tables"]:
        if not belongs_to(table, db):
            continue
        for obj in (table["columns"] if columns else [table]):
            if not belongs_to(obj, db) or (columns and obj.get("table_name") not in (None, table["name"])):
                continue
            uid = obj["uid"]
            if (not isinstance(uid, str) or not uid or uid in objects
                    or not isinstance(obj.get("name"), str) or not obj["name"].strip()):
                raise GraphConflict("血缘端点的标识缺失或重复")
            name = f"{table['name']}.{obj['name']}" if columns else obj["name"]
            objects[uid] = (name, obj["inactive"] or table["inactive"], obj["links"])
    return objects


def analyze(data: dict, root: str, *, columns: bool, upstream: bool, hops: int,
            include_inactive: bool = False) -> Impact:
    """每个可达对象保留一条最短路径，图中保留同长的分支，避免枚举指数级路径。"""
    if type(hops) is not int or not 1 <= hops <= MAX_HOPS:
        raise ValueError("血缘跳数超出范围")
    objects = _objects(data, columns)
    if root not in objects:
        raise GraphConflict("起点不属于当前库或类型不符")
    adjacent = defaultdict(dict)
    scanned = 0
    for uid, (_, _, links) in objects.items():
        scanned += len(links)
        if scanned > MAX_SCAN_EDGES:
            raise OverflowError
        for link in links:
            target = link["target"]
            if link["kind"] != "DERIVES_TO" or target not in objects:
                continue
            src, dst = (target, uid) if upstream else (uid, target)
            # 多个过程可重复声明同一血缘，有一条当前有效即可。
            adjacent[src][dst] = adjacent[src].get(dst, False) or link.get("is_current") is not False

    name, inactive, _ = objects[root]
    result = Impact([Hit(name, inactive, (0,), inactive)])
    if inactive and not include_inactive:
        result.excluded_inactive = True
        return result
    seen = {root: 0}
    queue = deque([root])
    while queue:
        uid = queue.popleft()
        index = seen[uid]
        parent = result.hits[index]
        for peer in sorted(adjacent[uid], key=lambda k: (objects[k][0], k)):
            name, inactive, _ = objects[peer]
            invalid_link = inactive or not adjacent[uid][peer]
            if invalid_link and not include_inactive:
                result.excluded_inactive = True
                continue
            if peer in seen and len(result.hits[seen[peer]].path) <= len(parent.path):
                continue  # 自环、回边及通向同一节点的更长路径
            if len(parent.path) > hops:
                result.depth_limited = True
                continue
            if len(result.edges) >= MAX_EDGES or (peer not in seen and len(seen) >= MAX_NODES):
                result.size_limited = True
                return result
            peer_index = seen.get(peer, len(seen))
            path = (peer_index,) + parent.path if upstream else parent.path + (peer_index,)
            hit = Hit(name, inactive, path, parent.path_inactive or invalid_link)
            if peer not in seen:
                seen[peer] = peer_index
                queue.append(peer)
                result.hits.append(hit)
            elif not hit.path_inactive and result.hits[peer_index].path_inactive:
                # 同跳数优先采用在用路径。BFS 保证本层所有父节点先于子节点处理。
                result.hits[peer_index] = hit
            src, dst = (peer_index, index) if upstream else (index, peer_index)
            result.edges.append((src, dst, parent.inactive or invalid_link))
    return result
