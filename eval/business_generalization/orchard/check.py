"""复核第十八阶段独立题和同义改写的抽样、冻结版本及三套数据上的正负对照。"""

from contextlib import ExitStack
import json
from pathlib import Path
from random import Random
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from eval.business_generalization import LOCK, cases_for
from eval.business_generalization.alternate.isolated import challenge
from eval.business_generalization.meadow.check import CHANGES as MEADOW
from eval.business_generalization.nextset.check import _check_group, require
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A251": ("support_tickets-2", "support_tickets-3"),
    "A252": ("risk_level IN (2,3)", "risk_level=3"),
    "A253": ("block_scene<>", "block_scene="),
    "A254": ("rfm_score>=40", "rfm_score<40"),
    "A255": ("b.target_id=a.account_no", "b.target_id=a.user_id"),
    "A256": ("u.orders_30d>=", "u.orders_30d>"),
    "A257": ("a.risk_level=b.risk_level", "a.risk_level<>b.risk_level"),
    "A258": ("support_tickets DESC", "support_tickets ASC"),
    "A259": ("LEFT JOIN scheduled", "INNER JOIN scheduled"),
    "A260": ("balance DESC", "balance ASC"),
    "T251": ("GROUP BY opposite_account_no", "AND trans_type=3 GROUP BY opposite_account_no"),
    "T252": ("balance_after+actual_amount", "balance_after+trans_amount"),
    "T253": ("t.trans_status=2", "t.trans_status=3"),
    "T254": ("HAVING MAX(fee_amount)>0", "HAVING MAX(fee_amount)>=0"),
    "T255": ("COUNT(*)>=2", "COUNT(*)>2"),
    "T256": ("p.account_type<>r.account_type", "p.account_type=r.account_type"),
    "T257": ("COUNT(DISTINCT t.account_no)", "COUNT(*)"),
    "T258": (
        "PARTITION BY account_no, currency_code",
        "PARTITION BY account_no, currency_code, pay_channel",
    ),
    "T259": ("ORDER BY amount,pay_channel", "ORDER BY amount DESC,pay_channel"),
    "T260": ("t.create_time>=b.create_time", "t.create_time>b.create_time"),
    "D251": ("order_cnt>1", "order_cnt>=1"),
    "D252": ("total_net_amount=total_pay_amount", "total_net_amount<total_pay_amount"),
    "D253": ("MAX(refund_time)", "MIN(refund_time)"),
    "D254": ("winner-runner_up", "runner_up-winner"),
    "D255": ("SELECT DISTINCT order_id", "SELECT order_id"),
    "D256": ("MAX(dt)", "MIN(dt)"),
    "D257": ("COUNT(DISTINCT g.category_id)", "COUNT(g.category_id)"),
    "D258": ("first_sales>middle_sales", "first_sales<middle_sales"),
    "D259": ("h.joined_month<h.ym THEN h.paid", "h.joined_month<=h.ym THEN h.paid"),
    "D260": ("LEFT JOIN refunds", "INNER JOIN refunds"),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "orchard":
            break
        history.extend(cases_for(name))
    require(len(history) == 732, "历史题数量不符")
    new, rewrites = cases_for("orchard"), cases_for("orchard_words")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(251, 261)]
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
    # 按 A、T、D 的固定顺序连续抽取，抽完后各域恢复 meadow 原题顺序。
    rng = Random(1801)
    selected = []
    source = cases_for("meadow")
    for prefix in "ATD":
        pool = [c for c in source if c["id"].startswith(prefix)]
        selected.extend(sorted(rng.sample(pool, 6), key=lambda c: c["id"]))
    raw_ids = list(json.loads((HERE.parent / "orchard_words.json").read_text(encoding="utf-8")))
    require(
        [c["id"] for c in selected] == raw_ids == [c["id"] for c in rewrites],
        "改写抽样或顺序异常",
    )
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "orchard": (new, list(CHANGES.values())),
        "orchard_words": (rewrites, [MEADOW[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../orchard_words.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(
        hashes == json.loads((HERE / "sha256.json").read_text()),
        "第十八阶段题库摘要不符",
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
        digest(HERE.parent / "meadow/check.py")
        == "9fbc5e88ce0a3728c1ea705f98601cb2a550bf74551160c1073fa20e2096a225",
        "meadow 改写原题负例变化",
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
