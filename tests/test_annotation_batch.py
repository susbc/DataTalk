"""批量说明模板回读、草稿边界与本地检索展示。所有图谱与模型均为测试替身。"""
import csv
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from app.knowledge_search import _verified_hits
from core.knowledge import annotation_batch as batch
from core.knowledge import quality
from core.knowledge.graph_scope import GraphConflict


def _client():
    return SimpleNamespace(uri="bolt://private-host", user="private-user", database="warehouse", driver=object())


def _database(db=0):
    def column(uid, name, **props):
        return dict(uid=uid, name=name, table_name="orders", data_type="INT", links=[], inactive=False, **props)

    return dict(name="private-database", uid="internal-db", database_id=db, description="secret",
                tables=[dict(name="orders", uid="internal-table", schema="private-schema", inactive=False,
                    detached=False, links=[], columns=[
                        column("internal-sku", "sku"),
                        column("internal-order", "order_id"),
                        column("internal-note", "note", comment="private-note"),
                    ])])


def _items(data=None, client=None):
    data = data or _database()
    return batch.candidates(client or _client(), data, quality.inspect_schema(data).findings)


def _rows(items):
    return list(csv.reader(io.StringIO(batch.template(items).decode("utf-8-sig"))))


def _encode(rows):
    stream = io.StringIO(newline="")
    csv.writer(stream).writerows(rows)
    return "\ufeff" + stream.getvalue()


def test_csv_allows_another_window_and_reordering_but_never_exposes_internal_keys():
    first_window, second_window = _client(), _client()
    items = _items(client=first_window)
    rows = _rows(items)
    assert len(rows) == 4
    assert rows[0] == ["kind", "schema", "table", "column", "description", "object_key"]
    assert all(word not in str(rows) for word in ("internal-", "secret", "private-host", "private-user", "private-note"))
    rows[1][4] = '订单, "批发"\n与零售'
    rows[2][4] = "  "
    rows[3][4] = "  订单编号  "
    fresh = _items(client=second_window)
    assert fresh[2].target.revision != items[2].target.revision
    parsed = batch.read_template(_encode([rows[0], *reversed(rows[1:])]), fresh)
    assert parsed == [(fresh[2], "订单编号"), (fresh[0], rows[1][4])]


@pytest.mark.parametrize("name", ["=1+2", "  +E2", "-2", "@test", "'@test", "\t1", "\nabc", "＝2"])
def test_csv_escapes_formula_names_and_maps_back_to_original_field(name):
    data = _database()
    data["tables"][0]["columns"][0]["name"] = name
    items = _items(data)
    rows = _rows(items)
    assert rows[2][3].startswith("'")
    rows[2][4] = "补充"
    row, = batch.read_template(_encode(rows), items)
    assert row[0].column == name


@pytest.mark.parametrize("bad", [
    "foreign", "account", "changed", "duplicate", "unknown", "shape", "header", "altered", "long", "null", "truncated",
])
def test_csv_rejects_batch_even_when_first_row_valid(bad):
    items = _items()
    rows = _rows(items)
    rows[1][4] = "订单表"
    rows[2][4] = "货品"
    if bad == "foreign":
        items = _items(_database("0"))
    if bad == "account":
        other = _client()
        other.user = "other"
        items = _items(client=other)
    if bad == "changed":
        data = _database()
        data["tables"][0]["columns"][0]["data_type"] = "BIGINT"
        items = _items(data)
    if bad == "duplicate":
        rows.append(rows[1])
    if bad == "unknown":
        rows[2][-1] = "unverified"
    if bad == "shape":
        rows[2].append("extra")
    if bad == "header":
        rows[0][0] = "type"
    if bad == "altered":
        rows[2][2] = "other"
    if bad == "long":
        rows[2][4] = "x" * 501
    if bad == "null":
        rows[2][4] = "\x00secret"
    payload = _encode(rows) + ('"incomplete' if bad == "truncated" else "")
    with pytest.raises(GraphConflict):
        batch.read_template(payload, items)


def test_model_only_sees_selected_names_and_response_order_cannot_change_mapping(monkeypatch):
    model = Mock()
    model.invoke.return_value.content = '```json\n{"2":"订单编号","1":"商品编号"}\n```'
    monkeypatch.setattr(batch, "create_llm", Mock(return_value=model))
    options = dict(provider="ollama", model="dummy", base_url="http://private-url", api_key="private-key")
    assert batch.generate_suggestions(_items()[1:], options) == ["商品编号", "订单编号"]
    sent, = model.invoke.call_args.args
    assert all(word not in sent for word in ("private-", "internal-", "secret", "INT"))
    assert json.loads(sent.splitlines()[-1]) == {
        "1": {"table": "orders", "column": "sku"}, "2": {"table": "orders", "column": "order_id"},
    }


@pytest.mark.parametrize("bad", [
    {}, {"2": "unknown"}, {"1": ""}, {"1": 1}, {"1": "a" * 501}, {"1": "private-key"},
    {"1": "http://private-url/api"}, {"1": "x", "2": "y"}, '{"1":"x", "1":"y"}', OSError("secret"),
])
def test_incomplete_or_malformed_suggestions_fail_closed(monkeypatch, bad):
    model = Mock()
    if isinstance(bad, Exception):
        model.invoke.side_effect = bad
    else:
        model.invoke.return_value = bad if isinstance(bad, str) else json.dumps(bad)
    monkeypatch.setattr(batch, "create_llm", Mock(return_value=model))
    with pytest.raises(GraphConflict) as exc:
        batch.generate_suggestions(_items()[:1], dict(api_key="private-key", base_url="http://private-url"))
    assert "private-" not in str(exc.value) and "secret" not in str(exc.value)


@pytest.mark.parametrize("change", ["foreign", "retired", "changed", "duplicate", "missing", "unknown_reason"])
def test_stale_or_out_of_scope_search_hits_never_reveal_index_text(change):
    data = _database()
    col = data["tables"][0]["columns"][-1]
    hit = dict(database_id=0, table_name="orders", column_name="note",
               reason="column_description", matched_text="private-note")
    assert len(list(_verified_hits(data, [hit]))) == 1
    if change == "foreign":
        hit["database_id"] = "0"
    elif change == "retired":
        col["inactive"] = True
    elif change == "changed":
        col["comment"] = "new"
    elif change == "duplicate":
        data["tables"].append(data["tables"][0])
    elif change == "missing":
        hit["column_name"] = "other"
    else:
        hit["reason"] = "unexpected"
    assert not list(_verified_hits(data, [hit]))


def test_local_search_is_opt_in_and_paused_when_index_needs_refresh():
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_search import render_search
render_search(st.session_state.app_context.neo4j_client, st.session_state.kb)
""", default_timeout=10)
    search = Mock(return_value=[dict(database_id=0, table_name="orders", column_name="order_id",
                                    reason="column_name", matched_text="order_id")])
    app.session_state.app_context = SimpleNamespace(
        neo4j_client=_client(), knowledge_retriever=SimpleNamespace(search_local_schema=search))
    app.session_state.kb = _database()
    app.run()
    app.checkbox[0].check().run()
    search.assert_not_called()
    app.text_input[0].input(" order_id ").run()
    search.assert_called_once_with("order_id", database_id=0, top_k=5)
    assert app.dataframe[0].value["命中依据"].tolist() == ["字段名"]
    app.session_state["_graph_index_pending"] = True
    app.run()
    assert not app.exception and not app.dataframe and app.warning
    search.assert_called_once()


def test_search_details_let_user_select_one_of_multiple_matching_tables():
    data = _database()
    data["tables"].append(dict(name="refunds", inactive=False, columns=[
        dict(name="order_id", inactive=False),
    ]))
    search = Mock(return_value=[])
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_search import render_search
render_search(st.session_state.app_context.neo4j_client, st.session_state.kb)
""", default_timeout=10)
    app.session_state.app_context = SimpleNamespace(
        neo4j_client=_client(), knowledge_retriever=SimpleNamespace(search_local_schema=search))
    app.session_state.kb = data
    app.run()
    app.checkbox[0].check().run()
    app.text_input[0].input("order_id").run()
    assert not app.exception and app.selectbox[0].options == ["orders", "refunds"]
    app.selectbox[0].select("refunds").run()
    search.assert_called_with("refunds.order_id", database_id=0, top_k=5)
    app.text_input[0].input("sku").run()
    assert not app.selectbox
    search.assert_called_with("sku", database_id=0, top_k=5)
