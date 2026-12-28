"""复核第十七阶段独立题和同义改写的抽样、冻结版本及三套数据上的正负对照。"""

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
from eval.business_generalization.pine.check import CHANGES as PINE
from eval.business_generalization.river.check import CHANGES as RIVER
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A241": ("support_tickets>=2", "support_tickets>2"),
    "A242": ("balance=0 OR", "balance=0 AND"),
    "A243": ("expire_time<'2027-01-02'", "expire_time<'2026-12-31'"),
    "A244": ("SUM(rfm_score*orders_30d)", "SUM(rfm_score)"),
    "A245": ("COUNT(DISTINCT risk_level)>1", "COUNT(DISTINCT risk_level)>=1"),
    "A246": ("b.target_id=a.user_id", "b.target_id=a.account_no"),
    "A247": ("b.risk_level>a.risk_level", "b.risk_level>=a.risk_level"),
    "A248": ("event_date DESC,user_id DESC", "event_date,user_id"),
    "A249": ("1 PRECEDING", "CURRENT ROW"),
    "A250": ("b.target_id=a.account_no", "b.target_id=a.user_id"),
    "T241": ("fee_amount>0", "fee_amount=0"),
    "T242": ("trans_amount>=1000", "trans_amount>1000"),
    "T243": ("COUNT(DISTINCT account_no)", "COUNT(*)"),
    "T244": ("HAVING COUNT(DISTINCT account_no)>=2", "HAVING COUNT(DISTINCT account_no)>2"),
    "T245": ("THEN a.balance END) AS active_avg", "THEN a.balance ELSE 0 END) AS active_avg"),
    "T246": ("PARTITION BY trans_type, currency_code", "PARTITION BY currency_code"),
    "T247": ("trans_type IN (3,4)", "trans_type=3"),
    "T248": ("2 PRECEDING", "1 PRECEDING"),
    "T249": ("PARTITION BY open_channel ", ""),
    "T250": ("IS NOT NULL OR b.target_id", "IS NOT NULL AND b.target_id"),
    "D241": ("day_order_cnt>=2", "day_order_cnt>2"),
    "D242": ("refund_amount>0", "refund_amount>=0"),
    "D243": ("/SUM(total_pay_amount)", "/SUM(total_net_amount)"),
    "D244": ("MIN(pay_amount)<50", "MIN(pay_amount)>=50"),
    "D245": ("SELECT DISTINCT user_id", "SELECT user_id"),
    "D246": ("r.refund_days>=2 THEN o.pay_amount", "r.refund_days>=1 THEN o.pay_amount"),
    "D247": (
        "city_net_sales*global_order_cnt>global_net_sales",
        "city_net_sales*global_order_cnt>=global_net_sales",
    ),
    "D248": ("SUM(net_sales_amount)", "SUM(pay_amount)"),
    "D249": ("THEN b.pay_amount", "THEN a.pay_amount"),
    "D250": ("LEFT JOIN refunded", "INNER JOIN refunded"),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "meadow":
            break
        history.extend(cases_for(name))
    require(len(history) == 684, "历史题数量不符")
    new, rewrites = cases_for("meadow"), cases_for("meadow_words")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(241, 251)]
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
    rng = Random(1701)
    selected = []
    skip = {c["id"] for c in cases_for("river_words")}
    for prefix in "ATD":
        for group in ("pine", "river"):
            pool = [
                c for c in cases_for(group) if c["id"].startswith(prefix) and c["id"] not in skip
            ]
            selected.extend(sorted(rng.sample(pool, 3), key=lambda c: c["id"]))
    previous = {**PINE, **RIVER}
    raw_ids = list(json.loads((HERE.parent / "meadow_words.json").read_text(encoding="utf-8")))
    require(
        [c["id"] for c in selected] == raw_ids == [c["id"] for c in rewrites],
        "改写抽样或顺序异常",
    )
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "meadow": (new, list(CHANGES.values())),
        "meadow_words": (rewrites, [previous[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../meadow_words.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(
        hashes == json.loads((HERE / "sha256.json").read_text()),
        "第十七阶段题库摘要不符",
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
        digest(HERE.parent / "pine/check.py")
        == "592920fe30923e27946d11a02ccfdac3b71ecf215b70c4349d112fe9991127a5",
        "pine 改写原题负例变化",
    )
    require(
        digest(HERE.parent / "river/check.py")
        == "c92af145c32b8751957dc7a919fec4f8c51b08bb790ac27e94bf149abb686ea3",
        "river 改写原题负例变化",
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
