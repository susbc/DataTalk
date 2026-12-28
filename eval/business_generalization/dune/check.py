"""复核第十三阶段第二批独立题和同义改写的抽样、冻结版本及三套数据上的正负对照。"""

from contextlib import ExitStack
import json
from pathlib import Path
from random import Random
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from eval.business_generalization import LOCK, cases_for
from eval.business_generalization.alternate.isolated import challenge
from eval.business_generalization.nextset.check import _check_group, require
from eval.business_generalization.reef.check import CHANGES as PREVIOUS
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A161": ("orders_30d<=8", "orders_30d<8"),
    "A162": ("support_tickets<=2", "support_tickets<2"),
    "A163": (" AND expire_time IS NOT NULL", ""),
    "A164": ("AVG(balance) OVER", "MAX(balance) OVER"),
    "A165": ("balance DESC", "balance ASC"),
    "A166": ("b.target_id=a.account_no", "b.target_id=a.user_id"),
    "T161": ("balance_after<1000", "actual_amount<1000"),
    "T162": ("fee_amount=0 THEN trans_amount", "fee_amount>0 THEN trans_amount"),
    "T163": ("total-pos AS later_count", "total-pos+1 AS later_count"),
    "T164": ("LEFT JOIN activity", "JOIN activity"),
    "T165": ("p.account_no=t.account_no", "p.account_no=t.opposite_account_no"),
    "T166": ("MIN(t.fee_amount)", "MAX(t.fee_amount)"),
    "D161": ("pay_amount>=30 AND ", ""),
    "D162": ("orders_in_month>=2 THEN spend", "orders_in_month>2 THEN spend"),
    "D163": ("city_code, total_pay_amount FROM", "city_code, total_net_amount AS total_pay_amount FROM"),
    "D164": ("cities>=2", "cities>2"),
    "D165": ("ORDER BY create_time, order_id", "ORDER BY create_time DESC, order_id DESC"),
    "D166": (
        "SUM(refund_amount) AS refunded FROM order_refund GROUP BY order_id",
        "refund_amount AS refunded FROM order_refund",
    ),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "dune":
            break
        history.extend(cases_for(name))
    new, rewrites = cases_for("dune"), cases_for("dune_words")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(161, 167)]
    require([c["id"] for c in new] == ids == list(CHANGES), "独立题与负例编号或顺序异常")
    require(set(ids).isdisjoint(c["id"] for c in history), "独立题号重复")
    refs = {c["reference"] for c in new}
    require(
        len(refs) == len(new) and refs.isdisjoint(c["reference"] for c in history),
        "独立题参考重复",
    )
    texts = {c["question"].strip() for c in new + rewrites}
    require(
        len(texts) == len(new) + len(rewrites)
        and "" not in texts
        and texts.isdisjoint(c["question"].strip() for c in history),
        "问句重复或为空",
    )
    rng = Random(1314)
    chosen = {f"{domain}{n}" for domain in "ATD" for n in rng.sample(range(151, 157), 4)}
    selected = [c for c in cases_for("reef") if c["id"] in chosen]
    raw_ids = list(json.loads((HERE.parent / "dune_words.json").read_text(encoding="utf-8")))
    require(
        [c["id"] for c in selected] == raw_ids == [c["id"] for c in rewrites],
        "改写抽样或顺序异常",
    )
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "dune": (new, list(CHANGES.values())),
        "dune_words": (rewrites, [PREVIOUS[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../dune_words.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "第十三阶段第二批题库摘要不符")
    require(
        digest(HERE.parent / "alternate/isolated.py")
        == "76d06293a3c926f5b4f731ac0f51c2b38524864c4ec4b0a47daf34da431aec77",
        "诊断数据版本不符",
    )
    require(
        digest(HERE.parent / "nextset/check.py")
        == "26b0aba357370bd927d91fef8062baf0c4e2ff151414d136cacbb5af266b6dd8",
        "三套数据校验方法变化",
    )
    require(
        digest(HERE.parent / "reef/check.py")
        == "5a4d8fb00c8bc3f22800cc6222c6446f5a2a6fb67212b7d1e16018b33c69b167",
        "改写原题负例变化",
    )
    batches = _inputs()
    with ExitStack() as stack:
        snapshots = {}
        for kind in ("mysql", "hive"):
            dbs = [stack.enter_context(fixture(kind, v)) for v in (0, 1)]
            dbs.append(stack.enter_context(challenge(kind)))
            snapshots[kind] = (dbs, _executor(dbs[-1][0]))
        summary = {
            name: _check_group(cases, changes, snapshots)
            for name, (cases, changes) in batches.items()
        }
    print(json.dumps(dict(**summary, sha256=hashes)))


if __name__ == "__main__":
    main()
