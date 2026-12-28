"""连接、知识库和待审关系必须同时可用才允许统计。"""
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from core.knowledge import details, join_review, join_validation as validation
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.join_discovery import discover
from core.live_db import DatabaseConfigStore, join_profile
from core.live_db.connections import graph_database_id


@pytest.fixture
def setup(tmp_path, monkeypatch):
    db = tmp_path / "demo.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            CREATE TABLE customers (id INTEGER PRIMARY KEY);
            CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER);
            INSERT INTO customers VALUES (1), (2);
            INSERT INTO orders VALUES (1, 1), (2, 1), (3, 2), (4, NULL), (5, 3);
        """)
    store = DatabaseConfigStore(tmp_path / "test.json")
    cfg = store.save(dict(name="demo", dialect="sqlite", database=str(db)), tested=True)

    def table(name, *keys):
        return dict(name=name, uid=name, links=[], physical_database="main", detached=False, columns=[
            dict(name=key, uid=name + key, links=[], data_type="INTEGER", is_primary_key=key == "id")
            for key in keys
        ])

    data = dict(name=cfg["name"], uid="database", db_type="sqlite", database_id=graph_database_id(cfg),
                tables=[table("customers", "id"), table("orders", "id", "customer_id")])
    client = SimpleNamespace(driver=object(), uri="local", user="user", database="neo4j")
    monkeypatch.setattr(details, "load_details", lambda *a: data)
    return SimpleNamespace(db=db, client=client, store=store, data=data, cfg=cfg)


def _prepare(s):
    edge, = discover(s.data)
    plan = join_review.prepare(s.client, s.data, [edge], "LEFT JOIN")
    return s.client, s.store, plan, edge, validation.source_for(s.data, s.store)


def test_snapshot_uses_versioned_file_without_writes(setup):
    before = setup.db.read_bytes()
    args = _prepare(setup)
    assert str(setup.db) not in repr(args[-1])
    assert validation.validate(*args) == join_profile.JoinProfile(5, 4, 3, 2, 2, 2, 1)
    assert setup.db.read_bytes() == before


@pytest.mark.parametrize("change", ["physical", "table", "edge", "untested", "source", "column"])
def test_change_before_check_prevents_access(setup, monkeypatch, change):
    stub = Mock()
    monkeypatch.setattr(join_profile, "profile_join", stub)
    if change == "physical":
        setup.data["tables"][0]["physical_database"] = "elsewhere"
    client, store, plan, edge, src = _prepare(setup)
    if change == "table":
        setup.data["tables"][1]["uid"] += "_new"
    if change == "edge":
        edge = replace(edge, from_column="id")
    if change == "untested":
        store.invalidate_test(setup.cfg)
    if change == "source":
        src = replace(src, revision="stale")
    if change == "column":
        setup.data["tables"][0]["columns"][0]["uid"] += "_new"
    with pytest.raises(GraphConflict):
        validation.validate(client, store, plan, edge, src)
    stub.assert_not_called()


@pytest.mark.parametrize("change", ["connection", "graph"])
def test_discard_results_on_change_during_query(setup, monkeypatch, change):
    def query(*args, **kwargs):
        if change == "connection":
            setup.store.save(dict(setup.cfg, name="changed"), tested=True)
        else:
            setup.data["uid"] += "_changed"
        return object()

    monkeypatch.setattr(join_profile, "profile_join", query)
    with pytest.raises(GraphConflict):
        validation.validate(*_prepare(setup))


@pytest.mark.parametrize("change", ["from_database_id", "to_database_id", "has_extra_condition", "duplicate"])
def test_revoke_available_but_unsuitable_for_profiling(setup, monkeypatch, change):
    edge = dict(kind="CONNECTS", source="manual_review", target="customers", from_column="customer_id",
                to_column="id", join_type="INNER JOIN", uid="link", review_id="1" * 32)
    setup.data["tables"][1]["links"].append(edge)
    if change == "duplicate":
        setup.data["tables"][0]["columns"].append(dict(uid="old", name="ID", inactive=True, links=[]))
    else:
        edge[change] = True if change == "has_extra_condition" else "other"
    reviewed, = join_review.reviewed(setup.data)
    plan = join_review.prepare(setup.client, setup.data, revoke=reviewed)
    stub = Mock()
    monkeypatch.setattr(join_profile, "profile_join", stub)
    with pytest.raises(GraphConflict):
        validation.validate(setup.client, setup.store, plan, reviewed, validation.source_for(setup.data, setup.store))
    stub.assert_not_called()


def test_legacy_requires_matching_tested_mysql_and_name(setup):
    for data in [dict(setup.data, database_id="livedb:" + setup.cfg["id"]),
                 dict(setup.data, db_type="hive"), dict(setup.data, snapshot_managed=True),
                 dict(setup.data, schema_source="schema_copy")]:
        with pytest.raises(GraphConflict):
            validation.source_for(data, setup.store)
    cfg = setup.store.save(dict(name="legacy", dialect="mysql", host="mysql.invalid", database="biz",
                                user="account", password="never-display"), tested=True)
    data = dict(setup.data, database_id="livedb:" + cfg["id"], db_type="mysql")
    with pytest.raises(GraphConflict):
        validation.source_for(data, setup.store)
    data["name"] = "legacy"
    src = validation.source_for(data, setup.store)
    assert src.legacy and src.server == "mysql.invalid:3306" and "never-display" not in repr(src)
    setup.store.save(dict(cfg, host="another.invalid"), tested=True)
    assert validation.source_for(data, setup.store).revision != src.revision


def test_profile_resets_approval_and_deselection_discards_stats(setup, monkeypatch):
    from app import knowledge_profile
    monkeypatch.setattr(knowledge_profile, "DatabaseConfigStore", lambda: setup.store)
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_joins import render_joins
render_joins(st.session_state.client, st.session_state.data)
""")
    app.session_state.client = setup.client
    app.session_state.data = setup.data
    app.run().checkbox[0].check().run()
    app.multiselect[0].select(app.multiselect[0].options[0]).run()
    app.checkbox[-1].check().run()
    assert not app.button[-1].disabled and knowledge_profile.PROFILE_CACHE not in app.session_state
    app.button[0].click().run()
    assert not app.exception and app.button[-1].disabled
    assert any("75.0%" in c.value for c in app.caption)
    assert knowledge_profile.PROFILE_CACHE in app.session_state
    app.checkbox[0].uncheck().run()
    assert knowledge_profile.PROFILE_CACHE not in app.session_state
