"""组合范围与改写的独立执行用例。按维度、度量、时间优先级分别替换，检查条件局部性。"""

from contextlib import closing
import sqlite3

import pytest
from sqlglot import parse_one

from core.sql.candidate_selection import prepare
from core.sql.column_binding import validate_column_bindings

TABLES = {
    "product_sales": "order_id user_id goods_id dt create_time pay_amount",
    "product_names": "goods_id goods_name",
    "detail_lines": "order_id user_id goods_name category_id category_name gender pay_amount refund_amount net_sales_amount",
    "membership": "city_code user_id total_order_cnt total_pay_amount total_net_amount",
    "regional_days": "dt city_code province_name province_code order_cnt net_sales_amount pay_amount refund_amount",
    "segment_days": "dt category_id order_cnt net_sales_amount pay_amount refund_amount",
}


@pytest.fixture
def warehouse():
    with closing(sqlite3.connect(":memory:")) as db:
        schema = {"tables": [], "columns": []}
        for name, columns in TABLES.items():
            schema["tables"].append({"table_name": name})
            for key in columns.split():
                schema["columns"].append(dict(table_name=name, column_name=key, column_type="INT"))
            db.execute(f"CREATE TABLE {name}({','.join(columns.split())})")
        db.executescript("""
        INSERT INTO product_sales VALUES
          (1,18,3,1,1,12),(2,18,3,1,1,8),(3,19,3,2,2,20),(4,19,4,2,2,4),
          (5,18,6,4,4,10),(6,20,6,5,5,0),(7,21,6,7,7,90),(8,20,4,5,5,4);
        INSERT INTO product_names VALUES (3,'M'),(4,'N'),(6,'R');
        INSERT INTO membership VALUES (1,18,3,24,16),(1,19,3,28,9),(1,20,5,48,11),(2,21,2,0,0);
        INSERT INTO detail_lines VALUES
          (20,7,'J1',1,'乐器','F',8,0,8),
          (21,8,'J2',1,'乐器','M',15,0,15),
          (22,9,'J1',1,'乐器','M',10,4,6),
          (23,10,'J1',1,'乐器','M',7,0,7),
          (24,11,'K1',2,'图书','M',6,0,6);
        INSERT INTO regional_days VALUES
          (1,5,'A',10,3,2,7,5),(1,6,'A',10,1,1,4,3),(1,7,'A',10,4,0,0,0),
          (2,5,'A',10,4,8,10,2),(2,6,'A',10,1,9,10,1),
          (4,5,'A',10,4,8,10,2),(4,6,'A',10,1,7,8,1),(6,5,'A',10,4,3,4,1),
          (5,8,'B',11,3,0,0,0),(5,9,'B',11,1,0,0,0);
        INSERT INTO segment_days VALUES
          (1,1,3,1,0,0),(3,1,1,1,0,0),(5,1,4,1,0,0),(1,2,1,1,1,0);
        PRAGMA query_only=ON;
        """)
        yield db, schema


def run(warehouse, text):
    db, schema = warehouse
    c = prepare(text, schema, "hive").candidate
    assert c, text
    assert not validate_column_bindings(c.sql, schema, "hive")
    rows = db.execute(parse_one(c.sql, read="hive").sql(dialect="sqlite"))
    return list(rows)


DETAIL = "订单明细里，性别为M，品类名为「乐器」，退款额等于0。输出订单编号、商品名和买家编号，按订单编号降序。"
RATIO = "省份名称和日期按城市销售日报汇总，至少有两座不同城市上报。输出日期、上报的城市数量、省份名称和当日退款金额除以当日实付金额的结果。分母为零返回空值。"
NEIGHBOR = "城市销售日表，按城市按日期升序比较。订单量不低于前一期与后一期，有记录的相邻两期出日报时比较，缺少一期不参与。输出城市代码、日期、当日订单量、前一期订单量、后一期订单量。"
SHARE = "至少有两位买家的商品，按订单原表汇总个人实付额占该商品总实付额五成以上，恰好五成也保留。给出商品编号、买家ID、该买家的实付总额、商品实付总额。"
RANGE = "订单表实付额不到15元，零元和负数一律排除，退款不扣。按实付额从低到高列出订单编号和实付额，相同时按订单编号降序。"
SUBSET = "按商品类目统计订单明细，分性别要四列，品类编号、M组支付额合计、F组支付额合计，还有F组减M组。某组缺失填零。"
ORDERED = "按订单表查每款商品，同一个人购买同一款商品时按下单时间排序，时间相同的订单号大的算在前面，第一次为首购，之后为复购。每个有复购的商品输出商品编号、首购平均实付额、复购平均实付额和前者减后者。两组均按订单求均值。"
HALF = "用户购买汇总，按城市和累计下单次数从多到少、用户编号降序，选取前一半人，人数向上取整。列出城市代码、全市用户人数、入选人数、入选用户的累计支付金额总和除以全市所有用户累计支付金额总和的结果，比重用小数，分母为零就写空值。"


def test_attribute_filters_and_amount_must_apply_to_the_same_row(warehouse):
    assert run(warehouse, DETAIL) == [(23, "J1", 10), (21, "J2", 8)]
    assert run(
        warehouse,
        DETAIL.replace("品类名为「乐器」", "商品名称为“J1”").replace("退款额等于0", "退款额超过2"),
    ) == [(22, "J1", 9)]


def test_province_ratios_qualify_at_reporting_day_and_keep_zero_denominator(warehouse):
    assert sorted(run(warehouse, RATIO)) == [
        (1, 3, "A", 8 / 11),
        (2, 2, "A", 0.15),
        (4, 2, "A", 3 / 18),
        (5, 2, "B", None),
    ]
    changed = (
        RATIO.replace("至少有两座", "超过两座")
        .replace("省份名称", "省编码")
        .replace("退款金额除以当日实付金额", "实付金额除以当日退款金额")
    )
    assert run(warehouse, changed) == [(1, 3, 10, 11 / 8)]


def test_actual_observation_order_preserves_gaps_and_strictness(warehouse):
    assert sorted(run(warehouse, NEIGHBOR)) == [(5, 2, 4, 3, 4), (5, 4, 4, 4, 4), (6, 2, 1, 1, 1)]
    assert sorted(run(warehouse, NEIGHBOR.replace("不低于", "高于").replace("订单量", "净额"))) == [
        (6, 2, 9, 1, 7)
    ]
    assert run(
        warehouse,
        NEIGHBOR.replace("城市", "类目").replace("类目代码", "类目ID").replace("不低于", "小于"),
    ) == [(1, 3, 1, 3, 4)]


def test_repeat_purchases_are_counted_once_per_subject_in_eligibility(warehouse):
    assert sorted(run(warehouse, SHARE)) == [
        (3, 18, 20, 40),
        (3, 19, 20, 40),
        (4, 19, 4, 8),
        (4, 20, 4, 8),
        (6, 21, 90, 100),
    ]
    changed = (
        SHARE.replace("五成以上", "超过0.5")
        .replace("恰好五成也保留", "恰好0.5不算")
        .replace("买家ID", "商品档案中的商品名、买家ID")
    )
    assert run(warehouse, changed) == [(6, "R", 21, 90, 100)]
    assert run(warehouse, SHARE.replace("两位", "三位")) == [(6, 21, 90, 100)]


def test_negative_boundary_and_split_ordering(warehouse):
    assert run(warehouse, RANGE) == [(8, 4), (4, 4), (2, 8), (5, 10), (1, 12)]
    assert run(warehouse, RANGE.replace("零元和负数一律排除", "零元也保留")) == [
        (6, 0),
        (8, 4),
        (4, 4),
        (2, 8),
        (5, 10),
        (1, 12),
    ]


def test_explicit_codes_preserve_column_order_and_signed_difference(warehouse):
    assert sorted(run(warehouse, SUBSET)) == [(1, 32, 8, -24), (2, 6, 0, -6)]


def test_numeric_width_tiebreak_and_first_purchases_of_other_people(warehouse):
    assert run(warehouse, ORDERED) == [(3, 14, 12, 2)]
    assert run(warehouse, ORDERED.replace("大的算", "小的算")) == [(3, 16, 8, 8)]


def test_odd_bucket_ratio_uses_original_parent_total(warehouse):
    assert sorted(run(warehouse, HALF)) == [(1, 3, 2, 0.76), (2, 1, 1, None)]
    assert sorted(run(warehouse, HALF.replace("用户编号降序", "用户编号升序"))) == [
        (1, 3, 2, 0.72),
        (2, 1, 1, None),
    ]


@pytest.mark.parametrize(
    "q",
    [
        DETAIL.replace("M", "未知"),
        DETAIL.replace("乐器", "乐器'或'a"),
        DETAIL.replace("乐器", "X--"),
        DETAIL.replace("「乐器」", "「乐器」或者「图书」"),
        DETAIL.replace("为M", "不为M"),
        DETAIL.replace("性别为M", "女买家性别为M"),
        DETAIL + "另外附上城市名。",
        DETAIL.replace("等于0", "不等于0"),
        DETAIL.replace("品类名", "品类ID"),
        DETAIL.replace("订单明细", "用户档案"),
        RATIO.replace("分母", "退款金额"),
        RATIO.replace("上报", "退款"),
        RATIO.replace("日期", "每月"),
        RATIO.replace("除以", "平均除以"),
        RATIO.replace("实付金额", "销售额"),
        RATIO + "只保留前三名。",
        NEIGHBOR.replace("与后一期", "或后一期"),
        NEIGHBOR.replace("缺少一期不参与", "缺少一期补零"),
        NEIGHBOR.replace("前一期", "前一天"),
        NEIGHBOR.replace("前一期订单量", "前一期退款金额"),
        SHARE.replace("恰好五成", "恰好六成"),
        SHARE.replace("恰好五成也保留", "恰好五成不算"),
        SHARE.replace("两位买家", "两笔订单"),
        SHARE.replace("买家的实付", "买家的净销售"),
        SHARE + "排名前两名。",
        SHARE.replace("商品实付总额", "买家的实付总额"),
        RANGE.replace("零元和负数一律排除", "负数一律排除"),
        RANGE.replace("退款不扣", "扣退款"),
        RANGE.replace("零元和负数一律排除", "负数不要但零元也保留"),
        RANGE.replace("15元", "0元"),
        SUBSET.replace("四列", "五列"),
        SUBSET.replace("M组支付", "X组支付"),
        ORDERED.replace("两组均按订单求均值", "两组按买家求均值"),
        ORDERED.replace("时间相同", "同一天"),
        HALF.replace("向上取整", "向下取整"),
        HALF.replace("累计支付金额总和的结果", "累计净额总和的结果"),
    ],
)
def test_unknown_constraints_and_conflicting_meanings_do_not_take_over(warehouse, q):
    assert prepare(q, warehouse[1], "hive").candidate is None


@pytest.mark.parametrize("amount", ["50%", "百分之五十", "0.5", "五成"])
def test_ratio_minimum_is_converted_only_in_the_filter(warehouse, amount):
    control = run(warehouse, SHARE)
    text = SHARE.replace("五成以上", "达到" + amount)
    assert sorted(run(warehouse, text)) == sorted(control)


@pytest.mark.parametrize(
    "text",
    [
        SHARE.replace("五成以上", "达到50%") + "结果显示百分比。",
        SHARE.replace("五成以上", "达到150%"),
        SHARE.replace("五成以上", "达到60%"),
        SHARE.replace("五成以上", "达到50%").replace("按订单原表", "只看今年按订单原表"),
        RATIO.replace("退款金额", "退款金额占比50%"),
        RANGE.replace("不到15元", "不到10%"),
    ],
)
def test_quantity_units_and_duplicate_thresholds_are_not_interchangeable(warehouse, text):
    assert prepare(text, warehouse[1], "hive").candidate is None
