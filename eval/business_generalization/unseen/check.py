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
    ('100.0*SUM(support_tickets)/SUM(orders_30d)', 'AVG(100.0*support_tickets/orders_30d)'),
    ('MAX(rfm_score)', 'AVG(rfm_score)'),
    ('HAVING AVG(orders_30d)>', 'HAVING AVG(orders_30d)<'),
    ('expire_time IS NULL OR ', ''),
    ('ORDER BY SUM(balance) DESC', 'ORDER BY SUM(balance) ASC'),
    ('a.account_type<>b.account_type', 'a.account_type=b.account_type'),
    ('b.target_id=a.account_no', 'b.target_id=a.user_id'),
    ('individual_amt-other_amt', 'individual_amt+other_amt'),
    ('MAX(trans_amount)', 'MIN(trans_amount)'),
    ('balance_after<trans_amount', 'balance_after>trans_amount'),
    ('SUM(actual_amount) AS channel_total', 'SUM(trans_amount) AS channel_total'),
    ('SUM(trans_amount)', 'SUM(actual_amount)'),
    ('a.account_type=1', 'a.account_type<>1'),
    ('t.fee_amount*1000>=t.trans_amount*5', 't.fee_amount*1000<t.trans_amount*5'),
    ('t.trans_status=3', 't.trans_status=2'),
    ('NOT EXISTS', 'EXISTS'),
    ('MAX(pay_amount)', 'MIN(pay_amount)'),
    ('total_pay_amount>total_net_amount', 'total_pay_amount=total_net_amount'),
    ('MAX(net_sales_amount)-MIN(net_sales_amount)', 'MAX(net_sales_amount)+MIN(net_sales_amount)'),
    ('SUM(net_sales_amount)', 'SUM(pay_amount)'),
    ('day_no=2', 'day_no=1'),
    ('COUNT(DISTINCT u.gender)=2', 'COUNT(DISTINCT u.gender)=1'),
    ('category_net_sales*2>global_net_sales', 'category_net_sales*2<=global_net_sales'),
    ('r.dt>o.dt', 'r.dt>=o.dt'),
]


def require(test, label):
    if not test:
        raise ValueError(label)


def main():
    hashes = {name: digest(HERE / name) for name in ("cases.json", "check.py")}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "摘要不符")
    cases = json.loads((HERE / "cases.json").read_text())
    require([c["id"] for c in cases] == [f"{p}{n}" for p in "ATD" for n in range(81, 89)], "题号异常")
    from eval.business_v1 import HERE as fixed
    archive = fixed.parent / "business_generalization"
    original = load_cases()
    for batch in ("holdout", "blind"):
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
