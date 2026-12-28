"""画像与账户统计的替代分组、阈值和反例。"""

from contextlib import closing
import sqlite3

import pytest

from core.chain.query_plan import QueryPlan
from core.sql.candidate_selection import prepare
from core.sql.detail_predicates import fill_detail_conditions

TABLES = {
    "people": "user_id support_tickets is_churned rfm_score orders_30d event_date",
    "wallets": "account_no user_id is_deleted account_type risk_level balance currency_code",
    "flags": "target_id target_type is_deleted risk_level create_operator create_time",
}


@pytest.fixture
def schema():
    return {
        "tables": [{"table_name": key} for key in TABLES],
        "columns": [
            dict(table_name=key, column_name=col, column_type="INT")
            for key, fields in TABLES.items()
            for col in fields.split()
        ],
    }


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        for name, fields in TABLES.items():
            conn.execute(f"CREATE TABLE {name} ({', '.join(fields.split())})")
        conn.executescript("""
          INSERT INTO people VALUES
          (3,0,1,80,3,'2025-03-06'),(2,3,0,90,1,'2025-03-02'),
          (1,10,1,90,4,'2025-03-02'),(4,2,0,75,2,'2025-03-01'),(5,1,1,50,1,'2025-03-08');
          INSERT INTO wallets VALUES
          (11,7,0,1,1,10,1),(12,7,0,1,3,40,1),(13,8,0,1,2,0,1),
          (14,9,0,2,2,2,1),(15,8,0,2,2,6,1),(16,8,0,2,1,5,2),(17,1,1,1,7,1000,1);
          INSERT INTO flags VALUES
          (7,6,0,3,1,'2025-03-02 04:00'), (11,8,0,5,1,'2025-03-02 12:00'),
          (12,6,0,1,1,'2025-03-02 10:00'), (11,6,0,6,2,'2025-03-02 01:00'),
          (13,8,1,9,1,'2025-03-02 11:00'),(12,8,0,1,2,'2025-03-03 12:00');
        """)
        yield conn


def candidate(question, schema):
    return prepare(question, schema, "mysql").candidate


MEDIAN = "未删除账户按币种和账户类型分组，列出币种、账户类型、账户数、可用余额中位数，偶数时取中间两个的平均值。"
DEFICIT = "未删除账户按币种和账户类型分组，低于本组均值的可用余额补齐到均值，列出币种、账户类型、需要补款的账户数和补款总额。"
BUCKET = "把所有用户按RFM评分降序，用户ID小的优先，平分成两组。输出组号、人数、30天订单合计、人均工单数。"
FREQUENCY = "黑名单录入记录忽略已删除项，按创建时间取自然日，每天给出日期、不同录入人数、其中录入超过2条的人数和一人录入最多的条数。"
RISK = "资金账户和黑名单两张表都未删除，用户ID对应类型6的对象ID，资金账号对应类型8的对象ID，不看到期，展示账号、原风险等级、名单最高等级和较大值，无匹配时名单等级为空并沿用原等级。"


def test_window_shape_and_filters_survive_different_dimensions(schema, db):
    assert sorted(db.execute(candidate(MEDIAN, schema).sql)) == [
        (1, 1, 3, 10),
        (1, 2, 2, 4),
        (2, 2, 1, 5),
    ]
    deficits = sorted(db.execute(candidate(DEFICIT, schema).sql))
    assert deficits[0] == pytest.approx((1, 1, 2, 70 / 3))
    assert deficits[1:] == [(1, 2, 1, 2), (2, 2, 0, 0)]


def test_even_sized_buckets_ties_extras_and_reverse_order(schema, db):
    q = candidate(BUCKET, schema)
    first, second = db.execute(q.sql).fetchall()
    assert first == pytest.approx((1, 3, 8, 13 / 3))
    assert second == pytest.approx((2, 2, 3, 1.5))
    reverse = candidate(BUCKET.replace("评分降序", "评分升序"), schema)
    assert db.execute(reverse.sql).fetchone() == (1, 3, 6, 1)


def test_frequency_threshold_and_identity_match(schema, db):
    result = sorted(db.execute(candidate(FREQUENCY, schema).sql))
    assert result == [("2025-03-02", 2, 1, 3), ("2025-03-03", 1, 0, 1)]
    alt = candidate(FREQUENCY.replace("超过2条", "至少一条"), schema)
    assert sorted(db.execute(alt.sql))[0] == ("2025-03-02", 2, 2, 3)
    assert sorted(db.execute(candidate(RISK, schema).sql))[:3] == [
        (11, 1, 5, 5),
        (12, 3, 3, 3),
        (13, 2, None, 2),
    ]


@pytest.mark.parametrize(
    "question",
    [
        MEDIAN + "只看人民币。",
        MEDIAN + "只列余额非零账户。",
        MEDIAN.replace("中间两个的平均值", "较大的一个"),
        BUCKET + "排除已流失的用户。",
        BUCKET.replace("用户ID小的优先", "用户ID大的优先"),
        BUCKET.replace("两组", "一组"),
        DEFICIT + "只算高风险。",
        DEFICIT + "另列上限。",
        FREQUENCY + "按场景统计。",
        FREQUENCY + "只算类型为1的记录。",
        RISK.replace("类型8", "类型6"),
        RISK + "只算生效的记录。",
    ],
)
def test_unsupported_constraints_are_not_silently_dropped(schema, question):
    assert not candidate(question, schema)


DETAIL = (
    "SELECT p.user_id,p.support_tickets FROM people p WHERE p.support_tickets<5 ORDER BY p.user_id"
)


@pytest.mark.parametrize("status,keys", [("已流失", [3, 5]), ("未流失", [2, 4])])
def test_simple_profile_supplement_preserves_other_predicates(schema, db, status, keys):
    p = QueryPlan.from_question(f"只看{status}的客户，工单数不足5。")
    c = fill_detail_conditions(DETAIL, "mysql", p, schema)
    assert [x[0] for x in db.execute(c.sql)] == keys
    assert not fill_detail_conditions(c.sql, "mysql", p, schema)


@pytest.mark.parametrize(
    "phrase",
    [
        "对比已流失和未流失的用户",
        "除了已流失的用户",
        "是否已流失的用户",
        "不看已流失的用户",
        "所有用户中已流失的用户占比",
        "未流失的用户和已流失的用户分别列出",
    ],
)
def test_status_needs_a_single_positive_scope(schema, phrase):
    assert not fill_detail_conditions(DETAIL, "mysql", QueryPlan.from_question(phrase), schema)


@pytest.mark.parametrize(
    "q,token", [(MEDIAN, "ROW_NUMBER"), (BUCKET, "NTILE"), ("逐行计算近四期平均交易量", "ROWS")]
)
def test_guidance_describes_the_operator_without_copying_the_input(q, token):
    notes = QueryPlan.from_question(q + "识别号xyz789").guidance()
    assert token in " ".join(notes) and "xyz789" not in " ".join(notes)


@pytest.mark.parametrize(
    "word,op",
    [
        ("不高于", "<="),
        ("大于", ">"),
        ("不低于", ">="),
        ("至少", ">="),
        ("低于", "<"),
        ("超过", ">"),
        ("等于", "="),
    ],
)
def test_numeric_filter_uses_annotated_field_on_current_relation(schema, word, op):
    for field in schema["columns"]:
        if field["column_name"] in ("risk_level", "support_tickets"):
            field["column_comment"] = "服务次数"
    sql = "SELECT p.user_id FROM people p ORDER BY p.user_id"
    question = f"返回用户编号，只看服务次数{word}3次。"
    p = QueryPlan.from_question(question)
    result = fill_detail_conditions(sql, "mysql", p, schema)
    assert result and f"p.support_tickets {op} 3" in result.sql
    assert not fill_detail_conditions(result.sql, "mysql", p, schema)
    for field in schema["columns"]:
        if field["column_name"] == "orders_30d":
            field["column_comment"] = "服务次数"
    assert not fill_detail_conditions(sql, "mysql", p, schema)


@pytest.mark.parametrize(
    "qualifier",
    [
        "只看服务次数超过2万",
        "排除 3 次以下，只看服务次数超过3",
        "只看服务次数超过3或收费人数超过2",
        "其中，只看服务次数超过2",
        "只看服务次数不超过5%",
    ],
)
def test_unknown_units_and_partial_qualifications_are_ignored(qualifier):
    assert not QueryPlan.from_question(qualifier).numeric_filters


@pytest.mark.parametrize(
    "grain", ["逐次扣款", "每次退款", "退款单号", "逐笔计算", "截至本次", "按退款顺序"]
)
def test_refund_event_rows_cannot_be_collapsed_by_payment_guidance(grain):
    p = QueryPlan.from_question(
        f"同一笔订单有多次退款，要从原始支付金额中按时间扣减，列出{grain}对应的余额。"
    )
    assert not any("按订单汇总退款" in t for t in p.guidance())


def test_refund_totals_still_aggregate_before_joining_payments():
    p = QueryPlan.from_question("按城市算净销售额，一笔订单有多笔退款时支付金额不能重复。")
    assert any("按订单汇总退款" in t for t in p.guidance())
