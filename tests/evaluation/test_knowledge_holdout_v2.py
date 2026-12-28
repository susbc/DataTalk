"""第二批独立保留集的离线校验，不访问任何模型。"""

from collections import Counter

import pytest

from eval import business_v1, knowledge_holdout, knowledge_holdout_v2 as holdout
from eval.business_v1.fixtures import fixture


def test_independent_questions_and_cases(monkeypatch):
    original = business_v1.load_cases() + knowledge_holdout.load_cases()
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
    def results(db, sql):
        return Counter(tuple(row.values()) for row in db.execute_query(sql, raise_on_error=True))

    controls = holdout._read("controls.json")
    with fixture(kind, 0) as first, fixture(kind, 1) as second:
        for case in holdout.load_cases():
            if business_v1.dialect(case["id"]) != kind:
                continue
            sql = case["reference"]
            a, b = [results(db, sql) for db, _ in (first, second)]
            assert a and b and a != b, case["id"]
            wrong = sql.replace(*controls[case["id"]])
            assert results(first[0], wrong) != a and results(second[0], wrong) != b, case["id"]


def test_reference_and_semantic_controls_are_distinguished():
    from eval.business_v1.score import score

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


@pytest.mark.parametrize("version", [1, 2])
def test_cli_rejects_cross_batch_replay_before_loading_references(monkeypatch, tmp_path, version):
    from contextlib import nullcontext
    import json
    from unittest.mock import Mock

    from eval.knowledge_holdout import __main__ as cli
    from eval.knowledge_holdout_v2 import __main__ as next_cli

    root = tmp_path / "new"
    active, other = (cli, next_cli) if version == 1 else (next_cli, cli)
    gen = Mock()
    gen.local_graph.return_value = nullcontext(object())
    gen.LocalChat.return_value.info = {"calls": 0}
    gen.pipeline.return_value = (object(), {})
    gen.provenance.return_value = {"models": "test"}
    gen.answer.side_effect = lambda g, c, t, key, q: dict(
        id=key, status="success", valid=True, calls=0, sql="mock"
    )

    def references():
        assert (root / "frozen.json").exists()
        return [dict(id=k, reference="mock") for k in active.IDS]

    def result(cases, rows):
        assert [c["id"] for c in cases] == [r["id"] for r in rows] == list(active.IDS)
        return [dict(id=k, tables=["x"] if i % 2 else ["x", "y"], stage="correct")
                for i, k in enumerate(active.IDS)]

    monkeypatch.setattr(cli, "_generator", lambda: gen)
    monkeypatch.setattr(cli, "_score", result)
    for module in (cli, next_cli):
        monkeypatch.setattr(module, "load_questions", Mock(return_value=[
            {"id": k, "question": "mock"} for k in module.IDS
        ]))
    monkeypatch.setattr(active, "load_cases", Mock(side_effect=references))
    monkeypatch.setattr(other, "load_cases", Mock(side_effect=AssertionError))

    active.main(["run", str(root)])
    header = json.loads((root / "run.json").read_bytes())
    assert header["suite"] == f"knowledge_holdout_v{version}"
    assert header["manifest"] == active.MANIFEST_SHA256 != other.MANIFEST_SHA256
    before = {p.name: p.read_bytes() for p in root.iterdir()}
    with pytest.raises(SystemExit) as refusal:
        other.main(["score", str(root)])
    assert refusal.value.code == 1
    other.load_cases.assert_not_called()
    other.load_questions.assert_not_called()
    active.main(["score", str(root)])
    assert active.load_cases.call_count == 2 and gen.answer.call_count == 18
    assert before == {p.name: p.read_bytes() for p in root.iterdir()}
