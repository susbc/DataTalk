"""复核第十四阶段独立题和同义改写的抽样、冻结版本及三套数据上的正负对照。"""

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
from eval.business_generalization.dune.check import CHANGES as PREVIOUS
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A171": ("support_tickets>0", "support_tickets>=0"),
    "A172": ("MAX(people) OVER", "MIN(people) OVER"),
    "A173": ("ELSE 0 END) AS permanent", "ELSE 1 END) AS permanent"),
    "A174": (
        "SUM(assets) OVER (PARTITION BY currency_code)",
        "SUM(assets) OVER (PARTITION BY currency_code, risk_level)",
    ),
    "A175": (" AND b.account_no<>a.account_no", ""),
    "A176": ("b.target_type=1", "b.target_type=2"),
    "T171": ("trans_amount<5000", "trans_amount<=5000"),
    "T172": ("MIN(trans_amount)", "MAX(trans_amount)"),
    "T173": ("PARTITION BY pay_channel, currency_code", "PARTITION BY currency_code"),
    "T174": ("WHERE is_deleted=0", "WHERE is_deleted=0 AND trans_status=2"),
    "T175": ("times_used DESC, trans_type", "times_used DESC, trans_type DESC"),
    "T176": ("ELSE b.account_no END AS payer", "ELSE a.account_no END AS payer"),
    "D171": (" AND total_net_amount<total_pay_amount", ""),
    "D172": ("AVG(order_cnt)", "MAX(order_cnt)"),
    "D173": ("MAX(city_order_cnt)", "SUM(city_order_cnt)"),
    "D174": ("PARTITION BY goods_id ORDER BY dt", "PARTITION BY goods_id ORDER BY dt DESC"),
    "D175": (
        "o.pay_amount=g.price THEN 1 ELSE 0 END) AS at_list",
        "o.pay_amount<=g.price THEN 1 ELSE 0 END) AS at_list",
    ),
    "D176": ("r.parts>=2 THEN o.pay_amount", "r.parts>=2 THEN r.parts*o.pay_amount"),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "summit":
            break
        history.extend(cases_for(name))
    new, rewrites = cases_for("summit"), cases_for("summit_words")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(171, 177)]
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
    rng = Random(1414)
    chosen = {f"{domain}{n}" for domain in "ATD" for n in rng.sample(range(161, 167), 4)}
    selected = [c for c in cases_for("dune") if c["id"] in chosen]
    raw_ids = list(json.loads((HERE.parent / "summit_words.json").read_text(encoding="utf-8")))
    require(
        [c["id"] for c in selected] == raw_ids == [c["id"] for c in rewrites],
        "改写抽样或顺序异常",
    )
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "summit": (new, list(CHANGES.values())),
        "summit_words": (rewrites, [PREVIOUS[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../summit_words.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "第十四阶段题库摘要不符")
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
        digest(HERE.parent / "dune/check.py")
        == "c5cbe28af3489bb3e0d45d36ccf7ea79f7b681f74d46b209edadecdb890b2008",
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
