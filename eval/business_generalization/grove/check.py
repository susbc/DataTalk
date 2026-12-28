"""复核第十四阶段第二批独立题和同义改写的抽样、冻结版本及三套数据上的正负对照。"""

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
from eval.business_generalization.summit.check import CHANGES as PREVIOUS
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A181": ("orders_30d<4", "orders_30d<3"),
    "A182": ("orders_30d=0 THEN 1", "orders_30d>0 THEN 1"),
    "A183": ("PARTITION BY target_type ", ""),
    "A184": ("risk_level=1 THEN 1", "risk_level<=2 THEN 1"),
    "A185": ("balance DESC, account_no", "balance ASC, account_no"),
    "A186": ("a.account_status=1", "a.account_status=2"),
    "T181": ("fee_amount<5", "fee_amount<=5"),
    "T182": (" HAVING SUM(CASE WHEN trans_status=3 THEN 1 ELSE 0 END)>0", ""),
    "T183": ("MAX(balance_after) OVER", "MIN(balance_after) OVER"),
    "T184": ("ORDER BY successes DESC", "ORDER BY successes ASC"),
    "T185": ("LEFT JOIN daily", "JOIN daily"),
    "T186": ("t.opposite_account_no=r.account_no", "t.account_no=r.account_no"),
    "D181": (" AND refund_amount>0", ""),
    "D182": ("SUM(net_sales_amount)", "SUM(pay_amount)"),
    "D183": ("rank_no=1 THEN 1 ELSE 0 END) AS wins", "rank_no<=2 THEN 1 ELSE 0 END) AS wins"),
    "D184": ("create_time DESC", "create_time ASC"),
    "D185": ("SUM(total_pay_amount)", "SUM(total_net_amount)"),
    "D186": ("MIN(dt)", "MAX(dt)"),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "grove":
            break
        history.extend(cases_for(name))
    new, rewrites = cases_for("grove"), cases_for("grove_words")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(181, 187)]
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
    rng = Random(1415)
    chosen = {f"{domain}{n}" for domain in "ATD" for n in rng.sample(range(171, 177), 4)}
    selected = [c for c in cases_for("summit") if c["id"] in chosen]
    raw_ids = list(json.loads((HERE.parent / "grove_words.json").read_text(encoding="utf-8")))
    require(
        [c["id"] for c in selected] == raw_ids == [c["id"] for c in rewrites],
        "改写抽样或顺序异常",
    )
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "grove": (new, list(CHANGES.values())),
        "grove_words": (rewrites, [PREVIOUS[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../grove_words.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(
        hashes == json.loads((HERE / "sha256.json").read_text()), "第十四阶段第二批题库摘要不符"
    )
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
        digest(HERE.parent / "summit/check.py")
        == "13d41094baa8df532f783dcaba846d52a8bc11093612ab593ec0c86ca5217cda",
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
