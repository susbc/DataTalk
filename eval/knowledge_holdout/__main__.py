"""python -m eval.knowledge_holdout run DIRECTORY | score DIRECTORY"""

import argparse
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path

from loguru import logger

from eval.business_v1 import GROUPS
from . import IDS, MANIFEST_SHA256, load_cases, load_questions

_SUITE = "knowledge_holdout_v1"
_INVALID = "保留集记录不完整或与冻结版本不一致"


@dataclass(frozen=True)
class Suite:
    name: str
    manifest: str
    ids: tuple[str, ...]
    questions: Callable
    cases: Callable


def _default():
    return Suite(_SUITE, MANIFEST_SHA256, IDS, load_questions, load_cases)


def _generator():
    from eval.business_v1 import generate

    return generate


def _score(cases, answers):
    from eval.business_v1.score import score

    return score(cases, answers)


def _encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode()


def _exclusive(path, raw):
    with path.open("xb") as out:
        out.write(raw)


def _check(records, ids=IDS):
    if tuple(r.get("id") for r in records) != ids:
        raise ValueError(_INVALID)
    for row in records:
        if (type(row.get("calls")) is not int or row["calls"] not in (0, 1)
                or type(row.get("valid")) is not bool or not isinstance(row.get("status"), str)
                or not row["status"] or "sql" not in row
                or row["sql"] is not None and not isinstance(row["sql"], str)):
            raise ValueError(_INVALID)


@contextmanager
def _no_proxy():
    """不要通过系统 HTTP 代理转发本机模型请求。"""
    old = {k: os.environ.get(k) for k in ("NO_PROXY", "no_proxy")}
    try:
        for key in old:
            os.environ[key] = "localhost,127.0.0.1,::1"
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def run(directory, *, suite=None):
    """直到完成标记写入前，不加载答案。逐题异常保留，批次异常使整个目录不可评分。"""
    suite = suite or _default()
    questions = suite.questions()
    directory.mkdir(parents=True, mode=0o700, exist_ok=False)
    with _no_proxy():
        gen = _generator()
        chat = gen.LocalChat()
        with gen.local_graph() as graph:
            pipeline, targets = gen.pipeline(graph, chat)
            start = gen.provenance(pipeline, targets)
            header = _encoded(dict(
                suite=suite.name, manifest=suite.manifest, provenance=start,
                questions=sha256(_encoded(questions)).hexdigest(),
                pythonhashseed=os.environ.get("PYTHONHASHSEED"),
            ))
            _exclusive(directory / "run.json", header)
            rows, digest = [], sha256()
            with (directory / "answers.jsonl").open("xb") as out:
                for i, q in enumerate(questions, 1):
                    chat.reset()
                    try:
                        row = gen.answer(pipeline, chat, targets, q["id"], q["question"])
                    except Exception as exc:
                        row = dict(id=q["id"], status="error", valid=False, sql=None,
                                   error_type=type(exc).__name__, **chat.info)
                    if row.get("calls") != chat.info["calls"] or row.get("id") != q["id"]:
                        raise ValueError(_INVALID)
                    rows.append(row)
                    raw = _encoded(row)
                    out.write(raw)
                    out.flush()
                    digest.update(raw)
                    print(f"{i}/{len(questions)}", flush=True)
            _check(rows, suite.ids)
            if gen.provenance(pipeline, targets) != start or suite.questions() != questions:
                raise ValueError(_INVALID)
    seal = {"run": sha256(header).hexdigest(), "answers": digest.hexdigest()}
    if _read_batch(directory, seal, suite) != rows:
        raise ValueError(_INVALID)
    _exclusive(directory / "frozen.json", _encoded(seal))


def _read_batch(directory, seal, suite):
    header = (directory / "run.json").read_bytes()
    raw = (directory / "answers.jsonl").read_bytes()
    if seal != {"run": sha256(header).hexdigest(), "answers": sha256(raw).hexdigest()}:
        raise ValueError(_INVALID)
    run_info = json.loads(header)
    if (run_info.get("suite") != suite.name or run_info.get("manifest") != suite.manifest
            or not run_info.get("provenance")
            or run_info.get("questions") != sha256(_encoded(suite.questions())).hexdigest()):
        raise ValueError(_INVALID)
    rows = [json.loads(line) for line in raw.splitlines()]
    _check(rows, suite.ids)
    return rows


def _summary(rows, ids=IDS):
    if tuple(r.get("id") for r in rows) != ids or any(not r.get("tables") for r in rows):
        raise ValueError(_INVALID)
    groups = {"all": rows}
    for prefix, label in GROUPS.items():
        groups[label] = [r for r in rows if r["id"].startswith(prefix)]
    groups["single_table"] = [r for r in rows if len(r["tables"]) == 1]
    groups["multi_table"] = [r for r in rows if len(r["tables"]) > 1]
    result = {}
    for name, group in groups.items():
        stages = Counter(r["stage"] for r in group)
        correct = stages["correct"]
        result[name] = dict(total=len(group), correct=correct, rate=correct / len(group), stages=dict(stages))
    return result


def rescore(directory, *, suite=None):
    suite = suite or _default()
    seal = json.loads((directory / "frozen.json").read_bytes())
    answers = _read_batch(directory, seal, suite)
    rows = _score(suite.cases(), answers)
    summary = _summary(rows, suite.ids)
    if (json.loads((directory / "frozen.json").read_bytes()) != seal
            or _read_batch(directory, seal, suite) != answers):
        raise ValueError(_INVALID)
    outputs = {directory / "scores.json": rows, directory / "summary.json": summary}
    for path, value in outputs.items():
        if path.exists() and json.loads(path.read_bytes()) != value:
            raise ValueError("复算结果不一致，保留原文件")
    for path, value in outputs.items():
        if not path.exists():
            _exclusive(path, _encoded(value))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def main(argv=None, *, suite=None):
    parser = argparse.ArgumentParser(description="在新目录生成并评分，或离线复算已冻结的提交。")
    parser.add_argument("command", choices=("run", "score"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            run(args.directory, suite=suite)
        rescore(args.directory, suite=suite)
    except Exception:
        parser.exit(1, "评测未完成。请检查本机服务、新目录、冻结摘要或既有成绩，原始记录未被覆盖。\n")


if __name__ == "__main__":
    logger.remove()
    main()
