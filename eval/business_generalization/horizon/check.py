"""复核第二批独立题和同义改写的抽样、冻结版本及三套数据上的正负对照。"""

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
from eval.business_generalization.vista.check import CHANGES as PREVIOUS
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A121": ("orders_30d<=1", "orders_30d<1"),
    "A122": ("MIN(rfm_score)", "AVG(rfm_score)"),
    "A123": ("target_type<>1", "target_type=1"),
    "A124": ("risk_level=1", "risk_level=2"),
    "A125": ("b.balance>a.balance", "b.balance>=a.balance"),
    "A126": ("a.risk_level=b.risk_level", "a.risk_level<>b.risk_level"),
    "T121": ("pay_channel='unionpay'", "pay_channel='alipay'"),
    "T122": ("trans_type IN (1,2)", "trans_type=1"),
    "T123": ("tier<=2", "tier=1"),
    "T124": ("t.fee_amount>a.frozen_balance", "t.fee_amount>=a.frozen_balance"),
    "T125": ("MAX(CASE WHEN trans_status=2", "MAX(CASE WHEN trans_status IN (2,3)"),
    "T126": ("ELSE -trans_amount", "ELSE trans_amount"),
    "D121": ("refund_amount>=10", "refund_amount<10"),
    "D122": ("SUM(refund_amount)/SUM(pay_amount)", "AVG(refund_amount/NULLIF(pay_amount,0))"),
    "D123": ("net_sales_amount=0", "refund_amount>0"),
    "D124": ("ORDER BY pay_amount DESC", "ORDER BY pay_amount ASC"),
    "D125": ("day_pay_amount<prior_amount", "day_pay_amount>prior_amount"),
    "D126": ("SUM(r.refund_amount) AS refunded", "MAX(r.refund_amount) AS refunded"),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "horizon":
            break
        history.extend(cases_for(name))
    new, rewrites = cases_for("horizon"), cases_for("alternate_words")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(121, 127)]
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
    rng = Random(137)
    chosen = {f"{domain}{n}" for domain in "ATD" for n in rng.sample(range(111, 117), 4)}
    selected = [c for c in cases_for("vista") if c["id"] in chosen]
    require([c["id"] for c in selected] == [c["id"] for c in rewrites], "改写抽样或顺序异常")
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "horizon": (new, list(CHANGES.values())),
        "alternate_words": (rewrites, [PREVIOUS[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../alternate_words.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "第二批题库摘要不符")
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
        digest(HERE.parent / "vista/check.py")
        == "213da8c711c589e19033aab07f6878e7d2443299420fae624b005b269652cf03",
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
