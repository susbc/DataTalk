"""Neo4j 逻辑备份。保留属性类型、多标签、平行边及孤立节点，只向空图库恢复。"""
from __future__ import annotations

import base64
import hashlib
import json
import math
from collections import Counter, defaultdict
from datetime import datetime, timezone

import pytz
from neo4j.spatial import CartesianPoint, WGS84Point
from neo4j.time import Date, DateTime, Duration, Time

from .graph_scope import GraphConflict

FORMAT = "datatalk_graph_backup"
_VERSION = 1
_READ = """
    MATCH (n)
    OPTIONAL MATCH (n)-[r]->(m)
    RETURN elementId(n) AS uid, labels(n) AS labels, properties(n) AS props,
           collect(CASE WHEN r IS NULL THEN null ELSE {
               target: elementId(m), kind: type(r), props: properties(r)
           } END) AS outgoing
    ORDER BY uid
"""
GRAPH_COUNTS = """
    MATCH (n) WITH count(n) AS nodes
    OPTIONAL MATCH ()-[r]->()
    RETURN nodes, count(r) AS relationships
"""


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("JSON 包含重复字段")
    return result


def parse_json(content: str):
    """所有文件入口拒绝同一对象中的重名字段。"""
    doc = json.loads(content.removeprefix("\ufeff"), object_pairs_hook=_unique_keys)
    # Python 默认接受 Infinity、NaN、溢出为 inf 的数值和孤立代理字符。
    _json(doc)
    return doc


def _json(data) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
                      allow_nan=False).encode("utf-8")


def _limit(payload: bytes, max_bytes: int) -> bytes:
    if len(payload) > max_bytes:
        raise GraphConflict(f"文件共 {len(payload)} 字节，超过上传限制 {max_bytes} 字节。请先调整 UPLOAD_MAX_BYTES。")
    return payload


def metadata_bytes(client, data: dict, max_bytes: int) -> bytes:
    """界面只下载 v2 权威字段，不重复写入旧版兼容数组。"""
    doc = {k: data[k] for k in ("format", "version", "exported_at", "nodes", "edges") if k in data}
    if not doc or not client.validate_knowledge_graph_json(doc)["valid"]:
        raise GraphConflict("图谱读取或校验失败，未生成导出文件。请核对连接、节点归属和导入限制。")
    try:
        return _limit(_json(doc), max_bytes)
    except GraphConflict:
        raise
    except (TypeError, ValueError, OverflowError):
        raise GraphConflict("元数据包含 JSON 无法表示的属性，请使用完整备份。") from None


def _encode(value):
    if type(value) is float and not math.isfinite(value):
        return {"type": "float", "value": str(value)}
    if type(value) in (bool, int, float, str):
        return value
    if isinstance(value, list):
        return [_encode(v) for v in value]
    if isinstance(value, (bytearray, bytes)):
        return {"type": "bytes", "value": base64.b64encode(value).decode("ascii")}
    if isinstance(value, (CartesianPoint, WGS84Point, Duration)):
        return {"type": type(value).__name__, "value": list(value)}
    if isinstance(value, (DateTime, Date, Time)):
        data = {"type": type(value).__name__, "value": value.iso_format()}
        zone = getattr(getattr(value, "tzinfo", None), "zone", None)
        if zone and isinstance(value, DateTime):
            data["zone"] = zone
        return data
    raise GraphConflict("存在无法无损备份的属性类型。")


def _decode(value):
    if type(value) in (bool, str):
        return value
    if type(value) is int and -(2**63) <= value < 2**63:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if isinstance(value, list) and not any(isinstance(v, list) for v in value):
        return [_decode(v) for v in value]
    if isinstance(value, dict):
        kind, raw = value["type"], value["value"]
        if kind == "float" and raw in ("inf", "-inf", "nan"):
            result = float(raw)
        elif kind == "bytes":
            result = bytearray(base64.b64decode(raw, validate=True))
        elif kind in ("CartesianPoint", "WGS84Point"):
            result = (CartesianPoint if kind == "CartesianPoint" else WGS84Point)(raw)
        elif kind == "Duration":
            months, days, seconds, nanos = raw
            result = Duration(months=months, days=days, seconds=seconds, nanoseconds=nanos)
        else:
            result = {"Date": Date, "DateTime": DateTime, "Time": Time}[kind].from_iso_format(raw)
            if "zone" in value:
                result = result.as_timezone(pytz.timezone(value["zone"]))
        # Python 认为 True == 1 == 1.0，但备份必须保持属性类型。
        if _json(_encode(result)) == _json(value):
            return result
    raise ValueError("无效的备份属性")


def _identifier(name: str) -> str:
    # 仅标签和关系类型进入查询文本，其余输入全部用参数。
    if not isinstance(name, str) or not name.isidentifier() or len(name) > 255:
        raise GraphConflict("备份中的标签或关系类型不受支持。")
    return f"`{name}`"


def _read_graph(runner, client, *, restored_ids=None):
    # 内部 elementId 仅在本次读取/写入事务内解析，不进入文件。
    counts = runner.run(GRAPH_COUNTS).single(strict=True)
    if counts["nodes"] > client.graph_max_nodes or counts["relationships"] > client.graph_max_edges:
        raise GraphConflict("图谱超过 GRAPH_MAX_NODES 或 GRAPH_MAX_EDGES 限制。")
    nodes, outgoing, ids = [], [], {}
    for row in runner.run(_READ):
        uid = row["uid"]
        idx = restored_ids[uid] if restored_ids is not None else len(nodes)
        ids[uid] = idx
        nodes.append({"id": idx, "labels": sorted(row["labels"]),
                      "props": {k: _encode(v) for k, v in row["props"].items()}})
        outgoing.extend((idx, edge) for edge in row["outgoing"])
    if (len(ids) != len(nodes) or len(nodes) != counts["nodes"]
            or len(outgoing) != counts["relationships"]):
        raise GraphConflict("读取期间图谱已变化，请重试。")
    edges = [{"start": start, "end": ids[edge["target"]], "type": edge["kind"],
              "props": {k: _encode(v) for k, v in edge["props"].items()}}
             for start, edge in outgoing]
    return {"nodes": sorted(nodes, key=lambda n: n["id"]), "edges": sorted(edges, key=_json)}


def _validate(client, doc: dict) -> dict:
    if (not isinstance(doc, dict) or doc.get("format") != FORMAT
            or type(doc.get("version")) is not int or doc["version"] != _VERSION):
        raise GraphConflict("请选择 DataTalk 完整备份文件。")
    try:
        nodes, edges = doc["nodes"], doc["edges"]
        if not isinstance(nodes, list) or not nodes or not isinstance(edges, list):
            raise GraphConflict("备份没有节点或缺少关系列表。")
        errors = client._payload_limit_errors(doc)
        if errors:
            raise GraphConflict(errors[0])
        graph = {"nodes": nodes, "edges": edges}
        if hashlib.sha256(_json(graph)).hexdigest() != doc["sha256"]:
            raise GraphConflict("备份校验失败，文件可能已变更。")
        for i, node in enumerate(nodes):
            labels = node["labels"]
            if (set(node) != {"id", "labels", "props"} or type(node["id"]) is not int
                    or node["id"] != i or not isinstance(labels, list)
                    or sorted(set(labels)) != labels):
                raise ValueError
            for label in labels:
                _identifier(label)
        for edge in edges:
            if set(edge) != {"start", "end", "type", "props"}:
                raise ValueError
            _identifier(edge["type"])
            if any(type(edge[k]) is not int or not 0 <= edge[k] < len(nodes) for k in ("start", "end")):
                raise GraphConflict("备份中的关系端点不存在。")
        for row in nodes + edges:
            if not isinstance(row["props"], dict):
                raise ValueError
            for value in row["props"].values():
                _decode(value)
        return graph
    except GraphConflict:
        raise
    except Exception:
        raise GraphConflict("备份文件结构或属性无效，未执行恢复。") from None


def _read_stable(client) -> dict:
    """只读事务内复读。并发写入造成结果不稳定时，不能生成备份或判定一致。"""
    def read_stable(tx):
        graph = _read_graph(tx, client)
        if _json(graph) != _json(_read_graph(tx, client)):
            raise GraphConflict("读取期间图谱已变化，请暂停写入后重试。")
        return graph

    with client.driver.session(database=client.database) as session:
        return session.execute_read(read_stable)


def dump_graph(client, max_bytes: int) -> bytes:
    """读取全部节点和有向关系，复读时发现变化就拒绝生成混合版本。"""
    graph = _read_stable(client)
    doc = {"format": FORMAT, "version": _VERSION, "exported_at": datetime.now(timezone.utc).isoformat(),
           "sha256": hashlib.sha256(_json(graph)).hexdigest(), **graph}
    payload = _limit(_json(doc), max_bytes)
    _validate(client, doc)
    return payload


def _summary(graph: dict) -> dict:
    node_types, relationship_types = Counter(), Counter()
    connected = set()
    for node in graph["nodes"]:
        # 以完整标签组合分组，每个节点只计一次。标签不能包含分隔符。
        for label in node["labels"]:
            _identifier(label)
        node_types[":".join(node["labels"])] += 1
    for edge in graph["edges"]:
        _identifier(edge["type"])
        relationship_types[edge["type"]] += 1
        connected.update((edge["start"], edge["end"]))
    return {
        "nodes": len(graph["nodes"]), "relationships": len(graph["edges"]),
        "isolated_nodes": len(graph["nodes"]) - len(connected),
        "node_types": dict(node_types), "relationship_types": dict(relationship_types),
    }


def preview_restore(client, doc: dict) -> dict:
    """只验证文件和汇总标签、关系类别，不访问图库。"""
    return {**_summary(_validate(client, doc)), "sha256": doc["sha256"]}


def _refine(colors, edges, groups):
    """按出入方向、边类型及属性、邻居分组细分节点。两张图共享分组编号。"""
    neighbors = [[] for _ in colors]
    for start, end, kind in edges:
        neighbors[start].append(("out", kind, colors[end], start == end))
        neighbors[end].append(("in", kind, colors[start], start == end))
    return [
        groups.setdefault((color, tuple(sorted(links))), len(groups))
        for color, links in zip(colors, neighbors)
    ]


def _compare_content(left, right) -> tuple[str, str]:
    """节点和边属性按带类型的 JSON 字节比较，内部编号只用于图内寻址。"""
    nodes, kinds = {}, {}

    def encode(graph):
        colors = []
        for node in graph["nodes"]:
            key = _json([node["labels"], node["props"]])
            colors.append(nodes.setdefault(key, len(nodes)))
        edges = []
        for edge in graph["edges"]:
            key = _json([edge["type"], edge["props"]])
            edges.append((edge["start"], edge["end"], kinds.setdefault(key, len(kinds))))
        return colors, edges

    a, edges_a = encode(left)
    b, edges_b = encode(right)
    if Counter(a) != Counter(b):
        return "different", "node_properties"
    if Counter(k for _, _, k in edges_a) != Counter(k for _, _, k in edges_b):
        return "different", "edge_properties"
    expected = Counter(edges_b)
    # 颜色分布相同只是必要条件。只有找到完整双射且所有有向边（含重复次数）
    # 逐一对应才能确认相等。限制细分轮数，避免大型对称图触发无界搜索。
    for _ in range(16):
        pairs = dict(zip(sorted(range(len(a)), key=a.__getitem__),
                         sorted(range(len(b)), key=b.__getitem__)))
        if Counter((pairs[s], pairs[t], k) for s, t, k in edges_a) == expected:
            return "equal", "verified"
        previous = len(set(a))
        if previous == len(a):
            return "different", "topology"
        groups = {}
        a, b = _refine(a, edges_a, groups), _refine(b, edges_b, groups)
        if Counter(a) != Counter(b):
            return "different", "topology"
        if len(groups) == previous:
            break
    return "unknown", "ambiguous"


def compare_graph(client, doc: dict) -> dict:
    """按需比对完整备份，仅返回类型统计和结论，不将属性、SQL 或内部 ID 交给界面。"""
    left = _validate(client, doc)
    right = _read_stable(client)
    source, current = _summary(left), _summary(right)
    if source != current:
        status, reason = "different", "counts"
    else:
        status, reason = _compare_content(left, right)
    return {"status": status, "reason": reason, "backup": source, "current": current}


def restore_graph(client, doc: dict, *, expected: dict) -> dict:
    """仅向空图库创建。提交前复读，逐项核验类型、属性、边方向与重复次数。"""
    preview = preview_restore(client, doc)
    if preview != expected:
        raise GraphConflict("备份文件已变化，请重新确认。")
    # 文件摘要验证原始顺序。存储层不保留关系顺序，核对时统一排序。
    expected_bytes = _json({"nodes": doc["nodes"], "edges": sorted(doc["edges"], key=_json)})

    def apply(tx):
        # 客户端连接时已建立 Database.database_id 唯一约束。临时占位串行化多个
        # 恢复事务，避免两个窗口同时看到空库，写入不受唯一约束的孤立节点。
        guard = tx.run("""
            CREATE (gate:Database {database_id: 'datatalk:restore:guard:v1'})
            RETURN elementId(gate) AS uid
        """).single(strict=True)["uid"]
        if tx.run("MATCH (n) WHERE elementId(n) <> $guard RETURN 1 LIMIT 1", guard=guard).peek() is not None:
            raise GraphConflict("恢复目标必须是空图库。请使用独立的空 Neo4j 数据库。")
        groups = defaultdict(list)
        for node in doc["nodes"]:
            labels = "".join(":" + _identifier(label) for label in node["labels"])
            groups[labels].append({"id": node["id"], "props": {k: _decode(v) for k, v in node["props"].items()}})
        ids = {}
        for labels, rows in groups.items():
            result = tx.run(f"""
                UNWIND $rows AS row CREATE (n{labels}) SET n = row.props
                RETURN row.id AS idx, elementId(n) AS uid
            """, rows=rows)
            ids.update((r["idx"], r["uid"]) for r in result)
        groups.clear()
        for edge in doc["edges"]:
            groups[_identifier(edge["type"])].append({
                "start": ids[edge["start"]], "end": ids[edge["end"]],
                "props": {k: _decode(v) for k, v in edge["props"].items()},
            })
        for kind, rows in groups.items():
            tx.run(f"""
                UNWIND $rows AS row
                MATCH (a) WHERE elementId(a) = row.start
                MATCH (b) WHERE elementId(b) = row.end
                CREATE (a)-[r:{kind}]->(b) SET r = row.props
            """, rows=rows).consume()
        tx.run("MATCH (gate:Database) WHERE elementId(gate) = $guard DELETE gate", guard=guard).consume()
        actual = _read_graph(tx, client, restored_ids={v: k for k, v in ids.items()})
        if _json(actual) != expected_bytes:
            raise GraphConflict("恢复后图谱不一致，已回滚。")
        return preview

    return client.execute_write_transaction(apply)
