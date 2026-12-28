"""异名来源、独立度量和统计范围。查询必须同时通过绑定及小数据集执行。"""

from contextlib import closing
import sqlite3

import pytest
from sqlglot import parse_one

from core.sql.candidate_selection import prepare
from core.sql.column_binding import validate_column_bindings


SCHEMA = {
    "receipts": "order_id goods_id user_id create_time pay_amount dt",
    "reversals": "refund_id order_id refund_amount refund_time dt",
    "clients": "user_id city_code register_time",
    "by_customer": "user_id city_code total_order_cnt total_net_amount total_pay_amount",
    "activity": "user_id dt day_order_cnt day_pay_amount",
    "lines": "order_id goods_id category_id gender net_sales_amount pay_amount",
    "board": "stat_date category_id global_order_cnt category_order_cnt global_buyer_cnt category_buyer_cnt",
    "catalogue": "goods_id category_id",
}


@pytest.fixture
def sample():
    meta = dict(tables=[], columns=[])
    with closing(sqlite3.connect(":memory:")) as db:
        for name, fields in SCHEMA.items():
            meta["tables"].append(dict(table_name=name))
            for field in fields.split():
                meta["columns"].append(dict(table_name=name, column_name=field, column_type="INT"))
            db.execute(f"CREATE TABLE {name} ({','.join(fields.split())})")
        db.executescript("""
        INSERT INTO receipts VALUES
          (1,50,7,'2024-02-13 11:00',8,'2024-02-13'),
          (2,50,7,'2024-02-13 11:00',10,'2024-02-13'),
          (3,50,9,'2024-03-07 08:00',4,'2024-03-07'),
          (4,51,9,'2024-03-07 08:00',9,'2024-03-07'),
          (5,50,7,'2024-03-08 12:00',12,'2024-03-08');
        INSERT INTO reversals VALUES
          (11,1,1,'2024-03-05','2024-02-13'), (12,1,2,'2024-03-05','2024-02-14'),
          (13,1,3,'2024-03-06','2024-03-06'), (14,2,5,'2024-03-07','2024-03-07');
        INSERT INTO clients VALUES (7,31,1),(9,44,1),(10,55,1);
        INSERT INTO by_customer VALUES (7,2,7,25,30),(8,2,7,0,12),(9,2,9,10,18),(10,3,2,0,0);
        INSERT INTO activity VALUES (7,1,2,3),(7,2,0,0),(7,3,3,8),(7,4,1,4),(8,4,1,5);
        INSERT INTO lines VALUES (1,50,6,'F',8,10),(2,50,6,'M',4,8),(3,50,6,'F',5,8),(4,51,7,'M',3,4);
        INSERT INTO board VALUES (1,1,10,4,5,3),(1,1,10,4,5,3),(1,2,10,6,5,3),(2,1,3,3,2,2);
        INSERT INTO catalogue VALUES (50,3),(51,4);
        PRAGMA query_only=ON;
        """)
        yield db, meta


def query(sample, question):
    db, meta = sample
    candidate = prepare(question, meta, "hive").candidate
    assert candidate, question
    assert not validate_column_bindings(candidate.sql, meta, "hive")
    return list(db.execute(parse_one(candidate.sql, read="hive").sql(dialect="sqlite")))


RANGE = "订单原表实付额不低于8元并且小于12元，按原金额不减退款。输出订单ID、实付额，按金额降序。"
MONTH = "按退款流水的dt每月统计，给出月份、最大退款额、退款次数、平均退款金额、退款金额合计。"
ORDERS = "按订单原表dt每月统计，列出月份、订单量、付款总额。"
DAY = "买家日订单汇总，比较每位用户的首个下单日和后续下单日，列出买家编号、首日实付额合计、后续下单日的平均实付额和后续下单日的天数。没有再下单的用户也保留，天数填零、均值留空。"
SEX = "订单明细按商品统计性别，女为F、男为M。输出商品编号、男性支付金额合计、女性支付金额合计、后者减前者。"
FIRST = "订单原表，统计用户对同一商品的首购与复购。创建时间相同则订单号小的在前，只有同一用户再次购买才算复购。只保留有复购的商品。输出商品编号、复购的平均实付额、首购的平均实付额和前者减后者。"
DASH = "业务看板每日给出统计日、各类目订单数总和、全站订单量、后者减前者。全站每日取一份，每个类目每天取一份。"
CITIES = "按城市统计用户购买汇总，只保留超过2名买家的城市。每个城市输出城市编码、累计净额为正的用户数、全部用户数及累计实付额合计。"
PART = "用户购买汇总，每个城市累计订单数降序，买家ID升序，奇数时前半多分一人。输出城市编码、总人数、后半人数和后半累计净额占全市累计净额的比重，分母为零返回空值。"
REFUNDS = "按用户档案的注册城市统计所有有注册用户的城市，订单原表和退款记录。给出城市代码、至少退过一次的订单数、至少退过三次的订单数和这批退过三次及以上的订单原实付额总和，无退款填零。"
SAME_DAY = "用订单表、商品资料和退款记录核对，只看有退款的订单，下单日与退款日均用dt和dt。一单多笔退款只计一次。给出品类ID、退款订单总数、首笔退款日等于下单日的订单数、占比，用小数。"
PAIR = "查订单原表的每位用户，至少两单，创建时间一致的订单号越小越新，给出用户ID、最新订单号、上一单订单号和上一单支付额减最新一单支付额，不扣掉退款。"


def test_details_and_independent_period_measures(sample):
    assert query(sample, RANGE) == [(2, 10), (4, 9), (1, 8)]
    assert sorted(query(sample, MONTH)) == [("2024-02", 2, 2, 1.5, 3), ("2024-03", 5, 2, 4, 8)]
    assert sorted(query(sample, ORDERS)) == [("2024-02", 2, 18), ("2024-03", 3, 25)]


def test_daily_scope_and_empty_followup(sample):
    assert sorted(query(sample, DAY)) == [(7, 3, 6, 2), (8, 5, None, 0)]


def test_first_and_repeat_average_all_orders_with_no_self_join(sample):
    assert query(sample, FIRST) == [(50, 11, 6, 5)]
    assert query(sample, FIRST.replace("订单号小", "订单号大")) == [(50, 10, 7, 3)]


def test_gender_scopes_and_directions(sample):
    assert sorted(query(sample, SEX)) == [(50, 8, 18, 10), (51, 4, 0, -4)]
    assert sorted(query(sample, SEX.replace("支付金额", "净额"))) == [
        (50, 4, 13, 9),
        (51, 3, 0, -3),
    ]


def test_aggregate_deduplicates_at_each_level(sample):
    assert sorted(query(sample, DASH)) == [(1, 10, 10, 0), (2, 3, 3, 0)]
    assert sorted(query(sample, DASH.replace("订单数", "买家数").replace("订单量", "用户数"))) == [
        (1, 6, 5, -1),
        (2, 2, 2, 0),
    ]


def test_group_size_independent_of_positive_buyers(sample):
    assert query(sample, CITIES) == [(2, 2, 3, 60)]


def test_ranking_target_and_share_denominator_are_independent(sample):
    assert sorted(query(sample, PART)) == [(2, 3, 1, 0), (3, 1, 0, None)]
    assert sorted(
        query(
            sample,
            PART.replace("后半", "前半").replace("净额", "实付额").replace("ID升序", "ID降序"),
        )
    ) == [(2, 3, 2, 0.5), (3, 1, 1, None)]


def test_minimum_multiplicity_never_duplicates_amount(sample):
    assert sorted(query(sample, REFUNDS)) == [(31, 2, 1, 8), (44, 0, 0, 0), (55, 0, 0, 0)]
    assert query(sample, SAME_DAY) == [(3, 2, 1, 0.5)]
    assert sorted(query(sample, PAIR)) == [(7, 5, 1, -4), (9, 3, 4, 5)]


@pytest.mark.parametrize(
    "question",
    [
        RANGE.replace("不减退款", "扣除退款"),
        RANGE.replace("小于12元", "小于5元"),
        RANGE.replace("并且", "或者"),
        RANGE.replace("不低于", "不高于"),
        RANGE + "并列再按用户排序。",
        MONTH.replace("dt", "退款时间"),
        MONTH + "只看成功的退款。",
        MONTH.replace("退款次数", "退款订单数"),
        MONTH.replace("每月", "每季度"),
        ORDERS.replace("dt", "创建时间"),
        DAY.replace("均值留空", "均值填零"),
        SEX.replace("男为M", "男为A"),
        SEX + "只保留男女都有订单的商品。",
        FIRST.replace("订单号小的在前", "任意一单"),
        FIRST.replace("复购的平均实付额", "复购的实付额合计"),
        DASH.replace("每个类目每天取一份", "只按日期去重"),
        DASH.replace("全站订单量", "全站净销售额"),
        CITIES.replace("超过2名买家", "超过2笔订单"),
        PART.replace("奇数时前半", "奇数时后半"),
        PART.replace("占全市累计净额", "占全市累计支付额"),
        REFUNDS.replace("退过三次及以上", "退过两次及以上"),
        SAME_DAY.replace("一单多笔退款只计一次", "每笔退款都参与计算"),
        PAIR.replace("不扣掉退款", "扣掉退款"),
    ],
)
def test_skip_unbound_scope_or_conflicting_measure(sample, question):
    assert prepare(question, sample[1], "hive").candidate is None


def test_daily_vs_monthly_refunds_and_detail_ranges(sample):
    assert query(
        sample, "退款记录，退款金额至少2元且不超过3元。给出退款单号、订单号、退款金额，按金额降序。"
    ) == [(13, 1, 3), (12, 1, 2)]
    assert sorted(query(sample, "按退款流水dt每天统计，列出日期、退款次数和退款金额合计。")) == [
        ("2024-02-13", 1, 1),
        ("2024-02-14", 1, 2),
        ("2024-03-06", 1, 3),
        ("2024-03-07", 1, 5),
    ]
    assert sorted(
        query(sample, "订单原表dt按月统计，返回不同买家数、月份、去重商品数和支付总额。")
    ) == [(1, "2024-02", 1, 18), (2, "2024-03", 2, 25)]
    assert sorted(query(sample, "每月按退款流水dt汇总，返回月份、去重订单数和退款总额。")) == [
        ("2024-02", 1, 3),
        ("2024-03", 2, 8),
    ]


def test_condition_order_and_empty_groups(sample):
    assert sorted(query(sample, DAY.replace("天数填零、均值留空", "均值留空、天数填零"))) == [
        (7, 3, 6, 2),
        (8, 5, None, 0),
    ]
    assert sorted(
        query(sample, SEX.replace("支付金额合计", "平均支付金额") + "某一性别缺失时填0。")
    ) == [(50, 8, 9, 1), (51, 4, 0, -4)]


@pytest.mark.parametrize(
    "question",
    [
        "原始订单按dt每月统计，返回月份、退款笔数、退款金额合计。",
        "按退款明细dt按月统计，给出年月、每单平均退款金额。",
        "订单原表按支付额升序，支付额达到3元，输出订单号和支付额。",
        "退款记录，退款金额至少2元且每笔实付额少于3元。给出退款单号、订单号和退款金额。",
        "订单原表，支付额至少10元，订单号以A开头。返回订单号、支付额。",
        FIRST.replace("前者减后者", "首购退款额减复购退款额"),
        SEX.replace("女为F", "女为f"),
        SEX.replace("按商品统计", "按注册城市统计"),
        DASH.replace("后者减前者", "类目净销售额减去全站净销售额"),
        PART.replace("总人数", "人数和累计支付金额"),
        SAME_DAY.replace("首笔退款日等于下单日", "首次退款日不等于下单日"),
        REFUNDS.replace("注册城市", "收货城市"),
    ],
)
def test_unbound_detail_period_and_data_sources_fall_back(sample, question):
    assert prepare(question, sample[1], "hive").candidate is None
