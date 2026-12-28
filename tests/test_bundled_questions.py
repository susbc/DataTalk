"""随应用发布的业务题只用于本地检索，参考 SQL 不进入评估入口。"""
import csv
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from core.knowledge import question_eval as evaluation
from scripts.build_knowledge_questions import build


@pytest.fixture(scope="module")
def assets():
    return build()


def _data(assets, dialect="mysql"):
    names = {name for data in assets.values() for row in csv.DictReader(io.StringIO(data.decode("utf-8-sig")))
             for name in row["expected_tables"].split("|")}
    return dict(database_id=0, db_type=dialect, uid="db", tables=[
        dict(name=n, columns=[]) for n in sorted(names)
    ])


def test_match_locked_benchmark_and_include_no_references(assets):
    files = Path(__file__).resolve().parents[1] / "assets" / "knowledge_questions"
    assert {p.stem: p.read_bytes() for p in files.glob("*.csv")} == assets
    counts = []
    for dialect, names in [("mysql", ["accounts", "flows"]), ("hive", ["warehouse"]), ("sqlite", [])]:
        catalog = evaluation.Catalog(_data(assets, dialect))
        groups = evaluation.bundled_sets(catalog)
        assert list(groups) == names
        for content in groups.values():
            cases = evaluation.read_cases(content, catalog)
            assert len(cases) == 40 and all(not c.joins and not c.sql for c in cases)
            counts.extend(len(c.tables) for c in cases)
    assert len(counts) == 120 and counts.count(1) == 51


@pytest.mark.parametrize("change", [{"is_current": False}, {"schema_retired": True}, {"database_id": "0"},
                                    {"inactive": True}, {"shared": True}, {"schema_owner": "other"}])
def test_missing_or_wrong_database_table_hides_group(assets, change):
    data = _data(assets)
    next(t for t in data["tables"] if t["name"] == "transaction_record").update(change)
    assert "flows" not in evaluation.bundled_sets(evaluation.Catalog(data))


def test_bundled_evaluation_explicit_click_no_answer_leak_and_switch_clears_results(assets):
    app = AppTest.from_string("""
import streamlit as st
from app.knowledge_eval import render_evaluation
render_evaluation(st.session_state.app_context.neo4j_client, st.session_state.kb)
""")
    search = Mock(return_value=[])
    app.session_state.app_context = SimpleNamespace(
        neo4j_client=object(), knowledge_retriever=SimpleNamespace(search_local_schema=search))
    app.session_state.kb = _data(assets)
    app.run().checkbox[0].check().run()
    app.radio[0].set_value("账户与用户").run()
    assert not app.exception and not app.metric
    search.assert_not_called()
    app.button[0].click().run()
    assert not app.exception and app.metric[3].value == "—"
    _, report = app.session_state["_kb_question_evaluation"]
    assert report["question_set"] == "accounts"
    rows = list(csv.DictReader(io.StringIO(assets["accounts"].decode("utf-8-sig"))))
    assert report["complete"] == 0
    for i, (call, row) in enumerate(zip(search.call_args_list, rows, strict=True)):
        assert call.args == (row["question"],) and call.kwargs == {"database_id": 0, "top_k": 5}
        assert row["question"] not in json.dumps(report, ensure_ascii=False)
        assert report["results"][i]["case_id"] == f"A{i+1:02}"
    app.radio[0].set_value("交易流水").run()
    assert not app.metric and "_kb_question_evaluation" not in app.session_state
    assert search.call_count == 40
