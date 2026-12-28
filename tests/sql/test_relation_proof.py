"""验证多层来源、连接放大与结构化输出，数据不依赖业务题库。"""

import json

import pytest

from core.chain.plan_schema import accepts, constrained, plan_format
from core.sql.metric_contract import MeasureRef, MetricContract
from core.sql.relation_proof import trace, conflicts
from core.sql.structured_plan import compile_plan


def _schema():
    fields = {
        "bills": "region id trans_amount fee_amount",
        "parts": "part_id region bill_id label",
        "items": "id cost",
    }
    return dict(
        tables=[dict(table_name=t) for t in fields],
        columns=[
            dict(
                table_name=t,
                column_name=k,
                is_primary_key=(k in ("id", "part_id") or t == "bills" and k == "region"),
                is_nullable=False,
            )
            for t, cols in fields.items()
            for k in cols.split()
        ],
    )


def proof(sql, dialect="mysql"):
    p = trace(sql, _schema(), dialect)
    assert p
    return p


def test_value_path_excludes_decoys():
    q = """WITH p AS (SELECT id,fee_amount AS trans_amount,trans_amount AS fee_amount FROM bills WHERE trans_amount>0),
    calc AS (SELECT CASE WHEN fee_amount>1 THEN trans_amount ELSE 0 END AS amt,fee_amount FROM p)
    SELECT SUM(amt) OVER(ORDER BY fee_amount) FROM calc"""
    p = proof(q)
    assert p.outputs == {("bills", "fee_amount")}
    m = MeasureRef("trans_amount", "bills", "trans_amount", "event", "sum")
    assert conflicts(p, MetricContract((m,), (), (), ())) == ("trans_amount",)
    assert not conflicts(
        proof("SELECT SUM(trans_amount) FROM bills"), MetricContract((m,), (), (), ())
    )


def test_fanout_through_aliases_and_subsequent_aggregation():
    q = """WITH x AS (SELECT b.trans_amount AS v FROM bills b LEFT JOIN parts p ON p.bill_id=b.id AND p.region=b.region)
    SELECT SUM(v) FROM x"""
    p = proof(q)
    assert p.joins == ("1:?",) and p.unsafe
    assert proof(q.replace("SUM(v)", "SUM(DISTINCT v)")).unsafe
    assert not proof(q.replace("SUM(v)", "COUNT(DISTINCT v)")).unsafe
    assert not proof(
        q.replace("parts p", "(SELECT region,bill_id FROM parts GROUP BY region,bill_id) p")
    ).unsafe


def test_partition_completes_dedup_key_only_inside_own_group():
    sql = "SELECT SUM(b.trans_amount) FROM bills b JOIN (SELECT DISTINCT bill_id, label FROM parts) p ON b.id=p.bill_id"
    assert proof(sql).unsafe
    assert not proof(sql + " GROUP BY p.label").unsafe
    assert proof(sql + " GROUP BY b.region").unsafe


def test_composite_and_dialect_proof():
    sql = "SELECT SUM(p.part_id) FROM parts p JOIN bills b ON p.bill_id=b.id"
    assert proof(sql).unsafe
    full = sql + " AND b.region=p.region"
    assert not proof(full).unsafe
    assert proof(full, "hive").unsafe
    assert proof(sql + " OR p.region=b.region").unsafe
    assert (
        trace("SELECT region FROM parts p JOIN bills b ON b.id=p.bill_id", _schema(), "mysql")
        is None
    )
    assert trace("SELECT x FROM missing", _schema(), "mysql") is None


def test_request_scoped_native_format():
    from langchain_community.chat_models import ChatOllama

    model = ChatOllama(model="test", timeout=12)
    old = model._default_params.get("format")
    copy = constrained(model)
    assert model._default_params.get("format") == old
    assert copy._default_params["format"] == plan_format() and copy.timeout == 12
    copy.format.clear()
    assert plan_format()["type"] == "object"


@pytest.mark.parametrize(
    "props",
    [
        dict(grain="unknown"),
        dict(select="id"),
        dict(extra=True),
        dict(limit=0),
        dict(joins=[dict(type="cross", source="parts", on="1=1")]),
        dict(group=[]),
    ],
)
def test_closed_plan_format(props):
    step = dict(grain="rows", source="bills", select=["id"])
    assert accepts(json.dumps(dict(steps=[step])))
    assert not accepts(json.dumps(dict(steps=[{**step, **props}])))
    assert not accepts(json.dumps(dict(steps=[step] * 7)))


def test_syntax_is_only_first_gate():
    def build(step):
        raw = json.dumps(dict(steps=[step]))
        assert accepts(raw)
        return compile_plan(raw, "mysql", _schema(), ["bills"])

    step = dict(grain="aggregate", source="bills", select=["SUM(trans_amount) AS val"])
    assert build(step)
    assert not build(dict(step, grain="rows"))
    assert not build(dict(step, source="items", select=["SUM(cost)"]))
    assert not build(dict(step, select=["SUM(cost)"]))
    assert not build(dict(step, select=["SUM(trans_amount); SELECT 1"]))


def test_filter_metric_does_not_displace_requested_value():
    p = proof("SELECT AVG(CASE WHEN fee_amount=0 THEN trans_amount END) FROM bills")
    refs = tuple(MeasureRef(k, "bills", k, "event", "avg") for k in ["trans_amount", "fee_amount"])
    assert not conflicts(p, MetricContract(refs, (), (), ()))


def test_ordered_steps_are_checked_without_a_second_call():
    from core.chain.query_plan import QueryPlan
    from core.chain.plan_schema import stages, ordered

    expected = stages(QueryPlan.from_question("各区域谁的销售合计最高？并列全部保留。"))
    assert expected == ("aggregate", "window", "rows")

    def check(*types):
        return ordered(json.dumps(dict(steps=[dict(grain=k) for k in types])), expected)

    assert check("rows", *expected)
    assert not check(*expected[:1])
    assert not check(*reversed(expected))


def test_business_key_must_be_explicit_nonnullable_and_preserved():
    sql = """WITH d AS (SELECT region AS code FROM bills)
    SELECT SUM(p.part_id) FROM d JOIN parts p ON p.region=d.code"""
    schema = _schema()
    region = next(
        c for c in schema["columns"] if c["table_name"] == "bills" and c["column_name"] == "region"
    )
    region.update(is_primary_key=False, column_comment="地区唯一编号")
    assert trace(sql, schema, "mysql").unsafe
    region.update(column_comment="地区编号（唯一）")
    assert not trace(sql, schema, "mysql").unsafe
    assert trace(sql, schema, "hive").unsafe
    region.update(is_nullable=True)
    assert trace(sql, schema, "mysql").unsafe
