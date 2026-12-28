"""逻辑备份使用模拟事务，不依赖生产 Neo4j。"""
from copy import deepcopy
from unittest.mock import Mock

import pytest
import pytz
from neo4j.spatial import CartesianPoint, WGS84Point
from neo4j.time import Date, DateTime, Duration, Time

from app.pages.knowledge_management import get_knowledge_graph_template
from core.knowledge import backup
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.neo4j_client import Neo4jClient


class _Tx:
    """恢复时分配不同的 Neo4j 内部 ID；核对不能依赖备份时的 ID。"""

    def __init__(self):
        self.rows = {}
        self.lose_edges = False

    def run(self, query, **kwargs):
        result = Mock()
        if query == backup.GRAPH_COUNTS:
            result.single.return_value = {
                "nodes": len(self.rows),
                "relationships": sum(len(n["outgoing"]) for n in self.rows.values()),
            }
        elif query == backup._READ:
            return list(reversed(list(self.rows.values())))
        elif "CREATE (gate:Database" in query:
            result.single.return_value = {"uid": "gate"}
        elif "DELETE gate" in query:
            assert kwargs["guard"] == "gate"
        elif query == "MATCH (n) WHERE elementId(n) <> $guard RETURN 1 LIMIT 1":
            result.peek.return_value = next(iter(self.rows.values()), None)
        elif "CREATE (n" in query:
            created = []
            for row in kwargs["rows"]:
                uid = f'new-{row["id"]}'
                labels = query.split("CREATE (n")[1].split(")")[0].split(":")[1:]
                self.rows[uid] = {"uid": uid, "labels": [s.strip("`") for s in labels],
                                  "props": row["props"], "outgoing": []}
                created.append({"idx": row["id"], "uid": uid})
            return created
        elif "CREATE (a)-[r:" in query:
            if not self.lose_edges:
                for row in kwargs["rows"]:
                    self.rows[row["start"]]["outgoing"].append({
                        "target": row["end"], "kind": query.split("`")[1], "props": row["props"]
                    })
        else:
            raise AssertionError(query)
        return result


def _sample():
    source = _Tx()
    source.rows = {
        "a": {"uid": "a", "labels": ["Task", "Process"], "props": {
            "id": "process", "when": DateTime(2026, 1, 1, nanosecond=123, tzinfo=pytz.utc),
            "bytes": bytearray([1, 2]), "names": ["a", "b"], "enabled": True,
        }, "outgoing": [
            {"kind": "READS", "target": "b", "props": {"weight": 2}},
            {"kind": "READS", "target": "b", "props": {"weight": 1}},
            {"kind": "SELF", "target": "a", "props": {}},
        ]},
        "b": {"uid": "b", "labels": ["Table"], "props": {"id": "table"}, "outgoing": []},
        "c": {"uid": "c", "labels": [], "props": {}, "outgoing": []},
    }
    client = Neo4jClient("", "", "")
    client.driver = Mock()
    client.driver.session.return_value.__enter__ = Mock(return_value=Mock(
        execute_read=lambda work: work(source)))
    client.driver.session.return_value.__exit__ = Mock(return_value=False)
    return client


def _document():
    client = _sample()
    return client, backup.parse_json(backup.dump_graph(client, 1_000_000).decode())


def test_backup_roundtrip_verifies_properties_direction_parallel_edges_and_orphans():
    client, doc = _document()
    target = _Tx()
    client.execute_write_transaction = lambda work: work(target)
    preview = backup.preview_restore(client, doc)
    assert (preview["nodes"], preview["relationships"]) == (3, 3)
    assert backup.restore_graph(client, doc, expected=preview) == preview
    with pytest.raises(GraphConflict, match="空图库"):
        backup.restore_graph(client, doc, expected=preview)


def test_reordered_relationships_restore_and_compare_by_content():
    import hashlib

    client, doc = _document()
    doc["edges"].reverse()
    graph = {key: doc[key] for key in ("nodes", "edges")}
    doc["sha256"] = hashlib.sha256(backup._json(graph)).hexdigest()
    target = _Tx()
    client.execute_write_transaction = lambda work: work(target)
    preview = backup.preview_restore(client, doc)
    assert backup.restore_graph(client, doc, expected=preview) == preview
    client.driver.session.return_value.__enter__ = Mock(return_value=Mock(
        execute_read=lambda work: work(target)))
    assert backup.compare_graph(client, doc)["status"] == "equal"


def test_missing_edges_detected_before_commit():
    client, doc = _document()
    target = _Tx()
    target.lose_edges = True
    client.execute_write_transaction = lambda work: work(target)
    with pytest.raises(GraphConflict, match="回滚"):
        backup.restore_graph(client, doc, expected=backup.preview_restore(client, doc))


@pytest.mark.parametrize("value", [
    Time(1, 2, 3, 400), Date(2026, 2, 28), Duration(nanoseconds=123),
    CartesianPoint((1, 2, 3)), WGS84Point((3, 2)), [1, 2], False, -42, "中文",
])
def test_preserves_property_types(value):
    restored = backup._decode(backup._encode(value))
    assert type(restored) is type(value) and value == restored


@pytest.mark.parametrize("change", ["changed", "target", "type", "label", "duplicate_id", "bool_id"])
def test_rejects_invalid_documents_before_write(change):
    import hashlib
    client, doc = _document()
    client.execute_write_transaction = Mock()
    preview = backup.preview_restore(client, doc)
    if change == "changed":
        doc["nodes"][0]["props"]["id"] = 4
    elif change == "target":
        doc["edges"][0]["end"] = 10
    elif change == "type":
        doc["edges"][0]["type"] = "a` b"
    elif change == "label":
        doc["nodes"][0]["labels"] = ["x y"]
    elif change == "duplicate_id":
        doc["nodes"][1]["id"] = 0
    else:
        doc["nodes"][0]["id"] = False
    if change != "changed":
        graph = {k: doc[k] for k in ("nodes", "edges")}
        doc["sha256"] = hashlib.sha256(backup._json(graph)).hexdigest()
    with pytest.raises(GraphConflict):
        backup.restore_graph(client, doc, expected=preview)
    client.execute_write_transaction.assert_not_called()


def test_size_limit_and_metadata_mirror_handling():
    client = _sample()
    with pytest.raises(GraphConflict, match="上传限制"):
        backup.dump_graph(client, 50)
    template = get_knowledge_graph_template()
    mirror = {**deepcopy(template), "tables": [{"description": "字" * 10000}]}
    clean = backup.metadata_bytes(client, template, 5000)
    assert backup.metadata_bytes(client, mirror, len(clean)) == clean
    with pytest.raises(GraphConflict, match="上传限制"):
        backup.metadata_bytes(client, template, len(clean) - 1)
    with pytest.raises(ValueError, match="重复"):
        backup.parse_json('{"nodes":[],"nodes":[]}')


def test_restore_requires_previously_reviewed_digest():
    client, doc = _document()
    client.execute_write_transaction = Mock()
    with pytest.raises(GraphConflict, match="重新确认"):
        backup.restore_graph(client, doc, expected={})
    client.execute_write_transaction.assert_not_called()

@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e999", r'"\ud800"'])
def test_blocks_unportable_plain_json_numbers_and_strings(value):
    with pytest.raises(ValueError):
        backup.parse_json('{"value":' + value + '}')
