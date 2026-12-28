"""复核第十五阶段第二批独立题和同义改写的抽样、冻结版本及三套数据上的正负对照。"""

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
from eval.business_generalization.cedar.check import CHANGES as PREVIOUS
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A211": ("orders_30d>0", "orders_30d>=0"),
    "A212": ("COUNT(DISTINCT currency_code)", "COUNT(currency_code)"),
    "A213": ("1.0*COUNT(*)/COUNT(DISTINCT SUBSTR(create_time,1,10))", "1.0*COUNT(*)/COUNT(*)"),
    "A214": ("b.target_id=a.account_no", "b.target_id=a.user_id"),
    "A215": ("PARTITION BY is_churned", ""),
    "A216": ("PARTITION BY open_channel, currency_code", "PARTITION BY currency_code"),
    "T211": (" AND trans_type NOT IN (3,4)", ""),
    "T212": ("trans_status=3", "trans_status=2"),
    "T213": ("COUNT(DISTINCT a.account_no)", "COUNT(a.account_no)"),
    "T214": ("trans_type=2", "trans_type=1"),
    "T215": ("closing-opening", "opening-closing"),
    "T216": ("t.opposite_account_no=r.account_no", "t.account_no=r.account_no"),
    "D211": (" AND refund_amount=0", ""),
    "D212": ("AVG(total_net_amount)", "AVG(total_pay_amount)"),
    "D213": ("r.refund_amount>0.3*o.pay_amount", "r.refund_amount>0.5*o.pay_amount"),
    "D214": (" HAVING COUNT(DISTINCT city_code)>=2", ""),
    "D215": (" AND net_sales_amount>later_net", ""),
    "D216": ("s.personal>=0.4*s.total_paid", "s.personal>0.5*s.total_paid"),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "maple":
            break
        history.extend(cases_for(name))
    new, rewrites = cases_for("maple"), cases_for("maple_words")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(211, 217)]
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
    rng = Random(1515)
    chosen = {f"{domain}{n}" for domain in "ATD" for n in rng.sample(range(191, 203), 4)}
    selected = [c for c in cases_for("cedar") if c["id"] in chosen]
    raw_ids = list(json.loads((HERE.parent / "maple_words.json").read_text(encoding="utf-8")))
    require(
        [c["id"] for c in selected] == raw_ids == [c["id"] for c in rewrites],
        "改写抽样或顺序异常",
    )
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "maple": (new, list(CHANGES.values())),
        "maple_words": (rewrites, [PREVIOUS[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../maple_words.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(
        hashes == json.loads((HERE / "sha256.json").read_text()), "第十五阶段第二批题库摘要不符"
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
        digest(HERE.parent / "cedar/check.py")
        == "3c5aa59ed460971879aecbfe325b1d4ac744a1d632c3e09a3e0cd7f8fe7e9cc2",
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
