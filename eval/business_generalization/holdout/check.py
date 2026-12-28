"""从项目根目录运行。校验冻结摘要、两组参考执行、评分和同结构反例。"""
from collections import Counter
from contextlib import ExitStack
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path.cwd()))
from eval.business_v1 import load_cases, dialect, digest
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _reference, _values, score

HERE = Path(__file__).resolve().parent
CHANGES = [
    ("rfm_score ASC", "rfm_score DESC"),
    ("support_tickets > 0", "support_tickets >= 0"),
    ("balance < 10000", "balance > 10000"),
    ("b.risk_level>=a.risk_level", "b.risk_level>a.risk_level"),
    ("opposite_account_no IS NOT NULL AND opposite_account_no<>'' AND ", ""),
    ("trans_amount<1000", "trans_amount<5000"),
    ("t.trans_status=3", "t.trans_status=2"),
    ("t.trans_type=2", "t.trans_type=1"),
    ("price DESC", "price ASC"),
    ("COUNT(DISTINCT dt)>=3", "COUNT(DISTINCT dt)>=4"),
    ("g.price>=50", "g.price<50"),
    ("'文具'", "'家居'"),
]


def require(test, label):
    if not test:
        raise ValueError(label)


def main():
    hashes = {name: digest(HERE / name) for name in ("cases.json", "check.py")}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "摘要不符")
    cases = json.loads((HERE / "cases.json").read_text())
    require([c["id"] for c in cases] == [f"{p}{n}" for p in "ATD" for n in range(61, 65)], "题号异常")
    original = load_cases()
    for k in ("question", "reference"):
        items = {c[k] for c in cases}
        require(len(items) == len(cases) and items.isdisjoint(c[k] for c in original), k)
    positive, negative = [], []
    with ExitStack() as stack:
        engines = {d: [stack.enter_context(fixture(d, v)) for v in (0, 1)] for d in ("mysql", "hive")}
        for c, (before, after) in zip(cases, CHANGES, strict=True):
            key = c["id"]
            left, right = [Counter(_values(_reference(c, *pair))) for pair in engines[dialect(key)]]
            require(left and right and left != right, key + " 两版结果")
            require(c["reference"].count(before) == 1, key + " 负例构造")
            answer = dict(id=key, sql=c["reference"], status="success", valid=True)
            positive.append(answer)
            negative.append(dict(answer, sql=c["reference"].replace(before, after)))
    for r in score(cases, positive):
        require(r["stage"] == "correct", r["id"] + " 正例评分")
    for r in score(cases, negative):
        require(all(c["stage"] == "mismatch" for c in r["checks"]), r["id"] + " 负例评分")
    print(json.dumps(dict(cases=len(cases), variants=2, distinct=12, positive_passed=12, negative_rejected=12, sha256=hashes)))


if __name__ == "__main__":
    main()
