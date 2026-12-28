"""异名数仓的测量口径测试，覆盖事件粒度、时间并列、跨期同额与条件分母。"""

from contextlib import closing
import sqlite3

import pytest
from sqlglot import parse_one

from core.sql.candidate_selection import prepare
from core.sql.column_binding import validate_column_bindings


@pytest.fixture
def store():
    schema = dict(tables=[], columns=[])
    tables = {
        "sales": {
            "buyer": "用户ID",
            "item": "商品ID",
            "receipt": "订单号",
            "paid": "支付金额",
            "placed": "创建时间",
            "sale_day": "统计日期",
        },
        "cash_back": {
            "ref": "退款单ID",
            "ticket": "订单号",
            "refund_day": "统计日期",
            "refund_time": "退款时间",
        },
        "products": {"item_code": "商品ID", "family": "类目ID"},
        "regions": {
            "region": "城市编码",
            "report_day": "统计日期",
            "units": "订单数",
            "net": "净销售额",
            "returns_value": "退款金额",
        },
        "customer_totals": {
            "buyer": "用户ID",
            "region": "城市编码",
            "amount": "累计支付金额",
            "net": "累计净销售额",
            "volume": "累计订单数",
        },
        "board": {
            "family": "类目ID",
            "report_date": "统计日期",
            "events": "类目订单数",
            "revenue": "类目净销售额",
        },
    }
    with closing(sqlite3.connect(":memory:")) as conn:
        for source, fields in tables.items():
            schema["tables"].append({"table_name": source})
            for field, title in fields.items():
                schema["columns"].append(
                    dict(
                        table_name=source,
                        column_name=field,
                        column_type="TEXT" if title.endswith(("时间", "日期")) else "INT",
                        column_comment=title,
                    )
                )
            conn.execute("CREATE TABLE " + source + "(" + ", ".join(fields) + ")")
        conn.executescript("""
            INSERT INTO products VALUES(20,5),(21,5),(22,6);
            INSERT INTO sales VALUES
                (7,20,1,31,'2024-09-05 08:20','2024-09-06'),
                (7,20,2,14,'2024-09-06 08:20','2024-09-06'),
                (7,21,4,80,'2024-09-06 08:20','2024-09-06'),
                (8,20,5,20,'2024-09-07 10:01','2024-09-07'),
                (9,20,6,4,'2024-09-08 10:05','2024-09-08'),
                (9,22,8,8,'2024-09-10 12:00','2024-09-10');
            INSERT INTO cash_back VALUES
                (1,1,'2024-09-07','2024-09-07 10:02'),
                (2,1,'2024-09-06','2024-09-06 13:50'),
                (3,4,'2024-09-07','2024-09-06 13:53'),
                (4,5,'2024-09-07','2024-09-07 12:00');
            INSERT INTO regions VALUES (3,1,2,55,0),(3,2,2,6,2),(3,3,8,46,4),(4,1,2,19,0);
            INSERT INTO board VALUES(2,1,4,5),(2,1,4,5),(2,2,4,5),(3,1,7,9);
            INSERT INTO customer_totals VALUES(7,1,60,41,3),(8,1,80,0,4),(9,2,15,-6,1);
            PRAGMA query_only=ON;
        """)
        yield conn, schema


def rows(store, q):
    db, schema = store
    candidate = prepare(q, schema, "hive").candidate
    assert candidate
    assert not validate_column_bindings(candidate.sql, schema, "hive")
    return sorted(db.execute(parse_one(candidate.sql, read="hive").sql(dialect="sqlite")))


PAIR = "订单表按下单时间，时间并列时订单号较大为较晚。只保留至少两笔订单的客户，列出客户编号、末单订单号、上一单订单号和末单实付额减去上一单实付额，不减退款。"
TIME = "商品档案与订单表、退款表核对。只算有退款的订单，下单日和退款日分别取dt、dt。每张订单只算一笔。按品类列品类编号、退款订单数、首笔退款在下单当日的订单数、占比，用小数。"
DAYS = "订单表按dt选每个商品最初的两个不同销售日，保留有两个或更多销售日的商品。输出商品编号、最早销售日、第二销售日、这两个日期全部订单的付款金额合计，无需扣除退款。"
DAILY = "城市销售日报，各城市当天净额低于自身的日均净额，日均只在有记录的日期计算。列出城市编码、日报天数、低于日均的天数、低于日均的日子的退款金额合计。无达标日也列出，填0。"
BOARD = "业务看板统计期内各品类，按统计日统计，每个品类每日仅取一份。返回品类编号、统计日期数、品类订单总量、品类净销售额之和。"
SELECTION = (
    "按城市统计用户购买汇总，列出城市编码、买家总数、累计净额为正的买家数、占比、累计支付金额总和。"
)


def test_last_orders_have_a_total_order_and_signed_payment_difference(store):
    assert rows(store, PAIR) == [(7, 4, 2, 66), (9, 8, 6, 4)]
    assert rows(store, PAIR.replace("较大", "较小")) == [(7, 2, 4, -66), (9, 8, 6, 4)]
    assert rows(
        store, PAIR.replace("末单实付额减去上一单实付额", "上一单实付额减去末单实付额")
    ) == [(7, 4, 2, -66), (9, 8, 6, -4)]


def test_refund_event_time_is_independent_of_the_order_time(store):
    assert rows(store, TIME) == [(5, 3, 2, 2 / 3)]
    assert rows(store, TIME.replace("首笔", "最后一次")) == [(5, 3, 1, 1 / 3)]
    assert rows(
        store, TIME.replace("dt、dt", "创建时间、退款时间").replace("首笔", "最后一次")
    ) == [(5, 3, 2, 2 / 3)]


def test_sale_day_is_aggregated_before_sequence_numbering(store):
    assert rows(store, DAYS) == [(20, "2024-09-06", "2024-09-07", 65)]
    assert rows(store, DAYS.replace("两", "三").replace("第二", "第三")) == [
        (20, "2024-09-06", "2024-09-08", 69)
    ]


def test_dashboard_uses_both_entity_and_day_to_deduplicate(store):
    assert rows(store, BOARD) == [(2, 2, 8, 10), (3, 1, 7, 9)]


def test_daily_selection_and_sum_use_independently_bound_fields(store):
    assert rows(store, DAILY) == [(3, 3, 1, 2), (4, 1, 0, 0)]
    assert rows(store, DAILY.replace("低于", "高于")) == [(3, 3, 2, 4), (4, 1, 0, 0)]


def test_multi_projection_counts_the_entity_named_by_the_source(store):
    assert rows(store, SELECTION) == [(1, 2, 1, 0.5, 140), (2, 1, 0, 0, 15)]
    assert rows(
        store,
        "订单原表按用户分组，列出用户ID、订单数、支付金额至少20元的订单数、占比、不同商品数、支付金额总和。",
    ) == [(7, 3, 2, 2 / 3, 2, 125), (8, 1, 1, 1.0, 1, 20), (9, 2, 0, 0, 2, 12)]
    assert rows(
        store,
        "城市销售日报按城市给出城市编码、天数、订单数合计、退款金额为正的天数及占比。",
    ) == [(3, 3, 12, 2, 2 / 3), (4, 1, 2, 0, 0)]


@pytest.mark.parametrize(
    "query",
    [
        PAIR + "只看支付额为正的订单。",
        PAIR.replace("较大为较晚", "相同时任意"),
        PAIR.replace("至少两笔", "至少三笔"),
        PAIR + "差值取绝对值。",
        DAYS.replace("第二销售日", "第三销售日"),
        DAYS.replace("无需扣除退款", "扣除退款"),
        TIME.replace("dt、dt", "创建时间、dt"),
        TIME.replace("只算有退款", "只算无退款"),
        TIME + "同时给出最后一次退款日期。",
        TIME + "只看有两次退款的订单。",
        DAILY.replace("低于日均的天数", "超过日均的天数"),
        DAILY.replace("自身", "全站"),
        BOARD.replace("每日", "跨天"),
        SELECTION.replace("买家总数、", ""),
        SELECTION.replace("累计净额为正", "累计净额为正且下单两次"),
        SELECTION + "只看过去两周。",
        SELECTION.replace("累计支付金额总和", "买家姓名"),
    ],
)
def test_conflicting_or_unbound_constraints_preserve_original(store, query):
    assert prepare(query, store[1], "hive").candidate is None


def test_period_grouping_preserves_projection_order_and_time_key(store):
    assert rows(
        store, "以订单原表的dt按用户和自然月统计，列出年月、用户ID、订单数、付款总额。"
    ) == [("2024-09", 7, 3, 125), ("2024-09", 8, 1, 20), ("2024-09", 9, 2, 12)]
    assert rows(store, "按城市统计城市销售日报，列出城市编码、订单总量、天数。") == [
        (3, 12, 3),
        (4, 2, 1),
    ]
    assert not prepare(
        "按城市和月份统计用户购买汇总，列出城市编码、年月、累计支付金额合计。", store[1], "hive"
    ).candidate
    assert not prepare(
        "订单表按买家和月份统计，列出买家ID、年月、订单数。", store[1], "hive"
    ).candidate
