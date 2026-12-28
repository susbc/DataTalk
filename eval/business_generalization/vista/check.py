"""第十一阶段独立题和改写题的完整性、三套数据及语义负例校验。"""

from collections import Counter
from contextlib import ExitStack
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from eval.business_generalization import LOCK, cases_for
from eval.business_generalization.alternate.isolated import challenge
from eval.business_generalization.nextset.check import CHANGES as PREVIOUS
from eval.business_generalization.nextset.check import _check_group, require
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A111": ("support_tickets<=1", "support_tickets<1"),
    "A112": ("1.0*SUM(CASE WHEN support_tickets>=2", "1.0*SUM(CASE WHEN support_tickets>2"),
    "A113": ("expire_time IS NULL", "expire_time IS NOT NULL"),
    "A114": ("MIN(CASE WHEN balance>0 THEN balance END)", "MIN(balance)"),
    "A115": ("create_time, account_no ROWS", "create_time, account_no DESC ROWS"),
    "A116": ("b.target_id IS NULL", "b.target_id IS NOT NULL"),
    "T111": ("trans_type=2", "trans_type=3"),
    "T112": ("fee_amount>0", "fee_amount>=0"),
    "T113": ("fee_amount>prior_fee", "fee_amount<prior_fee"),
    "T114": ("LEFT JOIN transaction_record", "JOIN transaction_record"),
    "T115": ("SUM(t.trans_amount)", "SUM(t.actual_amount)"),
    "T116": ("NOT EXISTS", "EXISTS"),
    "D111": ("total_net_amount>100", "total_net_amount<=100"),
    "D112": ("AVG(order_cnt)", "SUM(order_cnt)"),
    "D113": ("stat_date ASC", "stat_date DESC"),
    "D114": (
        "COUNT(DISTINCT r.order_id) AS refund_orders",
        "COUNT(r.refund_id) AS refund_orders",
    ),
    "D115": ("ELSE 0 END)=0", "ELSE 0 END)>0"),
    "D116": ("COUNT(DISTINCT dt) AS active_days", "COUNT(*) AS active_days"),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "vista":
            break
        history.extend(cases_for(name))
    new, rewrites = cases_for("vista"), cases_for("echoes")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(111, 117)]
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
    require(Counter(c["id"][0] for c in rewrites) == dict.fromkeys("ATD", 4), "改写分组异常")
    source = cases_for("nextset")
    contrasts = {c["id"]: change for c, change in zip(source, PREVIOUS, strict=True)}
    chosen = {r["id"] for r in rewrites}
    selected = [c for c in source if c["id"] in chosen]
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "vista": (new, list(CHANGES.values())),
        "echoes": (rewrites, [contrasts[c["id"]] for c in rewrites]),
    }


def main():
    hashes = {name: digest(HERE / name) for name in ("cases.json", "check.py", "../echoes.json")}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "第十一阶段题库摘要不符")
    require(
        digest(HERE.parent / "alternate/isolated.py")
        == "76d06293a3c926f5b4f731ac0f51c2b38524864c4ec4b0a47daf34da431aec77",
        "诊断数据版本不符",
    )
    require(
        digest(HERE.parent / "nextset/check.py")
        == "26b0aba357370bd927d91fef8062baf0c4e2ff151414d136cacbb5af266b6dd8",
        "上一阶段负例或校验方法发生变化",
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
