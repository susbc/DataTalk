"""JOIN 审核的事务边界、连接切换和页面确认失效。"""
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from core.knowledge import details, join_review as review
from core.knowledge.graph_scope import GraphConflict, LOCK_SCHEMA_NODES
from core.knowledge.join_discovery import discover, manual_candidate


def _data():
    def table(name, *fields):
        return dict(name=name, uid=name, links=[], inactive=False, detached=False, columns=[
            dict(name=f, data_type="INT", is_primary_key=f == "id", inactive=False, uid=f"{name}:{f}", links=[])
            for f in fields
        ])
    return dict(name="demo", uid="db", database_id=0, tables=[
        table("customers", "id"), table("orders", "buyer", "customer_id", "product_id"), table("products", "id"),
    ])


def _client(data, fail=None):
    state = SimpleNamespace(calls=[], driver=object(), uri="bolt://local", database="neo4j", user="a")

    def run(query, params):
        state.calls.append(query)
        if query == LOCK_SCHEMA_NODES:
            item = {"locked": len(params["uids"]) - (fail == "lock")}
        elif query == details._DETAILS:
            rows = [dict(kind="database", db=data["database_id"], info={k: v for k, v in data.items() if k != "tables"})]
            rows += [dict(kind="table", db=data["database_id"], info=t) for t in data["tables"]]
            return Mock(**{"data.return_value": deepcopy(rows)})
        elif query == review._REVOKE:
            item = {"written": int(fail != "revoke")}
        else:
            assert query in (review._CREATE, review._VERIFY)
            item = {"written": len(params["rows"]) - (query == fail)}
        return Mock(**{"single.return_value": item})

    state.execute_write_transaction = Mock(side_effect=lambda work: work(SimpleNamespace(run=run)))
    return state


def _owned(data):
    edge = dict(kind="CONNECTS", source="manual_review", uid="r", target="customers",
                from_column="customer_id", to_column="id", join_type="INNER JOIN", review_id="a" * 32)
    data["tables"][1]["links"].append(edge)
    return edge


def test_reviewed_batch_locks_database_tables_and_columns_once_and_checks_active_joins():
    data = _data()
    client = _client(data)
    plan = review.prepare(client, data, discover(data), "LEFT JOIN")
    assert len(plan.uids) == 8
    assert review.save(client, plan) == 2
    assert client.calls == [LOCK_SCHEMA_NODES, details._DETAILS, review._CREATE, review._VERIFY]
    assert "NOT EXISTS" in review._CREATE and "elementId" in review._CREATE


@pytest.mark.parametrize("failure", ["lock", review._CREATE, review._VERIFY], ids=["locks", "write", "verify"])
def test_failed_count_raises_in_transaction(failure):
    data = _data()
    client = _client(data, failure)
    with pytest.raises(GraphConflict):
        review.save(client, review.prepare(client, data, discover(data), "INNER JOIN"))


@pytest.mark.parametrize("mutation", [
    lambda g, d: setattr(g, "driver", object()), lambda g, d: setattr(g, "user", "b"),
    lambda g, d: setattr(g, "database", "other"), lambda g, d: d.update(database_id="0"),
    lambda g, d: d.update(snapshot_managed=True), lambda g, d: d.update(source="git_semantic_model"),
    lambda g, d: d["tables"][1].update(uid="changed"), lambda g, d: d["tables"][1].update(inactive=True),
    lambda g, d: d["tables"][1]["columns"][2].update(data_type="BIGINT"),
    lambda g, d: d["tables"][1]["columns"][2].update(schema_owner="0"),
    lambda g, d: _owned(d),
])
def test_previous_confirmation_does_not_survive_connection_schema_or_graph_changes(mutation):
    data = _data()
    client = _client(data)
    plan = review.prepare(client, data, discover(data), "INNER JOIN")
    mutation(client, data)
    with pytest.raises(GraphConflict):
        review.save(client, plan)
    assert review._CREATE not in client.calls


def test_manual_requires_valid_identifiers_and_rejects_duplicates_unsupported_joins_and_modified_scores():
    data = _data()
    client = _client(data)
    manual = manual_candidate(data, "orders", "buyer", "customers", "id")
    assert review.save(client, review.prepare(client, data, [manual], "INNER JOIN")) == 1
    a, b = discover(data)
    for edges, kind in [([], "LEFT JOIN"), ([a], "CROSS JOIN"), ([a, a], "INNER JOIN"),
                        ([replace(a, score=1000)], "INNER JOIN"), ([manual, b], "INNER JOIN"),
                        ([replace(manual, from_column="not_real")], "INNER JOIN")]:
        with pytest.raises(GraphConflict):
            review.prepare(client, data, edges, kind)


@pytest.mark.parametrize("mutate", [{"source": "ddl_rule"}, {"source": "history_extracted"},
                                     {"review_id": None}, {"kind": "DERIVES_TO"}, {"review_id": "b" * 32}])
def test_cannot_remove_replaced_or_imported_links(mutate):
    data = _data()
    link = _owned(data)
    client = _client(data)
    current, = review.reviewed(data)
    plan = review.prepare(client, data, revoke=current)
    link.update(mutate)
    with pytest.raises(GraphConflict):
        review.save(client, plan)
    assert review._REVOKE not in client.calls


def test_scoped_revoke_needs_exactly_one_owned_edge():
    data = _data()
    _owned(data)
    current, = review.reviewed(data)
    for failure in (None, "revoke"):
        client = _client(data, failure)
        plan = review.prepare(client, data, revoke=current)
        if failure:
            with pytest.raises(GraphConflict):
                review.save(client, plan)
        else:
            assert review.save(client, plan) == 1
        assert client.calls[-1] == review._REVOKE
    assert "r.source = 'manual_review'" in review._REVOKE and "r.review_id = $review_id" in review._REVOKE


def test_page_no_default_adoption_change_direction_resets_approval_and_refresh_failure_is_distinct():
    data = _data()
    app = AppTest.from_string("""
import streamlit as st
from unittest.mock import patch
from app import knowledge_joins
with patch.object(knowledge_joins, "refresh_graph", side_effect=RuntimeError("private")):
    knowledge_joins.render_joins(st.session_state.client, st.session_state.data)
""")
    app.session_state.client = client = _client(data)
    app.session_state.data = data
    app.run()
    app.checkbox[0].check().run()
    choose, = app.multiselect
    assert not choose.value and not client.calls
    choose.select(choose.options[0]).run()
    assert app.button[0].disabled
    app.checkbox[-1].check().run()
    assert not app.button[0].disabled
    app.radio[1].set_value("LEFT JOIN").run()
    assert app.button[0].disabled
    app.checkbox[-1].check().run()
    app.button[0].click().run()
    assert not app.exception
    assert "无需重复提交" in app.warning[-1].value
    assert client.calls.count(review._CREATE) == 1


def test_manual_review_survives_history_weight_updates():
    from core.graph_builder.loader.weight_initializer import _apply_history_joins

    graph = Mock()
    graph.execute_query.side_effect = [
        [{"database_id": 0}], [{"database_id": 0}],
        [{"weight": 1.0, "occurrence_count": 1, "source": "manual_review"}],
    ]
    stats = _apply_history_joins([dict(
        left_table="orders", right_table="customers", from_column="customer_id", to_column="id",
    )], graph, database_id=0)
    query, params = graph._execute_write.call_args.args
    assert stats["updated"] == 1 and params["new_count"] == 2
    assert "r.source = coalesce(r.source, 'history_extracted')" in query
    assert "r.join_type =" not in query


@pytest.mark.parametrize("change", [
    {"schema_owner": "0"}, {"is_current": False}, {"schema_retired": True}, {"shared": True},
])
def test_index_ignores_stale_and_conflicting_endpoints(change):
    from core.knowledge.neo4j_client import Neo4jClient

    client = Neo4jClient("", "", "")
    client.driver = Mock()
    record = dict(name="orders", database_id=0, owner_ids=[0], columns=[{"name": "buyer", **change}])
    client.execute_query = Mock(return_value=[record])
    assert client.get_schema_metadata(include_relationships=False)["columns"] == []
    record.update(change)
    assert client.get_schema_metadata(include_relationships=False)["tables"] == []


def test_manual_selection_keeps_distinct_columns_and_requires_confirmation():
    data = _data()
    app = AppTest.from_string("""
import streamlit as st
from unittest.mock import patch
from app import knowledge_joins
with patch.object(knowledge_joins, "refresh_graph"):
    knowledge_joins.render_joins(st.session_state.client, st.session_state.data)
""")
    app.session_state.client = client = _client(data)
    app.session_state.data = data
    app.run()
    app.checkbox[0].check().run()
    app.radio[0].set_value("手动指定字段").run()
    for i, name in enumerate(["orders", "buyer", "customers", "id"]):
        box = app.selectbox[i]
        box.select(next(label for label in box.options if name in label.split(" · "))).run()
        assert not app.exception
    assert app.button[0].disabled and not client.calls
    app.checkbox[-1].check().run()
    app.button[0].click().run()
    assert not app.exception and client.calls.count(review._CREATE) == 1
