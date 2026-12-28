"""使用内存题集和索引验证范围、排名、静态 SQL 检查和会话失效。"""

import csv
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from app import knowledge_eval as ui
from core.knowledge import question_eval as ev
from core.retrieval.schema_search import SchemaIndex, SchemaTable


def _data(db=0):
    def table(name, *cols):
        return dict(name=name, uid="private-" + name, schema="sales", database_id=db,
                    columns=[dict(name=c, inactive=False) for c in cols], inactive=False)

    orders = table("orders", "id", "user_id")
    orders["columns"].append(dict(name="retired", inactive=True))
    users = table("users", "id", "name")
    users["columns"][-1]["comment"] = "private-label"
    return dict(database_id=db, uid="private-db", db_type="mysql", name="sample",
                tables=[orders, users, dict(table("other"), database_id="0" if db == 0 else 0),
                        dict(table("old"), schema_retired=True)])


def _csv(*rows, header=ev._HEADER):
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(header)
    writer.writerows(rows)
    return out.getvalue()


def _hit(table, db=0):
    return dict(table_name=table, database_id=db, reason="table_name", matched_text=table)


JOIN = "orders.user_id=users.id"
QUERY = "SELECT o.id FROM orders o JOIN users u ON u.id=o.user_id"


@pytest.mark.parametrize("db", [0, "0"])
def test_template_and_two_column_file_run_against_scoped_local_index(db):
    data = _data(db)
    catalog = ev.Catalog(data)
    cases = ev.read_cases(ev.template(catalog).decode(), catalog)
    cases.extend(ev.read_cases("question,expected_tables\norders.user_id,orders", catalog))
    tables = [SchemaTable.from_graph(t) for t in data["tables"] if t["name"] in ("orders", "users", "other")]
    search = Mock(wraps=SchemaIndex(tuple(tables)).search)
    report = ev.evaluate(SimpleNamespace(search_local_schema=search), catalog, cases)
    assert report["rates"] == dict(top1=1, top5=1, complete=1, sql_match=None)
    search.assert_called_with("orders.user_id", database_id=db, top_k=5)


@pytest.mark.parametrize("text", [
    "", "question,question,expected_tables\nq,q,orders", "question,x\nq,y",
    "question,expected_tables\nq,orders,users", 'question,expected_tables\n"q,orders',
    "question,expected_tables\n,orders", "question,expected_tables\nq,orders|ORDERS",
    "question,expected_tables\nq,other", "question,expected_tables\nq,old",
    "question,expected_tables\n" + "q,orders\n" * 101,
    _csv(("q" * 201, "orders", "", "")), _csv(("q", "orders", "", "x" * 4001)),
    _csv(("q", "orders", JOIN, QUERY)), _csv(("q", "orders|users", JOIN, "")),
    _csv(("q", "orders|users", "orders.retired=users.id", QUERY)),
    _csv(("q", "orders|users", JOIN + "|users.id=orders.user_id", QUERY)),
    _csv(("q", "orders|users", "orders.user_id=users.unknown", QUERY)),
    "x" * (ev.MAX_BYTES + 1), "question,expected_tables\nq\0,orders",
])
def test_bad_templates_and_unavailable_targets_stop_before_retrieval(text):
    with pytest.raises(ev.EvaluationError):
        ev.read_cases(text, ev.Catalog(_data()))


def test_ambiguous_names_are_rejected_and_formula_names_do_not_enter_the_template():
    data = _data()
    orders = data["tables"][0]
    data["tables"].append(dict(orders, name="ORDERS"))
    data["tables"].insert(0, dict(orders, name="=formula()"))
    catalog = ev.Catalog(data)
    assert b"formula" not in ev.template(catalog)
    with pytest.raises(ev.EvaluationError, match="table"):
        ev.read_cases(_csv(("query", "orders", "", "")), catalog)
    data = _data()
    data["tables"][0]["columns"].append(dict(name="USER_ID"))
    with pytest.raises(ev.EvaluationError, match="join"):
        ev.read_cases(_csv(("query", "orders|users", JOIN, QUERY)), ev.Catalog(data))


@pytest.mark.parametrize("sql, status", [
    (QUERY, "match"),
    (QUERY + " AND u.name='literal;semicolon';", "match"),
    ("SELECT * FROM sales.orders o JOIN users u ON (o.user_id = u.id)", "match"),
    (QUERY + " OR 1=1", "joins"),
    ("SELECT * FROM orders o JOIN users u ON o.id=u.id WHERE o.user_id=u.id", "joins"),
    ("SELECT * FROM orders o JOIN users u ON o.missing=u.id", "columns"),
    ("SELECT * FROM orders", "tables"),
    ("SELECT * FROM old", "scope"),
    ("SELECT * FROM other.orders", "scope"),
    ("SELECT * FROM orders; DROP TABLE users", "invalid"),
    ("UPDATE orders SET id=1", "invalid"),
    ("SELECT * FROM orders FOR UPDATE", "invalid"),
    ("SELECT * FROM", "invalid"),
    ("WITH z AS (SELECT * FROM users) SELECT * FROM orders", "unsupported"),
])
def test_sql_compares_physical_tables_and_required_join_predicates(sql, status):
    catalog = ev.Catalog(_data())
    case, = ev.read_cases(_csv(("q", "orders|users", JOIN, sql)), catalog)
    assert ev.sql_status(case, catalog) == status


def test_using_cte_and_multiple_join_fields():
    catalog = ev.Catalog(_data())
    cases = ev.read_cases(_csv(
        ("a", "orders|users", "users.id=orders.id", "SELECT * FROM orders JOIN users USING(id)"),
        ("b", "orders", "", "WITH x AS (SELECT id FROM orders) SELECT id FROM x"),
        ("c", "orders|users", JOIN + "|orders.id=users.id", QUERY + " AND o.id=u.id"),
        ("d", "orders|users", JOIN + "|orders.id=users.id", QUERY),
    ), catalog)
    assert [ev.sql_status(c, catalog) for c in cases] == ["match", "tables_match", "match", "joins"]


def test_results_use_question_denominators_and_exclude_input_text():
    catalog = ev.Catalog(_data())
    cases = ev.read_cases(_csv(
        ("private-q1", "orders|users", JOIN, QUERY), ("private-q2", "orders", "", "select missing from orders"),
        ("private-q3", "users", "", ""), ("private-q4", "orders", "", "select * from private_source"),
    ), catalog)
    column = dict(table_name="users", database_id=0, column_name="name",
                  reason="column_description", matched_text="private-label")
    retriever = SimpleNamespace(search_local_schema=Mock(side_effect=[
        [_hit("orders")], [column, _hit("orders")], [], [_hit("users")],
    ]))
    report = ev.evaluate(retriever, catalog, cases)
    assert report["rates"] == dict(top1=.25, top5=.5, complete=.25, sql_match=1 / 3)
    assert report["results"][0]["missing"] == ["users"]
    assert [r["retrieval_status"] for r in report["results"]] == ["partial", "lower_rank", "no_results", "no_target"]
    assert not report["semantic_checked"]
    assert "private" not in json.dumps(report) and "SELECT" not in json.dumps(report)


@pytest.mark.parametrize("hit", [
    _hit("orders", "0"), _hit("users", False), _hit("other"), _hit("old"),
    dict(_hit("users"), column_name="name", reason="column_description", matched_text="obsolete"),
    dict(_hit("orders"), column_name="retired", reason="column_name", matched_text="retired"),
])
def test_stale_unverified_hit_cannot_change_the_top_rank(hit):
    catalog = ev.Catalog(_data())
    cases = ev.read_cases(_csv(("a", "orders", "", "")), catalog)
    search = Mock(return_value=[hit, _hit("orders")])
    with pytest.raises(ev.EvaluationError, match="stale"):
        ev.evaluate(SimpleNamespace(search_local_schema=search), catalog, cases)


@pytest.fixture
def page(monkeypatch):
    client = SimpleNamespace(driver=object(), uri="bolt://unused", database="graph", user="private")
    index = SimpleNamespace(search_local_schema=Mock(return_value=[_hit("orders")]), _snapshot=object())
    ctx = SimpleNamespace(neo4j_client=client, knowledge_retriever=index)
    state = SimpleNamespace(ctx=ctx, index=index, data=_data(), downloads={},
                            upload=_csv(("订单查询", "orders", "", "SELECT id FROM orders")).encode())
    monkeypatch.setattr(st, "download_button", lambda label, data, name, **kw: state.downloads.update({name: data}))
    monkeypatch.setattr(st, "file_uploader", lambda *a, **kw: io.BytesIO(state.upload))
    state.app = AppTest.from_string("""
import streamlit as st
from app.knowledge_eval import render_evaluation
render_evaluation(st.session_state.client, st.session_state.example)
""", default_timeout=10)
    app = state.app
    app.session_state.client = client
    app.session_state.example = state.data
    app.session_state.app_context = ctx
    app.run()
    assert not app.exception and not app.button
    app.checkbox[0].check().run()
    assert not app.exception and not app.dataframe and "questions.csv" in state.downloads
    index.search_local_schema.assert_not_called()
    return state


@pytest.mark.parametrize("change", ["file", "pending", "revision", "index", "schema", "client", "scope"])
def test_manual_run_and_result_invalidation(page, change):
    app = page.app
    app.button[0].click().run()
    assert not app.exception and len(app.metric) == 4
    assert app.dataframe[0].value["测试问题"][0] == "订单查询"
    payload = page.downloads["question_evaluation.json"].decode()
    assert not any(s in payload for s in ("SELECT", "private", "订单查询"))
    app.run()
    assert app.dataframe and ui._CACHE in app.session_state
    if change == "file":
        page.upload = _csv(("新题", "orders", "", "")).encode()
    elif change == "pending":
        app.session_state["_graph_index_pending"] = True
    elif change == "revision":
        app.session_state["_graph_seen"] = ("client", 2)
    elif change == "index":
        page.index._snapshot = object()
    elif change == "schema":
        page.data["tables"][0]["columns"][0]["comment"] = "new"
    elif change == "client":
        page.ctx.neo4j_client = object()
    else:
        page.data["database_id"] = "0"
    app.run()
    assert not app.exception and not app.dataframe and ui._CACHE not in app.session_state
    page.index.search_local_schema.assert_called_once_with("订单查询", database_id=0, top_k=5)


def test_errors_do_not_leak_or_retain_previous_results(page):
    app = page.app
    app.button[0].click().run()
    page.index.search_local_schema.side_effect = RuntimeError("private details")
    app.button[0].click().run()
    assert not app.exception and app.warning and not app.dataframe
    assert "private" not in app.warning[0].value and ui._CACHE not in app.session_state
    page.upload = b"\xffprivate"
    app.run()
    assert not app.exception and app.warning and not app.button and "private" not in app.warning[0].value


def test_snapshot_replaced_while_running_cannot_publish_mixed_results(page):
    def replace_snapshot(*args, **kwargs):
        page.index._snapshot = object()
        return [_hit("orders")]

    page.index.search_local_schema.side_effect = replace_snapshot
    app = page.app
    app.button[0].click().run()
    assert not app.exception and app.warning and not app.dataframe
    assert ui._CACHE not in app.session_state and "question_evaluation.json" not in page.downloads


def test_uploaded_query_reports_calculation_errors_separately_from_structure(page):
    page.upload = _csv(
        ("每个用户金额最高的订单有哪些？并列都保留。", "orders", "",
         "SELECT user_id, id, amount FROM orders ORDER BY amount DESC LIMIT 1"),
        ("按创建日期统计订单数", "orders", "",
         "SELECT created, COUNT(*) FROM orders GROUP BY DATE(created)"),
        ("按创建日期统计订单数", "orders", "",
         "SELECT DATE(created), COUNT(*) FROM orders GROUP BY DATE(created)"),
        ("按创建日期统计订单数", "orders", "",
         "SELECT created, COUNT(*) FROM hidden GROUP BY DATE(created)"),
    ).encode()
    page.data["tables"][0]["columns"].extend([dict(name=c) for c in ("amount", "created")])
    app = page.app.run()
    app.button[0].click().run()
    assert not app.exception
    assert any("2 道题" in msg.value for msg in app.warning)
    notes = list(app.dataframe[0].value["统计口径提示"])
    assert "并列" in notes[0] and "自然日" in notes[1] and notes[2:] == ["—", "—"]
    payload = page.downloads["question_evaluation.json"].decode()
    report = json.loads(payload)
    assert report["grain_warning_count"] == 2 and report["sql_match"] == 3
    assert [r["grain_warnings"] for r in report["results"]] == [["keep_ties"], ["day_output"], [], []]
    assert not any(s in payload for s in ("SELECT", "hidden", "最高", "创建日期", "created"))
