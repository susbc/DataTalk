"""所有生成端、参考输入和评分端均模拟，不读取配置或调用服务。"""

from contextlib import nullcontext
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eval.knowledge_holdout import __main__ as cli


class Chat:
    def reset(self):
        self.info = {"calls": 0}


@pytest.fixture
def batch(tmp_path, monkeypatch):
    root = tmp_path / "batch"
    questions = [dict(id=key, question="prompt-private") for key in cli.IDS]
    monkeypatch.setattr(cli, "load_questions", lambda: questions)

    def respond(pipeline, chat, targets, key, question):
        assert question == "prompt-private"
        assert not (root / "frozen.json").exists()
        if key != cli.IDS[0]:
            chat.info = {"calls": 1}
        if key == cli.IDS[2]:
            raise RuntimeError("private driver error")
        return dict(id=key, status="success", valid=True, sql="submitted", **chat.info)

    gen = SimpleNamespace(
        local_graph=Mock(side_effect=lambda: nullcontext(object())), LocalChat=Chat,
        pipeline=Mock(return_value=(object(), {})), provenance=Mock(return_value={"models": "fixed"}),
        answer=Mock(side_effect=respond),
    )

    def references():
        assert (root / "frozen.json").is_file()
        return [dict(q, reference="private-reference") for q in questions]

    def score(cases, answers):
        assert len(cases) == len(answers) == len(cli.IDS)
        return [
            dict(id=r["id"], tables=["t"] if i % 2 else ["x", "t"],
                 stage="correct" if r["valid"] else "no_sql")
            for i, r in enumerate(answers)
        ]

    state = SimpleNamespace(root=root, gen=gen, references=Mock(side_effect=references))
    monkeypatch.setattr(cli, "_generator", lambda: gen)
    monkeypatch.setattr(cli, "load_cases", state.references)
    monkeypatch.setattr(cli, "_score", score)
    return state


def test_run_freezes_before_scoring_and_offline_replay_preserves_every_file(batch, capsys):
    root = batch.root
    cli.main(["run", str(root)])
    assert batch.gen.answer.call_count == 18 and batch.references.call_count == 1
    rows = [json.loads(line) for line in (root / "answers.jsonl").read_text().splitlines()]
    assert rows[0]["calls"] == 0 and rows[0]["sql"]
    assert rows[1]["calls"] == 1 and rows[1]["sql"]
    assert rows[2]["status"] == "error" and rows[2]["sql"] is None
    result = json.loads((root / "summary.json").read_text())
    assert result["all"]["correct"] == 17 and result["all"]["total"] == 18
    assert result["all"]["stages"]["no_sql"] == 1
    for name in cli.GROUPS.values():
        assert result[name]["total"] == 6
    assert result["single_table"]["total"] == result["multi_table"]["total"] == 9
    files = {p.name: p.read_bytes() for p in root.iterdir()}
    assert all(b"private" not in b for b in files.values())
    cli.main(["score", str(root)])
    assert batch.gen.local_graph.call_count == 1
    assert files == {p.name: p.read_bytes() for p in root.iterdir()}
    assert "private" not in capsys.readouterr().out
    with pytest.raises(FileExistsError):
        cli.run(root)


@pytest.mark.parametrize("failure", ["drift", "multiple", "wrong_id", "dropped", "wrong_type"])
def test_invalid_batches_never_reach_reference_loader(batch, failure):
    gen = batch.gen
    if failure == "drift":
        gen.provenance.side_effect = [{"models": "first"}, {"models": "next"}]
    else:
        original = gen.answer.side_effect

        def bad(pipeline, chat, targets, key, question):
            row = original(pipeline, chat, targets, key, question)
            if failure == "multiple":
                chat.info["calls"] = row["calls"] = 2
            if failure == "wrong_id":
                row["id"] = "duplicate"
            if failure == "dropped":
                del row["sql"]
            if failure == "wrong_type":
                row["valid"] = 1
            return row

        gen.answer.side_effect = bad
    with pytest.raises(SystemExit):
        cli.main(["run", str(batch.root)])
    assert not (batch.root / "frozen.json").exists()
    with pytest.raises(FileNotFoundError):
        cli.rescore(batch.root)
    batch.references.assert_not_called()


@pytest.mark.parametrize("filename", ["run.json", "answers.jsonl", "frozen.json"])
def test_tampering_detected_before_reading_references(batch, filename):
    cli.run(batch.root)
    (batch.root / filename).write_text("{}")
    with pytest.raises(ValueError):
        cli.rescore(batch.root)
    batch.references.assert_not_called()


@pytest.mark.parametrize("name", ["scores.json", "summary.json"])
def test_conflicting_recalculation_does_not_replace_results(batch, name):
    cli.main(["run", str(batch.root)])
    original = batch.root / name
    original.write_text("{}")
    with pytest.raises(ValueError):
        cli.rescore(batch.root)
    assert original.read_text() == "{}"


def test_malformed_answer_order_is_rejected():
    rows = [dict(id=k, status="error", valid=False, calls=0, sql=None) for k in cli.IDS]
    for wrong in (rows[:-1], rows[::-1], [rows[0], *rows[:-1]]):
        with pytest.raises(ValueError):
            cli._check(wrong)
