"""复核第十六阶段独立题和同义改写的抽样、冻结版本及三套数据上的正负对照。"""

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
from eval.business_generalization.cedar.check import CHANGES as CEDAR
from eval.business_generalization.maple.check import CHANGES as MAPLE
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A221": ("support_tickets=0", "support_tickets>0"),
    "A222": ("open_channel='PC'", "open_channel='APP'"),
    "A223": ("block_scene='转账'", "block_scene='提现'"),
    "A224": (
        "support_tickets>=orders_30d THEN 1 ELSE 0 END) AS qualifying",
        "support_tickets<orders_30d THEN 1 ELSE 0 END) AS qualifying",
    ),
    "A225": ("balance>=10000", "balance<10000"),
    "A226": ("b.target_type=1", "b.target_type=2"),
    "A227": ("PARTITION BY SUBSTR(event_date,1,7)", "PARTITION BY is_churned"),
    "A228": ("SUM(support_tickets)", "COUNT(support_tickets)"),
    "A229": ("PARTITION BY listed, currency_code", "PARTITION BY currency_code"),
    "A230": ("x.balance-y.balance", "y.balance-x.balance"),
    "T221": ("fee_amount=0", "fee_amount>0"),
    "T222": ("trans_type=3", "trans_type=4"),
    "T223": ("MAX(trans_amount)", "MAX(actual_amount)"),
    "T224": ("COUNT(DISTINCT account_no)", "COUNT(*)"),
    "T225": ("fee_amount=0", "fee_amount>0"),
    "T226": ("SUM(t.trans_amount)", "SUM(t.actual_amount)"),
    "T227": ("LEFT JOIN", "INNER JOIN"),
    "T228": ("fee_amount>mean_fee", "fee_amount<mean_fee"),
    "T229": ("PARTITION BY pay_channel, currency_code", "PARTITION BY currency_code"),
    "T230": ("t.trans_type=3", "t.trans_type=4"),
    "D221": ("BETWEEN 30 AND 50", "BETWEEN 30 AND 40"),
    "D222": ("refund_amount<=10", "refund_amount>10"),
    "D223": ("SUM(total_order_cnt)", "COUNT(total_order_cnt)"),
    "D224": ("pay_amount>30*buyer_cnt", "pay_amount>30"),
    "D225": (
        "refund_amount=pay_amount THEN 1 ELSE 0 END) AS fully_refunded",
        "refund_amount>0 THEN 1 ELSE 0 END) AS fully_refunded",
    ),
    "D226": ("g.goods_name='笔记本'", "g.goods_name='铅笔'"),
    "D227": ("COUNT(*)>=2", "COUNT(*)>=1"),
    "D228": ("3*pay_amount>day_paid", "2*pay_amount>day_paid"),
    "D229": (
        "AVG(total_net_amount) OVER (PARTITION BY city_code)",
        "MAX(total_net_amount) OVER (PARTITION BY city_code)",
    ),
    "D230": ("pay_amount>prev_payment", "pay_amount<prev_payment"),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "pine":
            break
        history.extend(cases_for(name))
    require(len(history) == 588, "历史题数量不符")
    new, rewrites = cases_for("pine"), cases_for("pine_words")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(221, 231)]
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
    # 各域分来源抽取，跳过之前改写过的题，域内保留原题顺序。
    rng = Random(1616)
    selected = []
    skip = {c["id"] for c in cases_for("maple_words")}
    for prefix in "ATD":
        for group in ("cedar", "maple"):
            pool = [
                c for c in cases_for(group) if c["id"].startswith(prefix) and c["id"] not in skip
            ]
            selected.extend(sorted(rng.sample(pool, 3), key=lambda c: c["id"]))
    previous = {**CEDAR, **MAPLE}
    raw_ids = list(json.loads((HERE.parent / "pine_words.json").read_text(encoding="utf-8")))
    require(
        [c["id"] for c in selected] == raw_ids == [c["id"] for c in rewrites],
        "改写抽样或顺序异常",
    )
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "pine": (new, list(CHANGES.values())),
        "pine_words": (rewrites, [previous[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../pine_words.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "第十六阶段题库摘要不符")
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
        digest(HERE.parent / "cedar/check.py")
        == "3c5aa59ed460971879aecbfe325b1d4ac744a1d632c3e09a3e0cd7f8fe7e9cc2",
        "改写原题负例变化",
    )
    require(
        digest(HERE.parent / "maple/check.py")
        == "deba07cf187f4102b70316c95001df71f47dbf26a868eb0154972e9c28ef2f0a",
        "第二批改写原题负例变化",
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
