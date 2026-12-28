"""复核第十二阶段独立题和同义改写的抽样、冻结版本及三套数据上的正负对照。"""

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
from eval.business_generalization.horizon.check import CHANGES as PREVIOUS
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A131": ("orders_30d>0", "orders_30d>=0"),
    "A132": ("is_churned=1", "is_churned=0"),
    "A133": ("COUNT(expire_time)", "COUNT(*)"),
    "A134": ("total_income-total_expense=", "total_income-total_expense<>"),
    "A135": ("risk_level DESC", "risk_level ASC"),
    "A136": ("b.target_type IN (1,2)", "b.target_type=1"),
    "T131": ("trans_amount<=3000", "trans_amount<3000"),
    "T132": ("fee_amount>0 THEN trans_amount", "fee_amount>0 THEN actual_amount"),
    "T133": ("WHERE cumulative>=1000", "WHERE cumulative>=10000"),
    "T134": ("t.trans_status=2", "t.trans_status=3"),
    "T135": ("d.channels>=2", "d.channels>=1"),
    "T136": ("r.account_no IS NULL", "r.account_no IS NOT NULL"),
    "D131": ("refund_amount>0", "refund_amount>=0"),
    "D132": ("SUM(total_net_amount)/SUM(total_order_cnt)", "AVG(total_net_amount/total_order_cnt)"),
    "D133": ("PARTITION BY province_name, dt", "PARTITION BY dt"),
    "D134": ("AND 1 PRECEDING", "AND CURRENT ROW"),
    "D135": ("MIN(o.create_time)", "MAX(o.create_time)"),
    "D136": ("SUM(refund_amount) AS amount", "MAX(refund_amount) AS amount"),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "skyline":
            break
        history.extend(cases_for(name))
    new, rewrites = cases_for("skyline"), cases_for("echoes12")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(131, 137)]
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
    rng = Random(512)
    chosen = {f"{domain}{n}" for domain in "ATD" for n in rng.sample(range(121, 127), 4)}
    selected = [c for c in cases_for("horizon") if c["id"] in chosen]
    require([c["id"] for c in selected] == [c["id"] for c in rewrites], "改写抽样或顺序异常")
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "skyline": (new, list(CHANGES.values())),
        "echoes12": (rewrites, [PREVIOUS[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../echoes12.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "第十二阶段题库摘要不符")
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
        digest(HERE.parent / "horizon/check.py")
        == "54eda07d803a49e4a8ad100fcc2f1f3b869b872aacaf454427f5b0d9a5de9c6a",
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
