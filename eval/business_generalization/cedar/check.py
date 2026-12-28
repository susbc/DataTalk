"""检查第十五阶段独立题和改写题的冻结版本、原题对应关系及三套数据上的正负对照。"""

from contextlib import ExitStack
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from eval.business_generalization import LOCK, cases_for
from eval.business_generalization.alternate.isolated import challenge
from eval.business_generalization.grove.check import CHANGES as GROVE
from eval.business_generalization.nextset.check import _check_group, require
from eval.business_generalization.summit.check import CHANGES as SUMMIT
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A191": ("2025-04-01", "2025-05-01"),
    "A192": ("SUBSTR(event_date,1,7)", "event_date"),
    "A193": ("balance>0", "balance>=0"),
    "A194": ("('提现','转账')", "('转账')"),
    "A195": ("THEN 0 ELSE", "THEN rfm_score-5*support_tickets ELSE"),
    "A196": ("expire_time<'2027-01-01'", "expire_time<'2026-12-31'"),
    "A197": ("THEN balance-1000", "THEN balance"),
    "A198": ("target_type=1", "target_type=2"),
    "A199": ("2 PRECEDING", "1 PRECEDING"),
    "A200": ("avg_orders-previous_avg", "previous_avg-avg_orders"),
    "A201": ("MIN(gap) OVER", "MAX(gap) OVER"),
    "A202": ("ORDER BY ABS(x.balance-y.balance),", "ORDER BY ABS(x.balance-y.balance) DESC,"),
    "T191": ("WHERE is_deleted=0", "WHERE is_deleted=0 AND trans_status=2"),
    "T192": ("actual_amount", "trans_amount"),
    "T193": ("AVG(actual_amount)", "AVG(trans_amount)"),
    "T194": ("HAVING COUNT(*)>=3", "HAVING COUNT(*)>=1"),
    "T195": ("THEN fee_amount-5", "THEN fee_amount"),
    "T196": ("outgoing_fee-incoming_fee", "incoming_fee-outgoing_fee"),
    "T197": ("MAX(a.balance-t.balance_after)", "MAX(t.balance_after)"),
    "T198": ("b.target_type=1", "b.target_type=2"),
    "T199": ("MAX(amount) OVER", "MIN(amount) OVER"),
    "T200": ("PARTITION BY account_no ", ""),
    "T201": ("t.create_time, t.trans_no", "t.create_time DESC, t.trans_no DESC"),
    "T202": (" UNION ALL SELECT recipient AS owner_no, payer AS peer_no FROM transfers", ""),
    "D191": ("pay_amount>0 AND pay_amount<20", "pay_amount>0 AND pay_amount<10"),
    "D192": ("LIKE '小%'", "LIKE '%小'"),
    "D193": ("AVG(refund_amount)", "SUM(refund_amount)"),
    "D194": ("COUNT(DISTINCT user_id)", "COUNT(user_id)"),
    "D195": ("o.pay_amount<=0.8*g.price", "o.pay_amount<g.price"),
    "D196": ("AVG(CASE WHEN dt>first_order_date", "AVG(CASE WHEN dt>=first_order_date"),
    "D197": ("female_net-male_net", "male_net-female_net"),
    "D198": ("MAX(category_buyer_cnt)", "SUM(category_buyer_cnt)"),
    "D199": ("2*pos<=buyers+1 THEN 1", "2*pos<=buyers THEN 1"),
    "D200": ("COUNT(DISTINCT o.order_id)", "COUNT(o.order_id)"),
    "D201": ("PARTITION BY user_id, goods_id", "PARTITION BY goods_id"),
    "D202": ("SUM(payments-refunds) OVER", "SUM(payments) OVER"),
}


def _inputs():
    history = load_cases()
    for group in LOCK:
        if group == "cedar":
            break
        history.extend(cases_for(group))

    new, rewrites = cases_for("cedar"), cases_for("cedar_words")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(191, 203)]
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

    # 两批原题中，沿用 grove_words 未选过的全部编号，每个业务域各八道。
    previous_ids = {c["id"] for c in cases_for("grove_words")}
    originals = cases_for("summit") + cases_for("grove")
    selected = [
        c for domain in "ATD" for c in originals
        if c["id"].startswith(domain) and c["id"] not in previous_ids
    ]
    raw_ids = list(json.loads((HERE.parent / "cedar_words.json").read_text(encoding="utf-8")))
    require(
        [c["id"] for c in selected] == raw_ids == [c["id"] for c in rewrites]
        and [key[0] for key in raw_ids] == list("A" * 8 + "T" * 8 + "D" * 8),
        "改写选题或顺序异常",
    )
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    previous = {**SUMMIT, **GROVE}
    return {
        "cedar": (new, list(CHANGES.values())),
        "cedar_words": (rewrites, [previous[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../cedar_words.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(
        hashes == json.loads((HERE / "sha256.json").read_text(encoding="utf-8")),
        "第十五阶段题库摘要不符",
    )
    dependencies = {
        "alternate/isolated.py": "76d06293a3c926f5b4f731ac0f51c2b38524864c4ec4b0a47daf34da431aec77",
        "nextset/check.py": "26b0aba357370bd927d91fef8062baf0c4e2ff151414d136cacbb5af266b6dd8",
        "summit/check.py": "13d41094baa8df532f783dcaba846d52a8bc11093612ab593ec0c86ca5217cda",
        "grove/check.py": "2803b1b431ebea61c5299b81dafb1b8c310acabda7b7cd07c25729eaa4a50d80",
    }
    for path, expected in dependencies.items():
        require(digest(HERE.parent / path) == expected, f"诊断数据、校验方法或历史负例变化 {path}")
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
