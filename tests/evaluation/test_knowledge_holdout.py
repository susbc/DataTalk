"""冻结集的离线校验，不访问任何模型。"""

from collections import Counter

import pytest

from eval import business_v1, knowledge_holdout as holdout
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _reference, score


def test_independent_questions_and_cases(monkeypatch):
    original = business_v1.load_cases()
    cases = holdout.load_cases()
    assert len(cases) == 18
    assert Counter(c["id"][0] for c in cases) == {"A": 6, "T": 6, "D": 6}
    for field in ("id", "question", "reference"):
        values = {"".join(c[field].split()).casefold() for c in original + cases}
        assert len(values) == len(original) + len(cases)
    assert all(set(c) == {"id", "question", "reference", "ordered"} for c in cases)
    loaded = []
    read = holdout._read
    monkeypatch.setattr(holdout, "_read", lambda name: loaded.append(name) or read(name))
    assert holdout.load_questions() == [{"id": c["id"], "question": c["question"]} for c in cases]
    assert loaded == ["questions.json"]


@pytest.mark.parametrize("name", ["manifest.json", "questions.json", "references.json"])
def test_drift_fails_closed(monkeypatch, name):
    digest = business_v1.digest
    monkeypatch.setattr(business_v1, "digest", lambda p: "" if p == holdout.HERE / name else digest(p))
    if name == "references.json":
        assert len(holdout.load_questions()) == 18
    with pytest.raises(ValueError):
        holdout.load_cases()


@pytest.mark.parametrize("kind", ["mysql", "hive"])
def test_positive_fixtures_are_not_constant(kind):
    with fixture(kind, 0) as first, fixture(kind, 1) as second:
        for case in holdout.load_cases():
            if business_v1.dialect(case["id"]) != kind:
                continue
            a, b = [Counter(tuple(row.values()) for row in _reference(case, *item))
                    for item in (first, second)]
            assert a and b and a != b, case["id"]


def test_reference_and_semantic_controls_are_distinguished():
    cases = holdout.load_cases()
    controls = holdout._read("controls.json")
    assert tuple(controls) == holdout.IDS
    positive, negative = [], []
    for case in cases:
        key, sql = case["id"], case["reference"]
        old, new = controls[key]
        assert sql.count(old) == 1, key
        answer = dict(id=key, sql=sql, valid=True, status="success")
        positive.append(answer)
        negative.append(dict(answer, sql=sql.replace(old, new)))
    assert {r["id"]: r["stage"] for r in score(cases, positive) if r["stage"] != "correct"} == {}
    failures = {}
    for row in score(cases, negative):
        stages = [r["stage"] for r in row.get("checks", [])]
        if stages != ["mismatch", "mismatch"]:
            failures[row["id"]] = row["stage"], stages
    assert not failures
