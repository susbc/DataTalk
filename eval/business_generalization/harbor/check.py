"""复核第十二阶段第二批独立题和同义改写的抽样、冻结版本及三套数据上的正负对照。"""

from contextlib import ExitStack
import json
from pathlib import Path
from random import Random
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from eval.business_generalization import LOCK, cases_for
from eval.business_generalization.alternate.isolated import challenge
from eval.business_generalization.horizon.check import CHANGES as PREVIOUS
from eval.business_generalization.nextset.check import _check_group, require
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A141": ("support_tickets>0", "support_tickets>=0"),
    "A142": ("m.loss_rate>o.total_rate", "m.loss_rate<o.total_rate"),
    "A143": ("PARTITION BY block_scene ", ""),
    "A144": ("balance>0 THEN 1", "balance>=0 THEN 1"),
    "A145": ("running_funds-balance<0.8", "running_funds<0.8"),
    "A146": ("b.target_type=2 AND b.target_id=a.account_no", "b.target_type=2 AND b.target_id=a.user_id"),
    "T141": ("trans_status=3", "trans_status<>3"),
    "T142": ("out_trans_no IS NULL OR out_trans_no='' THEN 1", "out_trans_no='' THEN 1"),
    "T143": ("COUNT(*)>=2", "COUNT(*)>=1"),
    "T144": ("a.risk_level IN (2,3)", "a.risk_level=3"),
    "T145": ("ORDER BY uses_count DESC", "ORDER BY uses_count ASC"),
    "T146": ("received-sent AS net_inflow", "sent-received AS net_inflow"),
    "D141": ("order_cnt=buyer_cnt", "order_cnt>=buyer_cnt"),
    "D142": ("SUM(pay_amount)", "SUM(net_sales_amount)"),
    "D143": ("2 PRECEDING", "1 PRECEDING"),
    "D144": ("WHERE goods_id=prev_goods", "WHERE goods_id<>prev_goods"),
    "D145": ("LEFT JOIN user_order", "INNER JOIN user_order"),
    "D146": ("ORDER BY create_time, order_id", "ORDER BY create_time DESC, order_id"),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "harbor":
            break
        history.extend(cases_for(name))
    new, rewrites = cases_for("harbor"), cases_for("harbor_words")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(141, 147)]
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
    rng = Random(8521)
    chosen = {f"{domain}{n}" for domain in "ATD" for n in rng.sample(range(121, 127), 4)}
    selected = [c for c in cases_for("horizon") if c["id"] in chosen]
    require([c["id"] for c in selected] == [c["id"] for c in rewrites], "改写抽样或顺序异常")
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "harbor": (new, list(CHANGES.values())),
        "harbor_words": (rewrites, [PREVIOUS[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../harbor_words.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "第十二阶段第二批题库摘要不符")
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
