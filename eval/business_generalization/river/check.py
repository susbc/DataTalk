"""复核第十六阶段第二批独立题和同义改写的抽样、冻结版本及三套数据上的正负对照。"""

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
from eval.business_generalization.pine.check import CHANGES as PINE
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A231": ("support_tickets>=1", "support_tickets>1"),
    "A232": ("risk_level=3", "risk_level=2"),
    "A233": ("balance>total_expense", "balance>=total_expense"),
    "A234": ("is_churned=0", "is_churned=1"),
    "A235": ("COUNT(DISTINCT open_channel) AS channels", "COUNT(*) AS channels"),
    "A236": ("b.target_type=1", "b.target_type=2"),
    "A237": ("PARTITION BY is_churned", "PARTITION BY orders_30d"),
    "A238": ("PARTITION BY block_scene ", ""),
    "A239": ("tier<=3", "tier<=2"),
    "A240": ("a.account_no=n.target_id", "a.user_id=n.target_id"),
    "T231": ("trans_type=1", "trans_type=2"),
    "T232": ("IN (1,3)", "IN (1,2)"),
    "T233": ("COUNT(DISTINCT trans_type)", "COUNT(*)"),
    "T234": ("deposits-withdrawals", "withdrawals-deposits"),
    "T235": ("AVG(1.0*fee_amount/trans_amount)", "1.0*SUM(fee_amount)/SUM(trans_amount)"),
    "T236": ("LEFT JOIN", "INNER JOIN"),
    "T237": ("r.balance>=t.trans_amount", "r.balance<t.trans_amount"),
    "T238": ("trans_type=1 AND deposits=1", "trans_type=2 AND deposits=1"),
    "T239": ("HAVING SUM(fee_amount)>0", "HAVING SUM(fee_amount)>=0"),
    "T240": ("target_type=1", "target_type=2"),
    "D231": ("city_code='C1'", "city_code='C2'"),
    "D232": ("dt>first_order_date", "dt>=first_order_date"),
    "D233": ("AVG(pay_amount)", "AVG(net_sales_amount)"),
    "D234": ("net_sales_amount>100 THEN 1", "net_sales_amount>50 THEN 1"),
    "D235": ("COUNT(DISTINCT o.goods_id) AS items", "COUNT(*) AS items"),
    "D236": ("o.dt=r.dt", "o.dt<r.dt"),
    "D237": ("MAX(global_order_cnt) AS orders", "SUM(global_order_cnt) AS orders"),
    "D238": ("HAVING COUNT(DISTINCT user_id)>=2", "HAVING COUNT(DISTINCT user_id)>=1"),
    "D239": ("PARTITION BY goods_id, user_id", "PARTITION BY user_id"),
    "D240": ("r.parts>=2 THEN 1", "r.parts>=2 THEN r.parts"),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "river":
            break
        history.extend(cases_for(name))
    require(len(history) == 636, "历史题数量不符")
    new, rewrites = cases_for("river"), cases_for("river_words")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(231, 241)]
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
    rng = Random(1617)
    selected = []
    skip = {c["id"] for source in ("maple_words", "pine_words") for c in cases_for(source)}
    for prefix in "ATD":
        for group in ("cedar", "maple", "pine"):
            pool = [
                c for c in cases_for(group) if c["id"].startswith(prefix) and c["id"] not in skip
            ]
            selected.extend(sorted(rng.sample(pool, 2), key=lambda c: c["id"]))
    previous = {**CEDAR, **MAPLE, **PINE}
    raw_ids = list(json.loads((HERE.parent / "river_words.json").read_text(encoding="utf-8")))
    require(
        [c["id"] for c in selected] == raw_ids == [c["id"] for c in rewrites],
        "改写抽样或顺序异常",
    )
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "river": (new, list(CHANGES.values())),
        "river_words": (rewrites, [previous[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../river_words.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(
        hashes == json.loads((HERE / "sha256.json").read_text()), "第十六阶段第二批题库摘要不符"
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
    require(
        digest(HERE.parent / "maple/check.py")
        == "deba07cf187f4102b70316c95001df71f47dbf26a868eb0154972e9c28ef2f0a",
        "第二批改写原题负例变化",
    )
    require(
        digest(HERE.parent / "pine/check.py")
        == "592920fe30923e27946d11a02ccfdac3b71ecf215b70c4349d112fe9991127a5",
        "第三批改写原题负例变化",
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
