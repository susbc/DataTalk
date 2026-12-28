"""数仓候选的跨表、分母范围、窗口边界、同义问法和拒绝分支。

所有表与字段使用独立命名。示例含同单多次退款、时间并列、缺失日报、
没有订单的日报、同一商品的多个买家和不同城市的不同买家。
"""

from contextlib import closing
import sqlite3

import pytest
from sqlglot import parse_one

from core.chain.query_plan import QueryPlan
from core.sql.candidate_plan import Catalog
from core.sql.column_binding import validate_column_bindings
from core.sql.warehouse_candidates import build


@pytest.fixture
def facts(request):
    columns = {
        "sales": {
            "ticket": "订单号",
            "person": "用户ID",
            "sku": "商品ID",
            "posted": "下单时间",
            "paid": "支付金额",
        },
        "returns_log": {
            "rid": "退款单ID",
            "ticket": "订单号",
            "cash": "退款金额",
            "refund_day": "统计日期",
        },
        "members": {"person_id": "用户ID", "location": "城市编码", "joined_at": "注册时间"},
        "geography": {"city": "城市编码", "region": "省份编码"},
        "products": {"item": "商品ID", "division": "类目ID", "title": "商品名称"},
        "buyers": {
            "city": "城市编码",
            "client": "用户ID",
            "purchases": "累计订单数",
            "net": "累计净销售额",
        },
        "activity": {
            "person": "用户ID",
            "period": "统计日期",
            "qty": "当日订单数",
            "amount": "当日支付金额",
        },
        "stats": {"sale_day": "统计日期", "area": "城市编码", "units": "订单数", "net": "净销售额"},
        "categories": {
            "sale_day": "统计日期",
            "division": "类目ID",
            "units": "订单数",
            "amount": "支付金额",
        },
        "panorama": {
            "observed": "统计日期",
            "units": "全站订单数",
            "net": "大盘总净销售额",
            "partition_key": "分区日期",
        },
    }
    metadata = {"tables": [], "columns": []}
    with closing(sqlite3.connect(":memory:")) as db:
        for name, fields in columns.items():
            metadata["tables"].append({"table_name": name})
            definitions = []
            for key, title in fields.items():
                kind = (
                    "INT"
                    if key in {"qty", "cash", "paid", "amount", "net", "purchases", "units"}
                    else "STRING"
                )
                definitions.append(f"{key} {kind}")
                metadata["columns"].append(
                    dict(table_name=name, column_name=key, column_type=kind, column_comment=title)
                )
            db.execute(f"CREATE TABLE {name}({','.join(definitions)})")
        db.executescript("""
            INSERT INTO sales VALUES
            ('a2','A','p1','2023-01-01',60),
            ('a1','A','p2','2023-01-01',60),
            ('a3','A','p1','2023-01-02',30),
            ('b1','B','p1','2022-12-29',15),
            ('b2','B','p3','2023-01-02',45),
            ('c1','C','p3','2022-12-01',0);
            INSERT INTO returns_log VALUES
            ('x','a1',11,'2023-01-03'), ('y','a1',7,'2023-01-03'),
            ('z','a2',18,'2023-01-05'), ('w','b2',5,'2023-01-03');
            INSERT INTO members VALUES ('A','T1','2021-01'), ('B','T1','2021-02'), ('C','T2','2021-01');
            INSERT INTO geography VALUES ('T1','S'),('T2','P');
            INSERT INTO products VALUES ('p1','s1','礼品'),('p2','s1','文具'),('p3','s2','用品');
            INSERT INTO buyers VALUES ('T1','A',3,114), ('T1','B',2,55), ('T2','C',1,0);
            INSERT INTO activity VALUES
            ('A','2022-12-31',1,3),('A','2023-01-01',0,100),
            ('A','2023-01-08',3,9),('A','2023-01-21',1,5), ('B','2023-01-22',1,80);
            INSERT INTO stats VALUES ('1','T1',2,18),('2','T1',1,2),('1','T2',1,10);
            INSERT INTO categories VALUES ('1','C1',1,80),('2','C1',3,20),('1','C2',1,20);
            INSERT INTO panorama VALUES
            ('2023-01-30', 5, 31, '2023-02-25'), ('2023-01-30', 5, 31, '2023-01-30'),
            ('2023-01-31', 5, 31, '2023-01-31'), ('2023-02-01', 9, 13, '2023-01-31'),
            ('2024-01-30', 7, 30, '2024-01-30');
        """)
        if extra := getattr(request, "param", ""):
            db.executescript(extra)
        db.execute("PRAGMA query_only=ON")
        yield db, metadata


def rows(facts, question):
    db, metadata = facts
    catalog = Catalog(metadata, "hive")
    candidate = build(QueryPlan.from_question(question), catalog)
    assert candidate and candidate.stages
    assert not validate_column_bindings(candidate.sql, metadata, "hive")
    tree = parse_one(candidate.sql, read="hive")
    assert len(tree.selects) == candidate.columns
    return db.execute(tree.sql(dialect="sqlite")).fetchall()


REFUNDS = "按退款流水的dt每日列日期、退款笔数和退款金额合计，日期降序。"
DAILY = (
    "用户每日订单汇总里，找出支付合计比上一次下单日下降的买家，给出用户ID、日期、上次合计和差额。"
)
PRIOR = "买家从原始订单按下单时间先后逐单核对，同一时间订单号升序。要用户ID、订单号、支付金额和本单之前的累计支付金额，第一单记零。"
BEST = "原始订单里，每个用户支付金额最高的一单占多少？同额取创建时间最早、然后订单号最小的。只列总支付金额大于0的用户。给出用户ID、订单号、支付金额和占比。"
EARLIEST = "用户首单退款占全部退款的比例。用原始订单和退款记录，按下单时间最早、订单号最小取首单，累计退款为正的买家给出用户ID、首单订单号、首单退款额和比例，首单没有退款时记0。"
PRODUCTS = "从商品资料和原始订单及退款记录汇总各类目退款金额最高的商品，退款总额为正，同额并列都保留。只要类目ID、商品编号、商品名称和退款总额。"
REGION = "按注册城市看人均净消费，原始订单支付减去全部退款金额，列城市编码、买家数、净消费总额和人均净消费额。"
CATEGORY = "用类目销售日报汇总所有日期的支付额，按类目等权求平均。列高于均值的类目ID、总额和差额。"
ITEM = "从原始订单查商品在注册城市中至少有两名不同用户的情况。按商品ID、商品名称、城市编码列出用户去重数和首次下单时间。"
SUMMARY = "看用户购买汇总，城市编码、买家人数、累计订单数和平均每单净销售额。净额之和除以累计订单数。要求用户数至少2。"


@pytest.mark.parametrize(
    "amount,expected",
    [
        ("排除单笔退款不足7元", [("2023-01-05", 1, 18), ("2023-01-03", 2, 18)]),
        ("单笔退款达到7.00元", [("2023-01-05", 1, 18), ("2023-01-03", 2, 18)]),
        ("单笔退款超过7元", [("2023-01-05", 1, 18), ("2023-01-03", 1, 11)]),
        ("单笔退款不超过7元", [("2023-01-03", 2, 12)]),
        ("单笔退款至少7.5元", [("2023-01-05", 1, 18), ("2023-01-03", 1, 11)]),
        ("11元以下的单笔退款不计入", [("2023-01-05", 1, 18), ("2023-01-03", 1, 11)]),
    ],
)
def test_amount_condition_is_local_to_refund(facts, amount, expected):
    assert rows(facts, amount + "，" + REFUNDS) == expected
    assert rows(facts, amount + "，" + REFUNDS.replace("降序", "升序")) == expected[::-1]
    assert rows(facts, amount + "，" + REFUNDS.replace("日期降序", "从最近一天往回排")) == expected


def test_rolling_sum_stops_before_order_and_breaks_same_time_ties(facts):
    assert sorted(rows(facts, PRIOR)) == [
        ("A", "a1", 60, 0),
        ("A", "a2", 60, 60),
        ("A", "a3", 30, 120),
        ("B", "b1", 15, 0),
        ("B", "b2", 45, 15),
        ("C", "c1", 0, 0),
    ]


def test_day_gap_does_not_change_previous_event(facts):
    assert rows(facts, DAILY) == [("A", "2023-01-21", 9, 4)]
    assert rows(facts, DAILY.replace("下降", "上升")) == [("A", "2023-01-08", 3, 6)]


def test_order_share_uses_whole_buyers_denominator(facts):
    assert sorted(rows(facts, BEST)) == [("A", "a1", 60, 0.4), ("B", "b2", 45, 0.75)]
    assert sorted(rows(facts, EARLIEST)) == [("A", "a1", 18, 0.5), ("B", "b1", 0, 0)]


def test_rank_only_after_refund_aggregation(facts):
    assert sorted(rows(facts, PRODUCTS)) == [
        ("s1", "p1", "礼品", 18),
        ("s1", "p2", "文具", 18),
        ("s2", "p3", "用品", 5),
    ]


def test_preaggregate_refunds_to_avoid_duplicating_order_payments(facts):
    assert sorted(rows(facts, REGION)) == [("T1", 2, 169, 84.5), ("T2", 1, 0, 0)]
    assert sorted(rows(facts, REGION.replace("城市编码", "省份编码"))) == [
        ("P", 1, 0, 0),
        ("S", 2, 169, 84.5),
    ]


def test_group_average_is_over_totals_not_daily_rows(facts):
    assert rows(facts, CATEGORY) == [("C1", 100, 40)]
    assert rows(facts, CATEGORY.replace("支付额", "订单量")) == [("C1", 4, 1.5)]
    city = (
        CATEGORY.replace("类目", "城市").replace("城市ID", "城市编码").replace("支付额", "净销售额")
    )
    assert rows(facts, city.replace("高于", "低于")) == [("T2", 10, 5)]


def test_count_distinct_buyers_in_each_item_and_city(facts):
    assert rows(facts, ITEM) == [("p1", "礼品", "T1", 2, "2022-12-29")]
    assert rows(facts, ITEM.replace("首次", "末次")) == [("p1", "礼品", "T1", 2, "2023-01-02")]
    assert rows(facts, ITEM.replace("两名", "三名")) == []


def test_weighted_order_average_preserves_city_threshold(facts):
    assert rows(facts, SUMMARY) == [("T1", 2, 5, 33.8)]
    assert rows(facts, SUMMARY.replace("用户数至少2", "有三位以上买家")) == []


@pytest.mark.parametrize(
    "text",
    [
        PRIOR.replace("记零", "不显示"),
        PRIOR + "只看当天订单。",
        PRIOR + "还要列商品。",
        DAILY + "前一天必须有交易",
        DAILY + "要求两次必须相邻",
        DAILY + "按自然日",
        DAILY + "只看本月",
        BEST + "并列全部保留",
        EARLIEST + "使用首笔退款",
        EARLIEST + "保留2位",
        EARLIEST + "首单必须有退款",
        PRODUCTS + "不含并列",
        PRODUCTS + "并列按商品ID升序只选一款",
        CATEGORY + "按订单数加权",
        CATEGORY + "城市也要给出",
        CATEGORY + "增加类目退款总额",
        "退款额达到5元且不超过9元。" + REFUNDS,
        "退款总额至少5元。" + REFUNDS,
        "退款达到5元。" + REFUNDS + "列出日期、笔数、金额、最大值。",
        "未达到5元。" + REFUNDS,
        "达到7元。" + REFUNDS + "去重。",
        SUMMARY + "用户数至少3",
        SUMMARY + "只列最近30天",
        SUMMARY + "用每人均值权重",
        REGION + "另外还要省名",
        REGION + "排除全额退款订单",
        REGION + "再加一列。",
        ITEM + "另列首次下单金额",
    ],
)
def test_ambiguous_scope_not_compiled(facts, text):
    assert build(QueryPlan.from_question(text), Catalog(facts[1], "hive")) is None


def test_incompatible_order_keys(facts):
    _, metadata = facts
    for field in metadata["columns"]:
        if field["table_name"] == "returns_log" and field["column_name"] == "ticket":
            field["column_type"] = "INT"
    with pytest.raises(ValueError, match="关联键"):
        build(QueryPlan.from_question(REGION), Catalog(metadata, "hive"))


def test_dialect_and_ambiguous_tables(facts):
    _, metadata = facts
    plan = QueryPlan.from_question(PRIOR)
    assert build(plan, Catalog(metadata, "mysql")) is None
    metadata["tables"].append({"table_name": "sales_other"})
    metadata["columns"].extend(
        [
            dict(row, table_name="sales_other")
            for row in metadata["columns"]
            if row["table_name"] == "sales"
        ]
    )
    with pytest.raises(ValueError):
        build(plan, Catalog(metadata, "hive"))


DASHBOARD = "从大盘看全站销售，每天重复的指标只算一次。统计日期按月汇总，列年月、有记录的天数、全站订单量和净销售额合计。"
SERIES = "城市销售日报每期按日期升序算平均。用本期和前两期，缺报跳过，不足3期就用已有数据。列城市编码、日期、净销售额和均值。"
CHANGES = "从原始订单按每位用户下单时间先后看相邻两单，同一时刻订单编号升序。商品信息中的品类不同才计，按前一单品类ID、后一单品类ID统计转换次数和去重用户数。"
FOCUS = "按用户资料中的注册城市分析原始订单和商品目录，列城市代码、注册用户数、只买过一个品类的人数，其中至少买过2款不同商品的人数。没下单的仍计入注册人数，没有人记零。"
FIRST_REFUND = "以原始订单创建时间和订单号升序确定第一单，累计退款金额大于零的买家，给出买家ID、订单号、第一单退款额、它占买家退款总额的比例。第一单没退过时金额和比例写零。"


def test_monthly_totals_collapse_repeated_site_facts_not_equal_distinct_days(facts):
    expected = [("2023-01", 2, 10, 62), ("2023-02", 1, 9, 13), ("2024-01", 1, 7, 30)]
    assert sorted(rows(facts, DASHBOARD)) == expected
    variant = (
        DASHBOARD.replace("大盘", "业务看板")
        .replace("只算一次", "去重")
        .replace("订单量", "订单笔数")
    )
    assert sorted(rows(facts, variant)) == expected


@pytest.mark.parametrize(
    "facts", ["INSERT INTO stats VALUES ('9','T1',1,12), ('7','T1',1,4);"], indirect=True
)
def test_rolling_average_counts_observations_and_includes_partial_windows(facts):
    expected = [
        ("T1", 1, 18, 18),
        ("T1", 2, 2, 10),
        ("T1", 7, 4, 8),
        ("T1", 9, 12, 6),
        ("T2", 1, 10, 10),
    ]
    assert sorted(rows(facts, SERIES)) == expected
    assert sorted(rows(facts, SERIES.replace("本期和前两期", "含本期的近三期"))) == expected
    shorter = SERIES.replace("前两期", "前1期").replace("不足3期", "不足2期")
    assert sorted(rows(facts, shorter)) == [
        ("T1", 1, 18, 18),
        ("T1", 2, 2, 10),
        ("T1", 7, 4, 3),
        ("T1", 9, 12, 8),
        ("T2", 1, 10, 10),
    ]


def test_rolling_average_can_change_grain_and_metric(facts):
    by_category = (
        SERIES.replace("城市编码", "品类ID").replace("城市", "品类").replace("净销售额", "支付金额")
    )
    assert sorted(rows(facts, by_category)) == [
        ("C1", 1, 80, 80),
        ("C1", 2, 20, 50),
        ("C2", 1, 20, 20),
    ]
    assert rows(facts, CATEGORY.replace("差额", "比平均值多出的金额")) == [("C1", 100, 40)]


@pytest.mark.parametrize(
    "facts",
    [
        """
    INSERT INTO sales VALUES
        ('a4','A','p3','2023-02-03',44),
        ('a5','A','p1','2023-02-06',28),
        ('a6','A','p3','2023-02-15',20),
        ('e2','E','p1','2023-02-22',10),
        ('e1','E','p3','2023-02-22',20),
        ('e3','E','p3','2023-02-22',30);
"""
    ],
    indirect=True,
)
def test_transition_pairs_are_adjacent_and_directional_and_buyers_distinct(facts):
    expected = [("s1", "s2", 4, 3), ("s2", "s1", 2, 2)]
    assert sorted(rows(facts, CHANGES)) == expected
    synonym = CHANGES.replace("品类", "类目").replace("用户", "购买人").replace("转换", "切换")
    assert sorted(rows(facts, synonym)) == expected


@pytest.mark.parametrize(
    "facts",
    ["INSERT INTO members VALUES ('D','T1','2021-03'),('E','T3','2021-04');"],
    indirect=True,
)
def test_registration_denominator_includes_nonbuyers_and_product_threshold_is_nested(facts):
    expected = [("T1", 3, 1, 1), ("T2", 1, 1, 0), ("T3", 1, 0, 0)]
    assert sorted(rows(facts, FOCUS)) == expected
    stricter = FOCUS.replace("2款", "三种")
    assert sorted(rows(facts, stricter)) == [("T1", 3, 1, 0), ("T2", 1, 1, 0), ("T3", 1, 0, 0)]


def test_first_purchase_need_not_be_first_refunded_order(facts):
    assert sorted(rows(facts, FIRST_REFUND)) == [("A", "a1", 18, 0.5), ("B", "b1", 0, 0)]


@pytest.mark.parametrize(
    "question",
    [
        DASHBOARD.replace("只算一次", "直接统计"),
        DASHBOARD + "按金额去重",
        DASHBOARD + "以分区日期为准",
        DASHBOARD + "按城市再分组",
        DASHBOARD + "排除零单日",
        DASHBOARD + "改为每周",
        DASHBOARD + "另列全站用户数",
        SERIES + "近4期为窗口",
        SERIES + "不含本期",
        SERIES + "缺失填0",
        SERIES + "按自然日",
        SERIES + "只看正数",
        SERIES + "按月重置",
        SERIES.replace("前两期", "后两期"),
        SERIES.replace("缺报跳过", "补齐日历"),
        SERIES + "不足三期留空",
        SERIES + "不计本期",
        SERIES + "只取2行",
        SERIES + "按城市编码2筛选",
        SERIES + "允许近2期和近3期同时输出",
        CATEGORY + "比较时剔除自身",
        CHANGES + "同一用户只计一次",
        CHANGES + "双向合并",
        CHANGES + "限同一天",
        CHANGES + "同类目也计入",
        FOCUS + "排除从未下单的人",
        FOCUS + "所有买家中买过三种不同商品",
        FOCUS.replace("2款不同商品", "2笔订单"),
        FOCUS.replace("2款不同商品", "2款不同商品，至少三款不同商品"),
        FOCUS + "每个城市至少2个注册用户",
        FOCUS + "注册用户年龄大于二十岁",
        FIRST_REFUND + "只统计有退款的订单",
        FIRST_REFUND + "只列有退款的首单",
        FIRST_REFUND.replace("和订单号升序", "").replace("比例。", "小数比例。"),
    ],
)
def test_unsupported_frame_grain_or_population_falls_back(facts, question):
    assert build(QueryPlan.from_question(question), Catalog(facts[1], "hive")) is None
