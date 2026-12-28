"""用异名元数据执行复合计划，覆盖日期边界、空分组、并列、重复退款及未解释的额外条件。"""

from contextlib import closing
import sqlite3

import pytest
from sqlglot import parse_one

from core.chain.query_plan import QueryPlan
from core.sql.candidate_plan import Catalog
from core.sql.candidate_selection import prepare
from core.sql.column_binding import validate_column_bindings
from core.sql.warehouse_candidates import build
from core.sql.warehouse_layers import _bands


@pytest.fixture
def warehouse():
    schema = {"tables": [], "columns": []}
    models = {
        "purchases": {
            "ticket": "订单号",
            "person": "用户ID",
            "sku": "商品ID",
            "created": "创建时间",
            "placed": "统计日期",
            "paid": "支付金额",
        },
        "payouts": {"rid": "退款单ID", "voucher": "订单号", "returned": "退款金额"},
        "items": {
            "product": "商品ID",
            "department": "类目ID",
            "title": "商品名称",
            "list_value": "商品单价",
        },
        "profiles": {"member": "用户ID", "residence": "城市编码", "joined": "注册时间"},
        "locations": {"municipality": "城市编码", "territory": "省份编码"},
        "city_reports": {
            "day_key": "统计日期",
            "region_key": "城市编码",
            "n": "订单数",
            "sales": "净销售额",
        },
        "item_reports": {
            "day_key": "统计日期",
            "item_key": "类目ID",
            "n": "订单数",
            "total": "支付金额",
        },
        "clients": {
            "client": "用户ID",
            "place": "城市编码",
            "received": "累计净销售额",
            "spent": "累计支付金额",
        },
        "detail_board": {
            "when_seen": "统计日期",
            "city_key": "城市编码",
            "units": "城市订单数",
            "net": "城市净销售额",
            "class_key": "类目ID",
            "qty": "类目订单数",
            "amount": "类目净销售额",
        },
        "headlines": {"stamp": "统计日期", "orders": "全站订单数", "turnover": "全站净销售额"},
    }
    with closing(sqlite3.connect(":memory:")) as db:
        for table, columns in models.items():
            schema["tables"].append({"table_name": table})
            fields = []
            for field, label in columns.items():
                kind = "REAL" if label.endswith(("额", "数", "价")) else "TEXT"
                fields.append(f"{field} {kind}")
                schema["columns"].append(
                    {
                        "table_name": table,
                        "column_name": field,
                        "column_type": kind,
                        "column_comment": label,
                    }
                )
            db.execute(f"CREATE TABLE {table}({', '.join(fields)})")
        db.executescript("""
        INSERT INTO items VALUES ('x','c1','杯',40),('y','c2','盘',30),('z','c3','碗',1),('w','c4','碗',5);
        INSERT INTO detail_board VALUES
        ('day1','c1',3,20,'k1',4,30),('day1','c1',3,20,'k2',1,8),
        ('day1','c2',2,18,'k1',4,30),('day1','c2',2,18,'k2',1,8),
        ('day2','c1',3,20,'k1',3,20);
        INSERT INTO profiles VALUES
        ('a','north','2023'), ('b','east','2023'), ('c','south','2023'),
        ('d','west','2023'), ('e','missing','2023');
        INSERT INTO locations VALUES
        ('north',NULL), ('east',NULL), ('south',''), ('west','P1'), ('missing','P2');
        INSERT INTO purchases VALUES
        ('T02','a','y','2024-01-05 12:00','2024-01-05',60),
        ('T01','a','x','2024-01-05 12:00','2024-01-05',40),
        ('T03','a','y','2024-01-06 14:00','2024-02-01',20),
        ('T04','b','y','2024-01-07 12:00','2024-01-07',31),
        ('T05','c','z','2024-02-02 12:00','2024-02-02',0),
        ('T06','d','x','2024-01-08 13:00','2024-01-08',25),
        ('T07','d','x','2024-01-09 11:00','2024-01-09',20);
        INSERT INTO payouts VALUES ('R1','T01',20),('R2','T01',20),('R3','T02',15),
        ('R4','T02',1),('R5','T03',20),('R8','T02',0),('R6','T06',26),('R7','T07',0);
        INSERT INTO clients VALUES
        ('a','w',9.5,22.5),('b','w',10,21),('c','e',10,40),('d','e',40,55),('e','n',50,60);
        INSERT INTO city_reports VALUES
        ('day1','a',20,55),('day1','b',20,55),('day1','c',40,40),('day1','d',30,11),
        ('day2','a',60,100),('day3','b',8,20),('day3','a',6,20);
        INSERT INTO item_reports VALUES
        ('day1','c1',8,75),('day1','c2',6,50),('day1','c3',3,23);
        INSERT INTO headlines VALUES
        ('2024-01-01',3,10),('2024-01-01',3,10),('2024-01-02',3,10),('2024-02-01',5,20);
        PRAGMA query_only=ON;
        """)
        yield db, schema


def rows(warehouse, question):
    db, schema = warehouse
    proposal = build(QueryPlan.from_question(question), Catalog(schema, "hive"))
    assert proposal is not None
    assert len(proposal.stages) >= 2
    assert not validate_column_bindings(proposal.sql, schema, "hive")
    tree = parse_one(proposal.sql, read="hive")
    assert proposal.columns == len(tree.selects)
    data = db.execute(tree.sql(dialect="sqlite")).fetchall()
    return sorted(data, key=lambda row: (row[0] is not None, row))


MONTH = "订单原表以订单日期归月，每月列年月、去重用户数、下单至少2笔的用户数和这批用户的付款合计，不减退款。"
BAND = "买家汇总里累计净销售额低于10元的算第一档，10至低于40元记第二档，至少40元记第三档。每档给买家人数、去重城市数和累计实付金额的平均值。"
RANK = "城市销售日报中逐日找净额前两档，金额相同算同档，名次不跳号。只看至少3个城市上报的日期，给出日期、城市代码、净额、名次。"
FIRST = "商品信息和订单流水按首单类目分组，创建时间最早且同一时间订单编号升序。给品类ID、用户数、首单付款总额、后续订单的付款总额，不限品类，不扣除退款。"
RETURN = "商品档案与订单流水、退款记录核对，限实付额为正，按订单合并多笔退款。列品类ID、总订单数、部分退款订单数、正好退完的全额退款订单数。无订单也列出，数量记零。"
HEADLINE = "业务看板，同日全站指标仅算一遍。按统计日归自然月，给出年月、实际天数、订单总量和全站净销售总额。"


def test_buyer_eligibility_is_local_to_period_and_not_a_population_filter(warehouse):
    assert rows(warehouse, MONTH) == [("2024-01", 3, 2, 145), ("2024-02", 2, 0, 0)]
    assert rows(warehouse, MONTH.replace("至少2笔", "两笔或更多")) == rows(warehouse, MONTH)
    assert rows(
        warehouse, MONTH.replace("订单日期", "下单时间").replace("至少2笔", "超过两笔")
    ) == [("2024-01", 3, 1, 120), ("2024-02", 1, 0, 0)]
    assert rows(warehouse, MONTH.replace("至少2笔", "最多1笔")) == [
        ("2024-01", 3, 1, 31),
        ("2024-02", 2, 2, 20),
    ]


def test_can_reuse_same_aggregates_at_day_grain(warehouse):
    daily = MONTH.replace("归月，每月列年月", "归日，逐日列日期")
    actual = rows(warehouse, daily)
    assert actual[0] == ("2024-01-05", 1, 1, 100)
    assert len(actual) == 6
    assert all(x[1:] == (1, 0, 0) for x in actual[1:])


def test_numeric_tiers_use_distinct_metrics_and_include_lower_bound(warehouse):
    assert rows(warehouse, BAND) == [(1, 1, 1, 22.5), (2, 2, 2, 30.5), (3, 2, 2, 57.5)]
    inverse = "用户购买统计的累计付款金额不足25.50元记1档，至少25.5元记2档。各档用户数、不同城市数及人均累计净额。"
    assert rows(warehouse, inverse) == [(1, 2, 1, 9.75), (2, 3, 2, pytest.approx(100 / 3))]


def test_daily_rank_filters_and_partition_count_apply_after_window(warehouse):
    assert rows(warehouse, RANK) == [
        ("day1", "a", 55, 1),
        ("day1", "b", 55, 1),
        ("day1", "c", 40, 2),
    ]
    expanded = RANK.replace("至少3个", "至少两座").replace("前两档", "前3档")
    assert rows(warehouse, expanded)[-3:] == [
        ("day1", "d", 11, 3),
        ("day3", "a", 20, 1),
        ("day3", "b", 20, 1),
    ]
    reverse = "类目销售日报每天支付额最低两档，同一档允许并列，列日期、类目ID、支付额、档位。"
    assert rows(warehouse, reverse) == [("day1", "c2", 50, 2), ("day1", "c3", 23, 1)]


def test_first_purchase_tiebreak_and_remaining_amount_cross_category(warehouse):
    assert rows(warehouse, FIRST) == [("c1", 2, 65, 100), ("c2", 1, 31, 0), ("c3", 1, 0, 0)]


def test_refund_grain_counts_empty_groups_and_never_classifies_over_refunds(warehouse):
    assert rows(warehouse, RETURN) == [
        ("c1", 3, 0, 1),
        ("c2", 3, 1, 1),
        ("c3", 0, 0, 0),
        ("c4", 0, 0, 0),
    ]


def test_dashboard_deduplication_does_not_merge_days_with_equal_totals(warehouse):
    assert rows(warehouse, HEADLINE) == [("2024-01", 2, 6, 20), ("2024-02", 1, 5, 20)]


@pytest.mark.parametrize(
    "query",
    [
        MONTH + "只列达标用户。",
        MONTH.replace("这批用户", "全部用户"),
        MONTH.replace("这批用户", "复购后"),
        MONTH.replace("至少2笔", "没达到两笔"),
        MONTH.replace("至少2笔", "至少2笔但不到5笔"),
        MONTH + "按创建时间。",
        MONTH + "按城市再拆。",
        MONTH + "只计超过两单的买家。",
        MONTH + "无人买三单时填0。",
        MONTH + "其余退款照常扣除。",
        MONTH + "每月最多3行。",
        MONTH + "不统计首单。",
        MONTH.replace("至少2笔", "连续两天"),
        BAND.replace("10至", "11至"),
        BAND.replace("40元记第三", "39元记第三"),
        BAND.replace("记第三档", "记第四档"),
        BAND.replace("低于10", "不低于10"),
        BAND + "只算男性买家。",
        BAND + "每月一组。",
        BAND.replace("至少40元", "未达到40元"),
        BAND + "城市编码也列出。",
        BAND + "档位写成字符串。",
        RANK + "还要后两档。",
        RANK + "第三档编号2。",
        RANK + "只保留跳号排名。",
        RANK + "不够四档的日期补齐。",
        RANK + "只比较省内城市。",
        RANK + "只列净额为正。",
        RANK + "另给当日退款金额。",
        RANK + "至少4座城市。",
        RANK + "最高档编号2。",
        RANK + "并列只保留一座城市。",
        RANK.replace("至少3个城市", "至少3笔订单"),
        RANK.replace("前两档", "排在三到五档"),
        RANK.replace("同档，名次不跳号", "同档，名次跳号"),
        FIRST + "仅限同一商品。",
        FIRST + "时间严格晚于首单的才算。",
        FIRST + "后续付款不计当天。",
        FIRST + "首单至少100元。",
        FIRST + "没有第二单的不计。",
        FIRST.replace("订单编号升序", "订单编号降序"),
        FIRST.replace("不限品类", "同一品类"),
        FIRST.replace("不扣除退款", "扣除退款"),
        RETURN + "只列退款成功的。",
        RETURN + "未退过的订单单独列一栏。",
        RETURN + "归到退款时间所属月份。",
        RETURN + "不保留无订单类目。",
        RETURN + "超额退款也算全额。",
        RETURN.replace("实付额为正", "支付金额大于等于0"),
        RETURN + "仅统计买家人数。",
        HEADLINE + "只保留订单数大于十的日期。",
        HEADLINE + "按分区日期。",
        HEADLINE + "只看至少三天有订单的月份。",
    ],
)
def test_unknown_constraint_preserves_the_model_path(warehouse, query):
    assert build(QueryPlan.from_question(query), Catalog(warehouse[1], "hive")) is None


@pytest.mark.parametrize(
    "conditions",
    [
        "低于30元记1档，至少31元记2档",
        "低于30元记1档，31至低于60记2档，至少60记3档",
        "低于30元记1档，30至低于20记2档，至少20记3档",
        "低于30元记1档，超过30元记2档",
        "不足20元记1档，至少20元记三档",
        "不足20元记1档，至少20元记二档，至少30元记三档",
        "低于8.5元记1档",
    ],
)
def test_unproven_interval_boundaries_are_rejected(conditions):
    assert _bands(conditions) == ()


REGION = "依据顾客资料中的城市划分省份，各省仅比较有订单的商品，选不同购买人数最多的一件。人数相同时选较小的商品编号。列省份代码、商品编号、商品名称和买家人数。"


def test_rank_after_aggregating_cities_and_preserve_null_separately(warehouse):
    expected = [(None, "y", "盘", 2), ("", "z", "碗", 1), ("P1", "x", "杯", 1)]
    assert rows(warehouse, REGION) == expected
    assert rows(warehouse, REGION + "省份代码为NULL的也保留。") == expected
    alternate = (
        "每个省份找出下单人数最高的商品，同分取商品ID较小的。"
        "按买家档案的城市认定所属省份。没有订单的省不展示。"
        "返回省份编码、商品ID、商品名及去重用户数。"
    )
    assert rows(warehouse, alternate) == expected
    least = REGION.replace("最多", "最少")
    assert rows(warehouse, least) == [(None, "x", "杯", 1), *expected[1:]]


def test_city_level_and_tie_break_direction_are_independent(warehouse):
    city = "只看有订单的城市。根据用户所在城市，每个城市选去重购买人数最多的商品，遇并列按商品ID升序取第一件，列出城市编码、商品ID、商品名、去重人数。"
    ascending = [
        ("east", "y", "盘", 1),
        ("north", "x", "杯", 1),
        ("south", "z", "碗", 1),
        ("west", "x", "杯", 1),
    ]
    assert rows(warehouse, city) == ascending
    descending = ascending.copy()
    descending[1] = ("north", "y", "盘", 1)
    assert rows(warehouse, city.replace("升序", "降序")) == descending


@pytest.mark.parametrize(
    "query",
    [
        REGION.replace("顾客资料中的城市", "订单收货城市"),
        REGION.replace("顾客资料中的城市", "商家所在城市"),
        REGION.replace("不同购买人数", "订单数"),
        REGION.replace("不同购买人数", "购买人数"),
        REGION.replace("有订单的", ""),
        REGION.replace("有订单的商品", "有订单的省份").replace("最多", "最少"),
        REGION.replace("较小的商品编号", "最低的价格"),
        REGION.replace("人数相同时选较小的商品编号。", ""),
        REGION.replace("人数相同时选较小的商品编号。", "并列时全部保留。"),
        REGION.replace("一件", "前两件"),
        REGION + "无订单的省份也要列出。",
        REGION + "只看支付成功的订单。",
        REGION + "限定食品类目。",
        REGION + "省份代码为空的不要。",
        REGION + "并列时取商品编号最大的。",
        REGION + "另列城市名称。",
    ],
)
def test_unsupported_geography_metric_or_scope_falls_back(warehouse, query):
    assert prepare(query, warehouse[1], "hive").candidate is None


def test_buyer_profile_requires_a_unique_typed_join(warehouse):
    _, schema = warehouse
    assert prepare(REGION, schema, "hive").candidate is not None
    location = next(x for x in schema["columns"] if x["column_name"] == "municipality")
    location["column_type"] = "INTEGER"
    assert prepare(REGION, schema, "hive").candidate is None
    location["column_type"] = "TEXT"
    schema["columns"].append({**location, "column_name": "other_city"})
    assert prepare(REGION, schema, "hive").candidate is None


RELATIVE = "城市销售日报按城市计算，当日订单量高于该城市全期有记录日期的日均订单量为高单量日。列城市编码、有日报天数、高单量天数、高单量日净销售额总和。没有高单量日也保留，填零。"
BOARD = "看板的同日同一城市重复指标仅计一遍，各城市全期按统计日期列城市代码、天数、城市订单量合计、城市净销售额合计。"
SPAN = "订单流水依据订单日期dt统计，限至少两个不同订单日的商品。输出商品编号、第一个订单日和第二个订单日、前两天付款总额，不减退款。"
PRICES = "订单表和商品信息逐单对比实付额，哪些用户既按原价购买又低于原价购买？给出用户编号、低于原价的订单数、按原价的订单数。"
MULTI = "按买家所属注册城市，基于订单表与退款记录，给出全部有注册买家的城市代码、有过退款的订单量、至少两笔退款的订单数、上述订单的付款金额总和。无退款则填零。"
DENSE = "根据城市销售日报，每天按净额排名，只有一座城市上报的日期不排名。选头两名，同额并列，下一档不跳号。列日期、城市编码、净额和名次编号（从1起）。"
RETURN_ALT = "商品信息与订单流水、退款记录核对，只算实付为正的订单。一张订单的全部退款加起来，大于0但未退完算部分退款，等于实付算全退。列品类编号、正实付订单数、部分退款订单数、全退订单数。找不到达标的订单也列出，三项都为零。"


def test_report_average_and_include_entities_without_selected_days(warehouse):
    assert rows(warehouse, RELATIVE) == [
        ("a", 3, 1, 100),
        ("b", 2, 1, 55),
        ("c", 1, 0, 0),
        ("d", 1, 0, 0),
    ]
    low = RELATIVE.replace("高于", "低于").replace("高单量", "低单量")
    assert rows(warehouse, low) == [
        ("a", 3, 2, 75),
        ("b", 2, 1, 20),
        ("c", 1, 0, 0),
        ("d", 1, 0, 0),
    ]
    assert rows(warehouse, low.replace("低于", "不高于"))[-1] == ("d", 1, 1, 11)


def test_board_dimension_specific_dedup_keeps_equal_values_from_different_dates(warehouse):
    assert rows(warehouse, BOARD) == [("c1", 2, 6, 40), ("c2", 1, 2, 18)]
    by_category = BOARD.replace("城市", "品类").replace("代码", "编号")
    assert rows(warehouse, by_category) == [("k1", 2, 7, 50), ("k2", 1, 1, 8)]


def test_first_distinct_order_days_have_bound_cardinality_and_order(warehouse):
    assert rows(warehouse, SPAN) == [
        ("x", "2024-01-05", "2024-01-08", 65),
        ("y", "2024-01-05", "2024-01-07", 91),
    ]
    longer = SPAN.replace("两", "三").replace("第二", "第三")
    assert rows(warehouse, longer) == [
        ("x", "2024-01-05", "2024-01-09", 85),
        ("y", "2024-01-05", "2024-02-01", 111),
    ]
    assert rows(warehouse, SPAN.replace("商品", "用户")) == [
        ("a", "2024-01-05", "2024-02-01", 120),
        ("d", "2024-01-08", "2024-01-09", 45),
    ]


def test_order_price_comparison_is_exclusive_and_obeys_output_order(warehouse):
    assert rows(warehouse, PRICES) == [("a", 1, 1)]
    above = PRICES.replace("低于", "高于")
    assert rows(warehouse, above) == [("a", 1, 1)]
    more = PRICES.replace("按原价", "高于原价")
    assert rows(warehouse, more) == [("a", 1, 1)]


def test_refund_frequency_counts_parts_but_adds_purchase_amount_once(warehouse):
    expected = [
        ("east", 0, 0, 0),
        ("missing", 0, 0, 0),
        ("north", 3, 2, 100),
        ("south", 0, 0, 0),
        ("west", 2, 0, 0),
    ]
    assert rows(warehouse, MULTI) == expected
    expected[2] = ("north", 3, 1, 60)
    assert rows(warehouse, MULTI.replace("至少两笔", "分三次及以上")) == expected


def test_dense_rank_skip_only_the_named_group_size_and_retain_ties(warehouse):
    assert rows(warehouse, DENSE) == rows(warehouse, RANK.replace("至少3个", "至少2个"))
    assert rows(warehouse, DENSE.replace("一座", "两座"))[-1] == ("day2", "a", 100, 1)


def test_per_order_classification_reworded(warehouse):
    assert rows(warehouse, RETURN_ALT) == rows(warehouse, RETURN)


@pytest.mark.parametrize(
    "query",
    [
        BOARD + "只看净额为正的日期。",
        BOARD + "全站订单数也列出。",
        BOARD.replace("同日同一城市", "跨日相同金额"),
        RELATIVE.replace("该城市全期", "全站全期"),
        RELATIVE + "只保留高单量日。",
        RELATIVE + "以自然日为基准。",
        SPAN.replace("第二个", "第三个"),
        SPAN.replace("前两天", "前三天"),
        SPAN.replace("不减退款", "减去退款"),
        SPAN + "要求连续。",
        PRICES.replace("低于", "不低于"),
        PRICES.replace("又", "或者"),
        PRICES + "同一商品内比较。",
        MULTI.replace("至少两笔", "恰好两笔"),
        MULTI + "只看成功记录。",
        MULTI.replace("上述订单", "全部订单"),
        MULTI.replace("买家所属注册城市", "收货城市"),
        MULTI.replace("上述订单", "上述未退款订单"),
        SPAN + "只看周末。",
        PRICES + "两种至少三张。",
        RELATIVE.replace("有日报天数、", ""),
        DENSE.replace("从1起", "从2起"),
        DENSE + "第一名并列时下一个不同金额是第三名。",
        RETURN_ALT.replace("等于实付", "大于等于实付"),
        RETURN_ALT + "只算支付成功的订单。",
    ],
)
def test_conflicts_in_scope_or_day_selection_fall_back(warehouse, query):
    assert prepare(query, warehouse[1], "hive").candidate is None
