"""python -m eval.business_v1 check | run DIRECTORY | score DIRECTORY"""

import argparse
import json
from collections import Counter
from pathlib import Path

from loguru import logger

from . import GROUPS, load_cases
from .score import load_answers, score


def controls(cases):
    """两版参考 SQL 都应通过，替换为错误常量后应全部失分。"""
    for positive in (True, False):
        answers = [
            dict(
                id=c["id"],
                sql=c["reference"] if positive else "SELECT -999999",
                valid=True,
                status="success",
            )
            for c in cases
        ]
        for row in score(cases, answers):
            expected = "correct" if positive else "mismatch"
            if row["stage"] != expected:
                raise ValueError(f"对照检查失败 {row['id']} {row['stage']}")
    print(f"{len(cases)} 题的正例、负例均符合预期")


def summarize(rows):
    print("分组          题数   双版本正确    正确率")
    for title, group in [
        ("全部", rows),
        *((name, [r for r in rows if r["id"][0] == p]) for p, name in GROUPS.items()),
        ("单表", [r for r in rows if len(r["tables"]) == 1]),
        ("跨表", [r for r in rows if len(r["tables"]) > 1]),
    ]:
        passed = sum(r["stage"] == "correct" for r in group)
        print(f"{title:<12} {len(group):>4} {passed:>8} {passed / len(group):>11.1%}")
    print(dict(Counter(r["stage"] for r in rows)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="校验题库和离线正负例")
    for name, help_text in (
        ("run", "本机生成、保存并评分，使用新目录"),
        ("score", "复核已有记录，不调用模型，不修改原始答案"),
    ):
        commands.add_parser(name, help=help_text).add_argument("directory", type=Path)
    args = parser.parse_args()
    logger.remove()
    cases = load_cases()
    if args.command in ("run", "check"):
        controls(cases)
    if args.command == "check":
        return
    if args.command == "run":
        from .generate import run

        run(cases, args.directory)
    results = score(cases, load_answers(args.directory, cases))
    output = args.directory / "scores.json"
    if output.exists():
        previous = json.loads(output.read_text())
        if previous != results:
            raise ValueError("复算与已保存的成绩不一致，原成绩已保留")
        print(f"逐题复核一致，共 {len(results)} 题")
    else:
        with output.open("x", encoding="utf-8") as stream:
            json.dump(results, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    summarize(results)


if __name__ == "__main__":
    main()
