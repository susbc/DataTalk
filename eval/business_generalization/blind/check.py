"""从项目根目录运行。校验冻结摘要、两组参考执行、评分和同结构反例。"""
from collections import Counter
from contextlib import ExitStack
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path.cwd()))
from eval.business_v1 import load_cases, dialect, digest
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import _reference, _values, score

HERE = Path(__file__).resolve().parent
CHANGES = [
    ('support_tickets=0', 'support_tickets>0'),
    ('SUM(orders_30d)', 'AVG(orders_30d)'),
    ('AND support_tickets<', 'OR support_tickets<'),
    ('MIN(risk_level) FROM', 'MAX(risk_level) FROM'),
    ('funds DESC', 'funds ASC'),
    ('b.target_type=2', 'b.target_type=1'),
    ("<>'' OR", "<>'' AND"),
    ('HAVING SUM(CASE WHEN trans_status=3', 'HAVING SUM(CASE WHEN trans_status=2'),
    ('1.0*SUM(fee_amount)/SUM(trans_amount)', 'AVG(1.0*fee_amount/trans_amount)'),
    ('AND EXISTS', 'AND NOT EXISTS'),
    ('SUM(t.trans_amount)', 'SUM(t.actual_amount)'),
    ('COUNT(DISTINCT t.pay_channel)=1', 'COUNT(DISTINCT t.pay_channel)>1'),
    ('SUM(total_pay_amount-total_net_amount)', 'SUM(total_net_amount)'),
    ('global_order_cnt-global_buyer_cnt', 'global_order_cnt+global_buyer_cnt'),
    ('dt>first_order_date', 'dt>=first_order_date'),
    ('refund_amount>0', 'refund_amount=0'),
    ('n.order_id<>o.order_id', 'n.order_id=o.order_id'),
    ('SUM(net_sales_amount)', 'SUM(pay_amount)'),
]


def require(test, label):
    if not test:
        raise ValueError(label)


def main():
    hashes = {name: digest(HERE / name) for name in ("cases.json", "check.py")}
    require(hashes == json.loads((HERE / "sha256.json").read_text()), "摘要不符")
    cases = json.loads((HERE / "cases.json").read_text())
    require([c["id"] for c in cases] == [f"{p}{n}" for p in "ATD" for n in range(71, 77)], "题号异常")
    original = load_cases()
    for k in ("question", "reference"):
        items = {c[k] for c in cases}
        require(len(items) == len(cases) and items.isdisjoint(c[k] for c in original), k)
    positive, negative = [], []
    with ExitStack() as stack:
        engines = {d: [stack.enter_context(fixture(d, v)) for v in (0, 1)] for d in ("mysql", "hive")}
        for c, (before, after) in zip(cases, CHANGES, strict=True):
            key = c["id"]
            left, right = [Counter(_values(_reference(c, *pair))) for pair in engines[dialect(key)]]
            require(left and right and left != right, key + " 两版结果")
            require(c["reference"].count(before) == 1, key + " 负例构造")
            answer = dict(id=key, sql=c["reference"], status="success", valid=True)
            positive.append(answer)
            negative.append(dict(answer, sql=c["reference"].replace(before, after)))
    for r in score(cases, positive):
        require(r["stage"] == "correct", r["id"] + " 正例评分")
    for r in score(cases, negative):
        require(all(c["stage"] == "mismatch" for c in r["checks"]), r["id"] + " 负例评分")
    print(json.dumps(dict(cases=len(cases), variants=2, distinct=len(cases), positive_passed=len(positive), negative_rejected=len(negative), sha256=hashes)))


if __name__ == "__main__":
    main()
