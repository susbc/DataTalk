"""核对新留出题及改写题的冻结版本和三套内存数据上的语义对照。"""

from collections import Counter
from contextlib import ExitStack
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from eval.business_generalization import cases_for
from eval.business_generalization.alternate.isolated import challenge
from eval.business_generalization.fresh.check import CHANGES as FRESH_CHANGES
from eval.business_v1 import dialect, digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _check, _executor, _reference, _translation, _values, score

HERE = Path(__file__).resolve().parent
CHANGES = [
    ("with_tickets-without_tickets", "without_tickets-with_tickets"),
    ("PARTITION BY is_churned ", ""),
    ("risk_level=3", "risk_level=1"),
    ("frozen_balance>0", "frozen_balance>=0"),
    ("risk_level=1", "risk_level<>1"),
    ("AND EXISTS", "AND NOT EXISTS"),
    ("MIN(CASE WHEN fee_amount>0 THEN fee_amount END)", "MIN(fee_amount)"),
    ("trans_status=3", "trans_status=2"),
    ("WHERE fee_amount>0", "WHERE fee_amount=0"),
    ("NOT EXISTS", "EXISTS"),
    ("p.balance-r.balance", "r.balance-p.balance"),
    ("LEFT JOIN risk_blacklist", "INNER JOIN risk_blacklist"),
    ("AVG(buyer_cnt)", "SUM(buyer_cnt)"),
    ("/SUM(g.price) AS discount_rate", "/SUM(o.pay_amount) AS discount_rate"),
    (
        "SUM(CASE WHEN r.parts>=2 THEN 1 ELSE 0 END)",
        "SUM(CASE WHEN r.parts>=2 THEN r.parts ELSE 0 END)",
    ),
    ("day_order_cnt DESC, day_pay_amount DESC", "day_order_cnt ASC, day_pay_amount ASC"),
    ("ELSE 0 END)=0", "ELSE 0 END)>0"),
    ("MIN(n.create_time)", "MAX(n.create_time)"),
]


def require(ok, label):
    if not ok:
        raise ValueError(label)


def _inputs():
    original = load_cases()
    for name in ("variants", "holdout", "blind", "unseen", "reworded", "fresh", "novel"):
        original.extend(cases_for(name))
    new = cases_for("nextset")
    rewritten = cases_for("nextwords")
    require(
        [c["id"] for c in new] == [f"{p}{n}" for p in "ATD" for n in range(101, 107)],
        "独立题编号或顺序异常",
    )
    require(Counter(c["id"][0] for c in rewritten) == dict.fromkeys("ATD", 4), "改写分组异常")
    require({c["id"] for c in new}.isdisjoint(c["id"] for c in original), "独立题号重复")
    require(
        {c["reference"] for c in new}.isdisjoint(c["reference"] for c in original)
        and len({c["reference"] for c in new}) == len(new),
        "独立题参考重复",
    )
    texts = {c["question"].strip() for c in new + rewritten}
    require(
        len(texts) == len(new) + len(rewritten)
        and "" not in texts
        and texts.isdisjoint(c["question"].strip() for c in original),
        "问句重复或为空",
    )
    # 改写保持原组顺序并复用相同的语义负例，不能改变参考、投影或排序。
    fresh = cases_for("fresh")
    by_key = {c["id"]: change for c, change in zip(fresh, FRESH_CHANGES, strict=True)}
    selected = [c for c in fresh if c["id"] in {r["id"] for r in rewritten}]
    for src, dst in zip(selected, rewritten, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "nextset": (new, CHANGES),
        "nextwords": (rewritten, [by_key[c["id"]] for c in rewritten]),
    }


def _check_group(cases, changes, snapshots):
    positive, negative = [], []
    for case, (before, after) in zip(cases, changes, strict=True):
        key, ref = case["id"], case["reference"]
        kind = dialect(key)
        dbs, extra_engine = snapshots[kind]
        rows = [Counter(_values(_reference(case, *pair))) for pair in dbs]
        require(all(rows) and rows[0] != rows[1] and rows[2] not in rows[:2], key + " 数据区分度")
        require(ref.count(before) == 1, key + " 负例构造")
        wrong = ref.replace(before, after)
        answer = dict(id=key, sql=ref, status="success", valid=True)
        positive.append(answer)
        negative.append(dict(answer, sql=wrong))
        for sql, expected in ((ref, "correct"), (wrong, "mismatch")):
            converted = _translation(sql, kind)
            require(converted, key + " 方言转换")
            result, _ = _check(case, converted, extra_engine, dbs[-1][1])
            require(result["stage"] == expected, key + " 第三套数据 " + expected)
    for answers, expected in ((positive, "correct"), (negative, "mismatch")):
        for row in score(cases, answers):
            checks = row.get("checks", ())
            require(
                len(checks) == 2
                and row["stage"] == expected
                and all(c["stage"] == expected for c in checks),
                row["id"] + " " + expected,
            )
    return dict(
        cases=len(cases),
        variants=2,
        supplemental=1,
        distinct=len(cases),
        positive_passed=len(positive),
        negative_rejected=len(negative),
    )


def main():
    hashes = {name: digest(HERE / name) for name in ("cases.json", "check.py")}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "留出文件摘要不符")
    require(
        digest(HERE.parent / "alternate/isolated.py")
        == "76d06293a3c926f5b4f731ac0f51c2b38524864c4ec4b0a47daf34da431aec77",
        "诊断数据版本不符",
    )
    inputs = _inputs()
    with ExitStack() as stack:
        snapshots = {}
        for kind in ("mysql", "hive"):
            dbs = [stack.enter_context(fixture(kind, v)) for v in (0, 1)]
            dbs.append(stack.enter_context(challenge(kind)))
            snapshots[kind] = (dbs, _executor(dbs[-1][0]))
        summaries = {
            name: _check_group(cases, changes, snapshots)
            for name, (cases, changes) in inputs.items()
        }
    print(json.dumps(dict(**summaries, sha256=hashes)))


if __name__ == "__main__":
    main()
