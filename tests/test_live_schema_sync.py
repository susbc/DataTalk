"""临时 SQLite 与模拟图谱事务，覆盖同步预览、复核、回滚和恢复。"""
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.live_db import metadata_builder as builder
from core.live_db.manager import LiveDbError


def _sql(cfg, sql):
    with sqlite3.connect(cfg["database"]) as db:
        db.executescript(sql)


class Graph:
    """模拟原子提交，失败时丢弃事务内的中间写入。"""

    driver = True

    def __init__(self):
        self.db = []
        self.nodes = {}
        self.before_verify = None

    def execute_query(self, query, params, strict):
        assert strict
        return deepcopy(self.db if "ORDER BY uid" in query else list(self.nodes.values()))

    def execute_write_transaction(self, work):
        pending = deepcopy(self)
        stats = work(pending)
        self.db, self.nodes = pending.db, pending.nodes
        return stats

    def run(self, query, params):
        assert "DELETE" not in query
        if "ORDER BY uid" in query or "AS parents" in query:
            return SimpleNamespace(data=lambda: self.execute_query(query, params, True))
        if "CREATE (d:Database" in query:
            self.db = [dict(params, uid="db")]
            return Mock()
        if "schema_diff_summary" in query:
            self.db[0].update(name=params["name"], summary=params["summary"])
            if self.before_verify:
                self.before_verify(self)
            count = 1
        else:
            rows = params["rows"]
            count = len(rows)
            for row in rows:
                if "uid" in row:
                    item = next(n for n in self.nodes.values() if n["uid"] == row["uid"])
                else:
                    parent = row.get("table_name")
                    key = (parent, row["name"]) if parent else (row["name"],)
                    assert key not in self.nodes
                    item = self.nodes[key] = {
                        "uid": str(len(self.nodes)), "is_column": bool(parent),
                        "props": {"database_id": params["db"], "name": row["name"]},
                        "parents": [[self.nodes[parent,]["uid"] if parent else "db",
                                     params["db"], parent or self.db[0]["name"]]],
                        "kinds": ["HAS_COLUMN" if parent else "HAS_TABLE"], "edges": [],
                    }
                    if parent:
                        item["props"]["table_name"] = parent
                p = item["props"]
                p.update(schema_retired=row.get("retired", False), schema_owner=params["db"])
                p.update(row["props"])
                item["props"] = {k: v for k, v in p.items() if v is not None}
        return SimpleNamespace(single=lambda strict: {"count": count})


@pytest.fixture
def seeded(tmp_path):
    cfg = {"name": "订单", "id": "test", "dialect": "sqlite", "database": str(tmp_path / "db")}
    _sql(cfg, "CREATE TABLE orders(id INTEGER PRIMARY KEY, amount REAL, note TEXT); "
              "CREATE TABLE old(id INTEGER);")
    graph = Graph()
    plan = builder.preview_live_sync(graph, cfg)
    assert plan.added_tables == ("old", "orders")
    assert len(plan.added_columns) == 4 and not plan.can_retire
    builder.build_three_layer_graph(cfg, graph, expected_sync=plan)
    return cfg, graph


def test_incremental_add_update_keep_retire_and_restore(seeded):
    cfg, graph = seeded
    old = graph.nodes["old",]
    note = graph.nodes["orders", "note"]
    old["edges"] = note["edges"] = [{"uid": "link", "kind": "DEPENDS_ON"}]
    _sql(cfg, "DROP TABLE old; DROP TABLE orders; CREATE TABLE orders(id INTEGER PRIMARY KEY, "
              "amount INT, price REAL); CREATE TABLE customer(id INTEGER);")
    plan = builder.preview_live_sync(graph, cfg)
    assert plan.added_tables == ("customer",)
    assert plan.added_columns == (("customer", "id"), ("orders", "price"))
    assert plan.updated_columns == (("orders", "amount"),)
    assert plan.changes[0].field == "类型"
    assert plan.missing_tables == ("old",) and plan.lineage_count == 1
    assert plan.missing_columns == (("old", "id"), ("orders", "note"))
    assert plan.can_retire
    result = builder.build_three_layer_graph(cfg, graph, expected_sync=plan)
    assert result["retired"] == 0 and graph.nodes["old",] == old
    plan = builder.preview_live_sync(graph, cfg)
    assert not plan.updated_columns and not plan.added_tables
    result = builder.build_three_layer_graph(cfg, graph, expected_sync=plan, retire_missing=True)
    assert result["retired"] == 3 and "退役 3 项" in graph.db[0]["summary"]
    assert graph.nodes["orders", "note"]["props"]["schema_retired"]
    assert graph.nodes["old",]["edges"] == old["edges"]
    assert not builder.preview_live_sync(graph, cfg).missing_columns
    _sql(cfg, "CREATE TABLE old(id INTEGER); ALTER TABLE orders ADD COLUMN note TEXT;")
    plan = builder.preview_live_sync(graph, cfg)
    assert plan.updated_tables == ("old",) and not plan.added_tables
    assert all(c.field == "已退役" for c in plan.changes)
    builder.build_three_layer_graph(cfg, graph, expected_sync=plan)
    assert graph.nodes["old",] == old and graph.nodes["orders", "note"] == note


@pytest.mark.parametrize("change", ["schema", "graph", "edge", "commit", "wrong_name"])
def test_source_and_graph_drift_rollback_even_when_counts_match(seeded, change):
    cfg, graph = seeded
    _sql(cfg, "DROP TABLE old;")
    plan = builder.preview_live_sync(graph, cfg)
    if change == "schema":
        _sql(cfg, "ALTER TABLE orders RENAME COLUMN note TO tag;")
    elif change == "graph":
        graph.nodes["orders", "amount"]["props"]["data_type"] = "INT"
    elif change == "edge":
        graph.nodes["old",]["edges"].append({"uid": "edge", "kind": "READS"})
    elif change == "commit":
        graph.before_verify = lambda _: _sql(cfg, "ALTER TABLE orders ADD COLUMN more INT;")
    elif change == "wrong_name":
        graph.before_verify = lambda g: g.nodes["orders", "note"]["props"].update(name="tag")
    before = deepcopy(graph.nodes)
    with pytest.raises(LiveDbError):
        builder.build_three_layer_graph(cfg, graph, expected_sync=plan, retire_missing=True)
    assert graph.nodes == before


@pytest.mark.parametrize("incomplete", ["empty", "partial", "error"])
def test_retirement_requires_complete_reflection_and_preview(seeded, monkeypatch, incomplete):
    cfg, graph = seeded
    _sql(cfg, "DROP TABLE old;")
    with pytest.raises(LiveDbError):
        builder.build_three_layer_graph(cfg, graph, retire_missing=True)
    result = builder.extract_metadata(cfg)
    if incomplete == "empty":
        result.tables.clear()
    elif incomplete == "partial":
        result.tables[0].columns.clear()
    elif incomplete == "error":
        result.metadata["reflection_warnings"] = ["读取失败"]
    monkeypatch.setattr(builder, "extract_metadata", lambda _: result)
    plan = builder.preview_live_sync(graph, cfg)
    assert plan.warnings and plan.missing_tables and not plan.can_retire
    with pytest.raises(LiveDbError):
        builder.build_three_layer_graph(cfg, graph, expected_sync=plan, retire_missing=True)
    assert not graph.nodes["old",]["props"]["schema_retired"]


def test_unowned_lineage_survives_and_shared_nodes_block_sync(seeded):
    cfg, graph = seeded
    _sql(cfg, "DROP TABLE old;")
    manual = graph.nodes["old",]
    manual["kinds"] = ["CONTAINS"]
    manual["props"].pop("schema_owner")
    plan = builder.preview_live_sync(graph, cfg)
    assert not plan.missing_tables and not plan.missing_columns
    builder.build_three_layer_graph(cfg, graph, expected_sync=plan)
    assert graph.nodes["old",] == manual
    graph.nodes["orders",]["parents"].append(["other", "other", "other"])
    with pytest.raises(LiveDbError, match="归属"):
        builder.preview_live_sync(graph, cfg)


@pytest.mark.parametrize("from_col,to_col,drop_left,drop_right,expected", [
    ("note", "id", True, False, 1),
    ("id", "note", False, True, 1),
    ("id", "note", True, False, 0),
    ("note", "id", False, True, 0),
    ("note", "note", True, True, 1),
])
def test_missing_column_affects_connects_on_the_correct_side(
    seeded, from_col, to_col, drop_left, drop_right, expected,
):
    cfg, graph = seeded
    _sql(cfg, "ALTER TABLE old ADD COLUMN note TEXT;")
    builder.build_three_layer_graph(cfg, graph, expected_sync=builder.preview_live_sync(graph, cfg))
    left = graph.nodes["orders",]
    right = graph.nodes["old",]
    left["edges"] = right["edges"] = [{
        "uid": "join", "kind": "CONNECTS", "from_id": left["uid"], "to_id": right["uid"],
        "attrs": {"from_column": from_col, "to_column": to_col},
    }]
    if drop_left:
        _sql(cfg, "ALTER TABLE orders DROP COLUMN note;")
    if drop_right:
        _sql(cfg, "ALTER TABLE old DROP COLUMN note;")
    plan = builder.preview_live_sync(graph, cfg)
    assert not plan.missing_tables and plan.lineage_count == expected
    if expected:
        assert plan.affected_relations == ((f"orders.{from_col}", "CONNECTS", f"old.{to_col}"),)
    else:
        assert not plan.affected_relations
    builder.build_three_layer_graph(cfg, graph, expected_sync=plan, retire_missing=True)
    assert graph.nodes["orders",]["edges"] == left["edges"]


def test_missing_impact_deduplicates_edges_and_redacts_unknown_endpoints(seeded):
    cfg, graph = seeded
    left, right = graph.nodes["orders", "note"], graph.nodes["old", "id"]
    edge = {"kind": "REFERENCES", "uid": "private-id", "attrs": {"note": "private-note"},
            "from_id": left["uid"], "to_id": right["uid"]}
    left["edges"] = [edge, dict(edge, uid="private-two", kind="MAPPED_TO", to_id="private-peer")]
    right["edges"] = [edge]
    _sql(cfg, "ALTER TABLE orders DROP COLUMN note; DROP TABLE old;")
    plan = builder.preview_live_sync(graph, cfg)
    assert plan.lineage_count == 2
    assert plan.affected_relations == (
        ("orders.note", "MAPPED_TO", ""), ("orders.note", "REFERENCES", "old.id"),
    )


def test_incomplete_reflection_does_not_erase_existing_definitions(seeded, monkeypatch):
    cfg, graph = seeded
    _sql(cfg, "DROP TABLE old; ALTER TABLE orders ADD COLUMN price REAL;")
    graph.nodes["orders",]["props"]["description"] = "订单说明"
    graph.nodes["orders", "id"]["props"]["description"] = "主键说明"
    prior = deepcopy(graph.nodes)
    original = builder._metadata_inspector

    @contextmanager
    def incomplete(config):
        with original(config) as inspector:
            columns = inspector.get_columns
            inspector.get_pk_constraint = Mock(side_effect=PermissionError())
            inspector.get_table_comment = Mock(side_effect=PermissionError())
            inspector.get_columns = lambda *a, **kw: [dict(c, primary_key=False) for c in columns(*a, **kw)]
            yield inspector

    monkeypatch.setattr(builder, "_metadata_inspector", incomplete)
    plan = builder.preview_live_sync(graph, cfg)
    assert not plan.can_retire and plan.warnings
    assert not plan.updated_tables and not plan.updated_columns
    assert plan.added_columns == (("orders", "price"),)
    builder.build_three_layer_graph(cfg, graph, expected_sync=plan)
    assert ("orders", "price") in graph.nodes
    assert all(graph.nodes[k] == row for k, row in prior.items())


def test_unavailable_comments_are_kept_when_other_properties_change(seeded):
    cfg, graph = seeded
    graph.nodes["orders",]["props"]["description"] = "订单说明"
    graph.nodes["orders", "note"]["props"]["description"] = "客户备注"
    graph.nodes["orders", "note"]["props"]["data_type"] = "VARCHAR"
    plan = builder.preview_live_sync(graph, cfg)
    assert not plan.warnings
    assert [change.field for change in plan.changes] == ["类型"]
    builder.build_three_layer_graph(cfg, graph, expected_sync=plan)
    assert graph.nodes["orders",]["props"]["description"] == "订单说明"
    assert graph.nodes["orders", "note"]["props"]["description"] == "客户备注"


def test_legacy_reflected_nodes_can_be_retired_but_concurrent_ownership_change_blocks_commit(seeded):
    cfg, graph = seeded
    for node in graph.nodes.values():
        node["props"].pop("schema_owner")
        node["props"].pop("schema_retired")
        node["props"]["updated_at"] = "prior"
    _sql(cfg, "DROP TABLE old;")
    plan = builder.preview_live_sync(graph, cfg)
    assert plan.can_retire and plan.missing_tables == ("old",)
    graph.nodes["old",]["props"]["schema_owner"] = "another"
    with pytest.raises(LiveDbError):
        builder.build_three_layer_graph(cfg, graph, expected_sync=plan, retire_missing=True)
    assert "schema_retired" not in graph.nodes["old",]["props"]
