"""Regression tests for the offline acceptance scorer. No external services."""

import json
from unittest.mock import patch

import pytest

from eval.business_v1 import HERE, digest, load_cases
from eval.business_v1.score import load_answers, matching_columns, score


def test_column_order_aliases_and_row_multiplicity():
    reference = [{"id": 1, "qty": 2}, {"id": 1, "qty": 2}, {"id": 3, "qty": None}]
    actual = [{"n": None, "key": 3}, {"n": 2.0, "key": 1}, {"n": 2, "key": 1}]
    assert matching_columns(reference, actual, False) == {(1, 0)}
    assert not matching_columns(reference, actual, True)
    assert not matching_columns(reference, actual[:2] + actual[:1], False)
    assert not matching_columns(reference, [dict(x, extra=1) for x in actual], False)
    assert not matching_columns(reference, [dict(x, key=str(x["key"])) for x in actual], False)


def test_floating_precision_and_row_pairing():
    assert matching_columns([{"x": 0.3}], [{"y": 0.1 + 0.2}], False)
    assert not matching_columns([{"x": 0.3}], [{"x": 0.301}], False)
    ref = [{"a": 1, "b": 4}, {"a": 2, "b": 3}]
    assert not matching_columns(ref, [{"a": 1, "b": 3}, {"a": 2, "b": 4}], False)


def _candidate(case, sql, valid=True):
    return dict(id=case["id"], status="success", sql=sql, valid=valid)


def test_scoring_requires_both_snapshots_and_the_application_gate():
    case = next(q for q in load_cases() if q["id"] == "A20")
    sql = case["reference"]
    records = [
        _candidate(case, sql),
        _candidate(case, sql.replace("account_status = 1 AND ", "")),
        _candidate(case, sql, valid=False),
        _candidate(case, None),
        _candidate(case, "SELECT * FROM user_order"),
        _candidate(case, "SELECT stale_field FROM user_account"),
    ]
    outcomes = score([case] * len(records), records)
    assert [r["stage"] for r in outcomes] == [
        "correct",
        "counterexample",
        "validation",
        "no_sql",
        "scope",
        "execution",
    ]
    assert outcomes[1]["checks"][0]["stage"] == "correct"
    assert outcomes[1]["checks"][1]["stage"] == "mismatch"


def test_same_column_mapping_required_across_both_data_versions():
    case = load_cases()[0]
    answer = _candidate(case, case["reference"])
    with patch("eval.business_v1.score._check") as check:
        check.side_effect = [
            ({"stage": "correct"}, {(0, 1)}),
            ({"stage": "correct"}, {(1, 0)}),
        ]
        assert score([case], [answer])[0]["stage"] == "counterexample"


def test_incomplete_or_repeated_answers_never_shrink_denominator(tmp_path):
    cases = load_cases()[:2]
    (tmp_path / "run.json").write_text(json.dumps({"manifest": digest(HERE / "manifest.json")}))
    row = json.dumps({"id": cases[0]["id"], "calls": 1, "sql": None}) + "\n"
    for text in (row, row * 2):
        (tmp_path / "answers.jsonl").write_text(text)
        with pytest.raises(ValueError, match="题号"):
            load_answers(tmp_path, cases)


def test_v1_requests_one_model_draft_and_keeps_local_correction(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from eval.business_v1 import generate

    cases = load_cases()[:1]
    runner = SimpleNamespace(config={})
    monkeypatch.setattr(generate, "local_graph", lambda: nullcontext(None))
    monkeypatch.setattr(generate, "pipeline", lambda *_: (runner, {}))
    monkeypatch.setattr(generate, "provenance", lambda *_: {"models": {}})

    def answer(generator, chat, targets, key, question):
        assert not generator.config.get("sql_compile_steps", True)
        assert not generator.config.get("sql_feedback_retry", True)
        assert generator.config.get("sql_validation_enabled", True)
        return dict(id=key, sql="SELECT 1", status="success", valid=True, calls=1)

    directory = tmp_path / "batch"
    monkeypatch.setattr(generate, "answer", answer)
    generate.run(cases, directory)
    assert load_answers(directory, cases)[0]["sql"] == "SELECT 1"
    assert json.loads((directory / "run.json").read_text())["sql_compile_steps"] is False
