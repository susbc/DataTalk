"""独立反例复核。读取已归档的模型答案，不修改两套固定数据的成绩或应用校验结论。"""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path

from loguru import logger

from core.sql.validator import is_safe_read_query, validate_query_scope
from eval.business_v1 import dialect, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _check, _executor, _translation, load_answers

from . import HERE, LOCK, cases_for, digest
from .alternate.isolated import challenge


def results_for(group, directory):
    """检查三套数据的投影映射是否存在公共解，不能给每套数据单独选一次列序。"""
    cases = load_cases() if group == "main" else cases_for(group)
    info = json.loads((directory / "run.json").read_text())
    questions = [(c["id"], c["question"]) for c in cases]
    if info["questions"] != hashlib.sha256(json.dumps(questions, sort_keys=True).encode()).hexdigest():
        raise ValueError("原始问句与归档不一致")
    if digest(HERE / "alternate/isolated.py") != "76d06293a3c926f5b4f731ac0f51c2b38524864c4ec4b0a47daf34da431aec77":
        raise ValueError("额外数据版本发生变化")
    answers = load_answers(directory, cases)
    primary = json.loads((directory / "scores.json").read_text())
    rows = []
    with ExitStack() as stack:
        engines = {}
        for kind in {dialect(c["id"]) for c in cases}:
            snapshots = [fixture(kind, 0), fixture(kind, 1), challenge(kind)]
            engines[kind] = [(_executor(client), tables) for client, tables in map(stack.enter_context, snapshots)]
        for case, answer, official in zip(cases, answers, primary, strict=True):
            key = case["id"]
            if key != official["id"]:
                raise ValueError("题目与判分顺序不一致")
            # 只增加检查，双版本未通过的查询不能因新数据碰巧返回正确结果而被提分。
            row = dict(id=key, original=official["stage"], stage=official["stage"])
            rows.append(row)
            if official["stage"] != "correct":
                continue
            kind = dialect(key)
            if not answer.get("valid") or answer["status"] != "success" or not answer.get("sql"):
                raise ValueError(f"原始校验结论不一致 {key}")
            sql = _translation(answer["sql"], kind)
            if not sql or not is_safe_read_query(sql, "sqlite"):
                raise ValueError(f"无法只读执行 {key}")
            common = None
            for index, (engine, tables) in enumerate(engines[kind]):
                scope = validate_query_scope(sql, allowed_tables=tables, allowed_schemas=[], dialect="sqlite")
                if not scope["valid"]:
                    raise ValueError(f"表范围不匹配 {key}")
                check, mappings = _check(case, sql, engine, tables)
                common = mappings if common is None else common & mappings
                if index < 2 and (not common or check != official["checks"][index]):
                    raise ValueError(f"双版本复核不一致 {key}")
            row["extra"] = check
            if not common:
                row["stage"] = "counterexample"
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", choices=["main", *LOCK])
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    logger.remove()
    print(json.dumps(results_for(args.group, args.directory), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
