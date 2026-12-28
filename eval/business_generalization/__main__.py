"""python -m eval.business_generalization check | run GROUP DIRECTORY | score GROUP DIRECTORY"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

from loguru import logger

from eval.business_v1.__main__ import controls
from eval.business_v1.score import load_answers, score

from . import LOCK, cases_for


def verify(group, directory):
    cases = cases_for(group)
    metadata = json.loads((directory / "run.json").read_text(encoding="utf-8"))
    questions = [(c["id"], c["question"]) for c in cases]
    if hashlib.sha256(json.dumps(questions, sort_keys=True).encode()).hexdigest() != metadata["questions"]:
        raise ValueError("问句摘要不匹配，禁止混用原题和改写题的答案")
    rows = score(cases, load_answers(directory, cases))
    counts = Counter(row["stage"] for row in rows)
    print(f"{group} 通过 {counts['correct']}/{len(rows)}，各阶段 {dict(counts)}")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    actions.add_parser("check", help="各组参考答案及负对照自检")
    for name in ("run", "score"):
        command = actions.add_parser(name)
        command.add_argument("group", choices=list(LOCK))
        command.add_argument("directory", type=Path)
    args = parser.parse_args()
    logger.remove()
    if args.command == "check":
        from .blind.check import main as check_blind
        from .cedar.check import main as check_cedar
        from .dune.check import main as check_dune
        from .fresh.check import main as check_fresh
        from .grove.check import main as check_grove
        from .harbor.check import main as check_harbor
        from .holdout.check import main as check_holdout
        from .horizon.check import main as check_horizon
        from .maple.check import main as check_maple
        from .meadow.check import main as check_meadow
        from .nextset.check import main as check_nextset
        from .orchard.check import main as check_orchard
        from .pine.check import main as check_pine
        from .reef.check import main as check_reef
        from .river.check import main as check_river
        from .skyline.check import main as check_skyline
        from .summit.check import main as check_summit
        from .unseen.check import main as check_unseen
        from .vista.check import main as check_vista

        for group in LOCK:
            controls(cases_for(group))
        check_holdout()
        check_blind()
        check_unseen()
        check_fresh()
        check_nextset()
        check_vista()
        check_horizon()
        check_skyline()
        check_harbor()
        check_reef()
        check_dune()
        check_summit()
        check_grove()
        check_cedar()
        check_maple()
        check_pine()
        check_river()
        check_meadow()
        check_orchard()
        return
    if args.command == "run":
        from eval.business_v1.generate import run

        cases = cases_for(args.group)
        controls(cases)
        run(cases, args.directory)
    rows = verify(args.group, args.directory)
    output = args.directory / "scores.json"
    if args.command == "run":
        with output.open("x", encoding="utf-8") as stream:
            json.dump(rows, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    elif rows != json.loads(output.read_text(encoding="utf-8")):
        raise ValueError("逐题复算与保存成绩不一致，原成绩已保留")


if __name__ == "__main__":
    main()
