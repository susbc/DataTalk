"""目录与投影约束只用于小范围纠正，不能猜测未给出的编码或重排语义。"""

from types import SimpleNamespace

import pytest
from sqlglot import parse_one, exp

from core.sql.value_contract import aligned_values


SCHEMA = {
    "columns": [
        dict(
            table_name="bills",
            column_name="state",
            column_comment="账单状态：0-草稿 1-已签 2-驳回 3-提交中",
        )
    ]
}
TALLY = "SELECT COUNT(CASE WHEN b.state<>1 THEN 1 END) FROM bills b"


def fix(text, sql, schema=SCHEMA, dims=()):
    return aligned_values(text, sql, "mysql", schema, SimpleNamespace(dimensions=dims))


def test_unique_status_from_catalog():
    sql, proof = fix("账单驳回有几张", TALLY)
    assert "b.state = 2" in sql and proof == ["enum_value"]


@pytest.mark.parametrize(
    "text",
    [
        "账单数量",
        "账单已签有几张",
        "账单驳回或已签的数量",
        "排除账单驳回的记录",
        "账单不是驳回的数量",
        "账单已签和驳回各几张",
        "申请驳回数量",
    ],
)
def test_ambiguous_status(text):
    assert not fix(text, TALLY)


@pytest.mark.parametrize(
    "sql",
    [
        TALLY.replace("b.state", "a.state"),
        TALLY.replace("<>1", "=1"),
        TALLY.replace("<>1", "<>42"),
        TALLY.replace("b.state<>1", "b.state<>1 OR b.id=1"),
        TALLY.replace("bills", "x"),
    ],
)
def test_wrong_column_or_operation(sql):
    assert not fix("账单驳回的数量", sql)


def test_flags_only_rewrite_a_grouping_key():
    elem = "CASE WHEN is_paid=1 THEN '支付' ELSE '未支付' END"
    q = f"SELECT {elem} AS tag,COUNT(*) FROM bills GROUP BY {elem}"
    sql, proof = fix("按支付标记分组，输出支付标记和人数", q)
    assert "CASE" not in sql and "is_paid AS tag" in sql and "GROUP BY is_paid" in sql
    assert proof == ["raw_marker"]
    for t in ("按支付标记给出中文标签", "按退款标记分组", "按支付状态分组"):
        assert not fix(t, q)
    assert not fix("显示支付标记", q.replace("is_paid", "new_flag"))
    assert not fix("按支付标记分组", q.replace("支付' ELSE", "有' ELSE"))


def test_literal_requires_explicit_codes():
    sql = "SELECT id FROM bills WHERE pay_channel IN ('微信','支付宝')"
    fixed, proof = fix("渠道仅看 alipay、wechat", sql)
    assert "'wechat'" in fixed and "'alipay'" in fixed and proof == ["symbolic_code"]
    for t in (
        "渠道是微信和支付宝",
        "渠道例如 wechat 和 alipay",
        "渠道有 wechat",
        "渠道有 wechat2 和 alipay",
        "渠道排除 wechat、alipay",
    ):
        assert not fix(t, sql)
    assert not fix("渠道仅看 alipay、wechat", sql.replace(" IN", " NOT IN"))


TOP = "SELECT region, dept, agent, COUNT(*) AS n, AVG(v) AS price FROM bills GROUP BY region,dept,agent ORDER BY region,dept,price DESC, agent LIMIT 1"
QUESTION = "各区域、部门选出均值最高的代理人，若并列选编号最小的"
DIMS = ("region", "dept")


def test_compose_per_partition_top():
    sql, evidence = fix(QUESTION, TOP, dims=DIMS)
    assert evidence == ["partition_top"]
    q = parse_one(sql, read="mysql")
    assert len(q.selects) == 5 and q.find(exp.RowNumber) and not q.find(exp.Limit)
    assert [c.name for c in q.find(exp.Window).args["partition_by"]] == list(DIMS)
    assert q.find(exp.Window).find(exp.Avg) and q.find(exp.Where)


@pytest.mark.parametrize(
    "text,sql,dims",
    [
        (QUESTION, TOP, ("region",)),
        (QUESTION, TOP.replace("LIMIT 1", "LIMIT 2"), DIMS),
        (QUESTION, TOP.replace("price DESC", "agent DESC"), DIMS),
        (QUESTION, TOP.replace("agent LIMIT", "id LIMIT"), DIMS),
        (QUESTION + "，并列全部返回", TOP, DIMS),
        (QUESTION + "，全局只看一组", TOP, DIMS),
        (QUESTION.split("，")[0], TOP, DIMS),
    ],
)
def test_no_guess_on_scope_or_tie(text, sql, dims):
    assert not fix(text, sql, dims)


def test_flag_is_bound_consistently_in_repeated_windows():
    from core.sql.value_contract import window_input
    from core.sql.scope_recovery import lift_window_filter, scope_preserves

    flag = "CASE WHEN is_paid=1 THEN '支付' ELSE '未支付' END"
    total = f"SUM(fee) OVER (PARTITION BY {flag})"
    original = f"SELECT {flag} AS paid, id, {total} AS total FROM bills WHERE {total}>0 AND fee/{total} >= 0.15"
    updated, evidence = window_input("输出支付标记、编号和组内总额", original, "mysql")
    assert "CASE" not in updated and updated.count("PARTITION BY is_paid") == 3
    assert evidence == ["raw_marker"]
    assert window_input("按支付标记分组，输出中文标签", original, "mysql") == (original, [])
    lifted = lift_window_filter(updated, "mysql")
    assert lifted and lifted.count("PARTITION BY is_paid") == 1
    schema = {
        "tables": [dict(table_name="bills")],
        "columns": [dict(table_name="bills", column_name=key) for key in ("id", "is_paid", "fee")],
    }
    assert scope_preserves(
        updated, lifted, "mysql", schema, SimpleNamespace(outcome="window_scope", missing=())
    )
