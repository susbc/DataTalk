"""从项目根目录运行。验证摘要、原双快照和独立补充快照，正例与语义反例使用相同的判分路径。"""
from collections import Counter
from contextlib import ExitStack
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path.cwd()))
from eval.business_v1 import load_cases, dialect, digest
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _reference, _values, _translation, _check, _executor, score
from eval.business_generalization.alternate.isolated import challenge

HERE = Path(__file__).resolve().parent
CHANGES = [
    ('1.0*SUM(is_churned)/COUNT(*)', '1.0*SUM(is_churned)/(SELECT COUNT(*) FROM users)'),
    ('SUM(SUM(orders_30d)) OVER (ORDER BY event_date)', 'SUM(orders_30d)'),
    ('NOT EXISTS', 'EXISTS'),
    ('b.risk_level<p.peak', 'b.risk_level<=p.peak'),
    ('1.0*MAX(balance)/SUM(balance)', '1.0*AVG(balance)/SUM(balance)'),
    ('account_type=3', 'account_type=2'),
    ('p.risk_level=a.risk_level AND ', ''),
    ('AND NOT EXISTS', 'AND EXISTS'),
    ('trans_status=3', 'trans_status=2'),
    ('actual_amount=trans_amount', 'actual_amount<trans_amount'),
    ('trans_amount<previous_amount', 'trans_amount>previous_amount'),
    ('SUM(fee_amount) AS account_fees', 'AVG(fee_amount) AS account_fees'),
    ('SUM(t.fee_amount)', 'SUM(t.trans_amount)'),
    ('AND t.trans_status=2', 'AND t.trans_status=3'),
    ('LEFT JOIN risk_blacklist', 'INNER JOIN risk_blacklist'),
    ('AND NOT EXISTS', 'AND EXISTS'),
    ('refund_amount>net_sales_amount', 'refund_amount<net_sales_amount'),
    ('MIN(register_time)', 'MAX(register_time)'),
    ('LEFT JOIN user_info', 'INNER JOIN user_info'),
    ('AND a.dt=b.dt ', ' '),
    ('MAX(dt)', 'MIN(dt)'),
    ('COUNT(DISTINCT user_id) AS new_buyers', 'COUNT(*) AS new_buyers'),
    ('rank_no<previous_rank', 'rank_no>previous_rank'),
    ('LEFT JOIN order_refund', 'INNER JOIN order_refund'),
]


def require(test, label):
    if not test:
        raise ValueError(label)


def main():
    hashes = {name: digest(HERE / name) for name in ("cases.json", "check.py")}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "摘要不符")
    cases = json.loads((HERE / "cases.json").read_text())
    require([c["id"] for c in cases] == [f"{p}{n}" for p in "ATD" for n in range(91, 99)], "题号异常")
    from eval.business_v1 import HERE as fixed
    archive = fixed.parent / "business_generalization"
    original = load_cases()
    for batch in ("holdout", "blind", "unseen"):
        original.extend(json.loads((archive / batch / "cases.json").read_text()))
    variants = json.loads((archive / "paraphrases.json").read_text())
    for k in ("question", "reference"):
        items = {c[k] for c in cases}
        require(len(items) == len(cases) and items.isdisjoint(c[k] for c in original), k)
        if k == "question":
            require(items.isdisjoint(variants.values()), "重复改写")
    positive, negative = [], []
    with ExitStack() as stack:
        snapshots = {}
        for kind in ("mysql", "hive"):
            regular = [stack.enter_context(fixture(kind, v)) for v in (0, 1)]
            extra = stack.enter_context(challenge(kind))
            snapshots[kind] = (regular + [extra], _executor(extra[0]))
        for c, (before, after) in zip(cases, CHANGES, strict=True):
            key, ref = c["id"], c["reference"]
            kind = dialect(key)
            dbs, extra_engine = snapshots[kind]
            values = [Counter(_values(_reference(c, *pair))) for pair in dbs]
            require(all(values) and all(x != y for i, x in enumerate(values) for y in values[i+1:]),
                    key + " 三版结果")
            require(ref.count(before) == 1, key + " 负例构造")
            alternative = ref.replace(before, after)
            answer = dict(id=key, sql=ref, status="success", valid=True)
            positive.append(answer)
            negative.append(dict(answer, sql=alternative))
            for sql, expected in ((ref, "correct"), (alternative, "mismatch")):
                translated = _translation(sql, kind)
                require(translated, key + " 方言")
                outcome, _ = _check(c, translated, extra_engine, dbs[-1][1])
                require(outcome["stage"] == expected, key + " 补充验证 " + expected)
    for batch, expected in ((positive, "correct"), (negative, "mismatch")):
        for r in score(cases, batch):
            require(len(r.get("checks", ())) == 2 and r["stage"] == expected
                    and all(c["stage"] == expected for c in r["checks"]), r["id"] + " " + expected)
    print(json.dumps(dict(cases=len(cases), variants=2, supplemental=1,
                          distinct=len(cases), positive_passed=len(positive),
                          negative_rejected=len(negative), sha256=hashes)))


if __name__ == "__main__":
    main()
