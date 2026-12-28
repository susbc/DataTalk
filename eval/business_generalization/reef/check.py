"""复核第十三阶段独立题和同义改写的抽样、冻结版本及三套数据上的正负对照。"""

from contextlib import ExitStack
import json
from pathlib import Path
from random import Random
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from eval.business_generalization import LOCK, cases_for
from eval.business_generalization.alternate.isolated import challenge
from eval.business_generalization.harbor.check import CHANGES as PREVIOUS
from eval.business_generalization.nextset.check import _check_group, require
from eval.business_v1 import digest, load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _executor

HERE = Path(__file__).resolve().parent
CHANGES = {
    "A151": ("support_tickets<=5", "support_tickets<5"),
    "A152": ("rfm_score DESC", "rfm_score ASC"),
    "A153": ("entries>=2", "entries>2"),
    "A154": ("PARTITION BY account_type, currency_code", "PARTITION BY currency_code"),
    "A155": (" WHERE 2*pos BETWEEN n AND n+2", ""),
    "A156": ("b.target_type=1 AND b.target_id=a.user_id", "b.target_type=1 AND b.target_id=a.account_no"),
    "T151": ("actual_amount<1000", "trans_amount<1000"),
    "T152": ("COUNT(DISTINCT pay_channel)=1", "COUNT(DISTINCT pay_channel)>1"),
    "T153": ("tx_day=first_day", "tx_day>first_day"),
    "T154": ("b.target_id=t.opposite_account_no", "b.target_id=t.account_no"),
    "T155": ("ABS(t.balance_after-a.balance) DESC", "ABS(t.balance_after-a.balance) ASC"),
    "T156": ("x.account_no=r.account_no", "x.account_no=p.account_no"),
    "D151": ("rank_no=2", "rank_no<=2"),
    "D152": ("SELECT DISTINCT stat_date", "SELECT stat_date"),
    "D153": ("AND 1 PRECEDING", "AND CURRENT ROW"),
    "D154": ("PARTITION BY o.user_id ", ""),
    "D155": ("LEFT JOIN baskets", "INNER JOIN baskets"),
    "D156": ("ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW", "ROWS BETWEEN CURRENT ROW AND CURRENT ROW"),
}


def _inputs():
    history = load_cases()
    for name in LOCK:
        if name == "reef":
            break
        history.extend(cases_for(name))
    new, rewrites = cases_for("reef"), cases_for("reef_words")
    ids = [f"{domain}{n}" for domain in "ATD" for n in range(151, 157)]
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
    rng = Random(1313)
    chosen = {f"{domain}{n}" for domain in "ATD" for n in rng.sample(range(141, 147), 4)}
    selected = [c for c in cases_for("harbor") if c["id"] in chosen]
    raw_ids = list(json.loads((HERE.parent / "reef_words.json").read_text(encoding="utf-8")))
    require(
        [c["id"] for c in selected] == raw_ids == [c["id"] for c in rewrites],
        "改写抽样或顺序异常",
    )
    for src, dst in zip(selected, rewrites, strict=True):
        require(dict(src, question=dst["question"]) == dst, "改写题口径变化")
    return {
        "reef": (new, list(CHANGES.values())),
        "reef_words": (rewrites, [PREVIOUS[c["id"]] for c in rewrites]),
    }


def main():
    files = ("cases.json", "check.py", "../reef_words.json")
    hashes = {name: digest(HERE / name) for name in files}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "第十三阶段题库摘要不符")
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
        digest(HERE.parent / "harbor/check.py")
        == "1c91341e9097b62c62f17006d97231b600120e50596c1d62ae94623dde8339bc",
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
