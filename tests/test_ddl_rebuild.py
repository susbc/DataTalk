from unittest.mock import Mock
from types import SimpleNamespace

import pytest

from core.graph_builder.ddl_targets import bind_ddl, plan_ddl
from core.graph_builder.main import GraphBuilderPipeline
from core.knowledge.graph_scope import GraphConflict


def _ddl(tmp_path):
    path = tmp_path / "ddl.sql"
    path.write_text("CREATE TABLE users (id INT PRIMARY KEY); CREATE TABLE orders (user_id INT);")
    return GraphBuilderPipeline().extract_from_files(str(path), "sales")


def _graph(*rows, nodes=None):
    def query(statement, params, **kwargs):
        if "names" in params:
            return list(rows)
        assert "ddl_targets" in params
        return nodes or []

    return Mock(execute_query=Mock(side_effect=query))


def _existing(key=1, **overrides):
    return dict({"uid": "db", "name": "sales", "database_id": key, "dialect": "mysql", "digest": None,
                 "managed": False}, **overrides)


def _edge(uid, kind, start, end, peer, **props):
    return dict(uid=uid, kind=kind, start=start, end=end, peer=[peer], props=props)


def _nodes(schema, db_id=1):
    rows = []
    for table in schema.tables:
        table_row = {
            "database": "sales", "uid": table.name, "labels": ["Table"],
            "props": {**table.model_dump(exclude={"columns", "properties"}), "database_id": db_id},
            "edges": [_edge("d-" + table.name, "HAS_TABLE", "db", table.name, "Database")],
        }
        rows.append(table_row)
        for column in table.columns:
            uid = table.name + "." + column.name
            edge = _edge("c-" + uid, "HAS_COLUMN", table.name, uid, "Table")
            table_row["edges"].append({**edge, "peer": ["Column"]})
            rows.append({
                "database": "sales", "uid": uid, "labels": ["Column"],
                "props": {**column.model_dump(), "database_id": db_id, "table_name": table.name},
                "edges": [edge],
            })
    return rows


def test_new_ddl_avoids_id_reuse_and_can_rebuild_after_first_write(tmp_path):
    src = _ddl(tmp_path)
    g = _graph()
    first = bind_ddl(g, src, plan_ddl(g, src))
    second = bind_ddl(g, src, None)
    db = first.databases[0]
    assert db.id.startswith("ddl:") and db.id != second.databases[0].id
    assert all(t.database_id == db.id for t in first.tables)
    assert first.relationships[0].from_database_id == first.relationships[0].to_database_id == db.id
    g = _graph(_existing(db.id, digest=db.properties["ddl_digest"]), nodes=_nodes(first, db.id))
    assert not plan_ddl(g, src)[0].needs_confirmation
    assert bind_ddl(g, src, None).databases[0].id == db.id


def test_changed_ddl_requires_current_review_and_preserves_integer_zero(tmp_path):
    src = _ddl(tmp_path)
    g = _graph(_existing(0))
    plan = plan_ddl(g, src)
    assert plan[0].needs_confirmation
    with pytest.raises(GraphConflict):
        bind_ddl(g, src, None)
    assert bind_ddl(g, src, plan).tables[0].database_id == 0
    with pytest.raises(GraphConflict):
        bind_ddl(_graph(_existing(1)), src, plan)
    with pytest.raises(GraphConflict):
        bind_ddl(_graph(_existing(0, uid="replacement")), src, plan)
    src.tables[0].create_statement += " "
    with pytest.raises(GraphConflict):
        bind_ddl(g, src, plan)


@pytest.mark.parametrize("row", [_existing("livedb:old"), _existing("kb:sales"),
                                 _existing(managed=True), _existing(dialect="hive"),
                                 _existing(node_id="another"), _existing(source="git_semantic_model")])
def test_cannot_assign_unrelated_knowledge_base(tmp_path, row):
    with pytest.raises(GraphConflict):
        plan_ddl(_graph(row), _ddl(tmp_path))


def test_schema_diff_matches_the_writer_and_never_reveals_sql_defaults_or_external_nodes():
    previous = GraphBuilderPipeline().preview_ddl("""
        CREATE TABLE users (id INT PRIMARY KEY, old TEXT DEFAULT 'private-value');
        CREATE TABLE orders (user_id INT COMMENT 'private-comment', previous_id INT);
        CREATE TABLE retired (name TEXT);
    """, "sales").result
    incoming = GraphBuilderPipeline().preview_ddl("""
        CREATE TABLE users (id INT PRIMARY KEY, code INT);
        CREATE TABLE orders (user_id BIGINT NOT NULL DEFAULT 5, previous_id INT);
        CREATE TABLE fresh (name TEXT);
    """, "sales").result
    nodes = _nodes(previous)
    index = {n["uid"]: n for n in nodes}
    index["orders.user_id"]["props"].update(name_cn="private-title", default_value="private-default")
    index["orders"]["edges"].extend([
        _edge("join", "CONNECTS", "orders", "users", "Table", from_column="user_id",
              to_column="id", join_sql="private-sql"),
        _edge("other", "CONNECTS", "orders", "users", "Table", from_column="previous_id", to_column="id"),
        _edge("external", "READS", "private-process", "orders", "Process", source="private-service"),
    ])
    index["users"]["edges"].append(index["orders"]["edges"][-3])  # 同一边只展示一次
    index["users.old"]["edges"].append(
        _edge("lineage", "DERIVES_TO", "users.old", "private-column", "Column", expression="private-filter")
    )
    graph = _graph(_existing(attributes={"secret": "private-key"}), nodes=nodes)
    target, = plan_ddl(graph, incoming)
    diff = target.diff
    assert diff.added_tables == ("fresh",)
    assert diff.updated_tables == ("orders", "users")
    assert diff.retained_tables == ("retired",)
    assert diff.added_columns == (("fresh", "name"), ("users", "code"))
    assert diff.updated_columns == (("orders", "user_id"),)
    assert diff.retained_columns == (("retired", "name"), ("users", "old"))
    changes = {c.field: (c.before, c.after) for c in diff.changes if c.column}
    assert changes["类型"] == ("INT", "BIGINT")
    assert changes["可为空"] == ("是", "否")
    assert changes["默认值"] == ("已设置（原）", "已设置（新）")
    assert changes["中文名"] == changes["说明"] == ("已设置（原）", "无")
    assert "private-" not in repr((target, diff)) and "CREATE TABLE" not in repr(diff)
    assert len(diff.relations) == 4
    joins = {(("orders", "user_id"), ("users", "id"))}
    impacts = {(r.start, r.kind, r.end): r.impact(joins, {("orders", "users")}) for r in diff.relations}
    assert impacts[(("orders", "user_id"), "CONNECTS", ("users", "id"))] == "更新 JOIN 属性并重算权重"
    assert impacts[(("orders", "previous_id"), "CONNECTS", ("users", "id"))] == "仅重算权重"
    assert impacts[((), "READS", ("orders",))] == "保留"
    assert impacts[(("users", "old"), "DERIVES_TO", ())] == "保留"


def test_empty_targets_skip_node_reads_and_existing_targets_share_one_query():
    source = GraphBuilderPipeline().preview_ddl("""
        CREATE TABLE sales.orders (id INT);
        CREATE TABLE warehouse.events (id INT);
        CREATE TABLE finance.ledger (id INT);
    """).result
    empty = _graph()
    assert all(t.diff is None for t in plan_ddl(empty, source))
    empty.execute_query.assert_called_once()
    graph = _graph(_existing(0), _existing("ddl:a", uid="second", name="warehouse"))
    current, second, new = plan_ddl(graph, source)
    assert graph.execute_query.call_count == 2
    assert graph.execute_query.call_args.args[1]["ddl_targets"] == [
        {"name": "sales", "database_id": 0}, {"name": "warehouse", "database_id": "ddl:a"},
    ]
    assert current.diff.added_tables == ("orders",)
    assert second.diff.added_tables == ("events",)
    assert new.diff is None


@pytest.mark.parametrize("change", [
    "table", "column", "edge", "lineage", "new_edge", "removed_edge", "ownership_edge", "replacement",
])
def test_transaction_rechecks_node_content_and_relationships_before_writes(tmp_path, change):
    pipeline = GraphBuilderPipeline()
    pipeline.result = src = _ddl(tmp_path)
    nodes = _nodes(src)
    index = {n["uid"]: n for n in nodes}
    index["orders"]["edges"].append(
        _edge("join", "CONNECTS", "orders", "users", "Table", weight=0.5,
              from_column="user_id", to_column="id")
    )
    index["orders.user_id"]["edges"].append(
        _edge("lineage", "DERIVES_TO", "orders.user_id", "external", "Column", expression="secret")
    )
    db = _existing(digest=plan_ddl(_graph(), src)[0].digest)
    graph = _graph(db, nodes=nodes)
    review = plan_ddl(graph, src)
    assert not review[0].needs_confirmation
    if change == "table":
        index["users"]["props"]["description"] = "manual change"
    elif change == "column":
        index["users.id"]["props"]["is_primary_key"] = False
    elif change == "edge":
        index["orders"]["edges"][-1]["props"]["weight"] = 0.25
    elif change == "lineage":
        index["orders.user_id"]["edges"][-1]["props"]["expression"] = "changed"
    elif change == "new_edge":
        index["users"]["edges"].append(_edge("new", "WRITES", "p", "users", "Process"))
    elif change == "removed_edge":
        index["orders"]["edges"].pop()
    elif change == "ownership_edge":
        index["users"]["edges"][0]["props"]["note"] = "changed"
    else:
        index["users.id"]["uid"] = "replacement"
        index["users.id"]["edges"][0]["end"] = "replacement"
    renewed = plan_ddl(graph, src)
    assert renewed[0].revision != review[0].revision
    if change in ("table", "column"):
        assert renewed[0].needs_confirmation

    def run(query, params):
        if "names" in params:
            assert "SET d.name = d.name" in query
            return [SimpleNamespace(data=lambda: db)]
        assert "ddl_targets" in params, "发现并发更改后不得继续写入"
        assert "SET n.name = n.name" in query and "SET e.weight = e.weight" in query
        return [SimpleNamespace(data=lambda n=n: n) for n in nodes]

    graph.execute_write_transaction.side_effect = lambda work: work(SimpleNamespace(run=run))
    with pytest.raises(GraphConflict, match="重新核对"):
        pipeline.load(graph, reviewed_ddl=review, include_graph_stats=False)
    assert pipeline.loaded_database_id is None


def test_revision_is_independent_of_query_row_and_edge_order(tmp_path):
    source = _ddl(tmp_path)
    nodes = _nodes(source)
    graph = _graph(_existing(), nodes=nodes)
    review = plan_ddl(graph, source)
    nodes.reverse()
    for node in nodes:
        node["edges"].reverse()
    assert plan_ddl(graph, source) == review
    assert bind_ddl(graph, source, review).databases[0].database_id == 1


@pytest.mark.parametrize("change", [
    "missing_parent", "wrong_root", "shared_table", "wrong_table", "shared_column", "managed",
    "wrong_key_type", "duplicate", "unkeyed_lineage_collision", "foreign_schema",
])
def test_mixed_membership_or_overlapping_lineage_is_never_claimed(tmp_path, change):
    source = _ddl(tmp_path)
    nodes = _nodes(source)
    index = {n["uid"]: n for n in nodes}
    table = index["orders"]
    column = index["orders.user_id"]
    if change == "missing_parent":
        table["edges"].pop(0)
    elif change == "wrong_root":
        table["edges"][0]["start"] = "another"
    elif change == "shared_table":
        table["edges"].append(_edge("bad", "CONTAINS", "another", "orders", "Database"))
    elif change == "wrong_table":
        column["edges"][0]["start"] = "users"
    elif change == "shared_column":
        column["edges"].append(_edge("bad", "BELONGS_TO", column["uid"], "users", "Table"))
    elif change == "managed":
        column["props"]["snapshot_managed"] = True
    elif change == "wrong_key_type":
        column["props"]["database_id"] = True
    elif change == "duplicate":
        nodes.append({**column, "uid": "copy"})
    elif change == "unkeyed_lineage_collision":
        column["props"].pop("database_id")
    else:
        table["props"]["schema_owner"] = "foreign-db"
    with pytest.raises(GraphConflict, match="归属"):
        plan_ddl(_graph(_existing(), nodes=nodes), source)


def test_supplemental_ddl_changes_appear_in_existing_graph_diff_and_invalidate_prior_confirmation():
    pipeline = GraphBuilderPipeline()
    base = "CREATE TABLE sales.orders (id INT);"
    source = pipeline.preview_ddl(base).require_valid()
    previous = plan_ddl(_graph(), source)
    graph = _graph(_existing(digest=previous[0].digest), nodes=_nodes(source))
    confirmed = plan_ddl(graph, source)
    assert not confirmed[0].needs_confirmation
    changed = pipeline.preview_ddl(base + """
        ALTER TABLE sales.orders ADD COLUMN qty INT NOT NULL;
        ALTER TABLE sales.orders ADD PRIMARY KEY (id);
        COMMENT ON TABLE sales.orders IS 'private-table-note';
        COMMENT ON COLUMN sales.orders.id IS 'private-field-note';
    """).require_valid()
    update, = plan_ddl(graph, changed)
    assert update.needs_confirmation and update.digest != confirmed[0].digest
    assert update.diff.added_columns == (("orders", "qty"),)
    assert update.diff.updated_tables == ("orders",)
    assert update.diff.updated_columns == (("orders", "id"),)
    assert {c.field for c in update.diff.changes} >= {"说明", "主键", "可为空"}
    assert "private-" not in str(update.diff)
    with pytest.raises(GraphConflict):
        bind_ddl(graph, changed, confirmed)
