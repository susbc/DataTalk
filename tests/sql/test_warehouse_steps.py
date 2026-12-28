"""用独立的表名和样本核对数仓各层粒度，尤其是重复键、严格边界和无匹配日。"""

from contextlib import closing
from copy import deepcopy
import sqlite3

import pytest
from sqlglot import exp, parse_one

from core.chain.query_plan import QueryPlan
from core.sql.candidate_feedback import _render
from core.sql.candidate_plan import Catalog
from core.sql.column_binding import validate_column_bindings
from core.sql.sqlite_simulation import emulate_full_join
from core.sql.structured_plan import valid_grain
from core.sql.warehouse_steps import build

_TABLES = {
    "purchases": ("ods", "order_id user_id goods_id dt create_time pay_amount"),
    "returns_log": ("ods", "refund_id order_id dt refund_amount"),
    "members": ("ods", "user_id city_code"),
    "places": ("ods", "city_code province_code"),
    "products": ("ods", "goods_id goods_name"),
    "line_facts": (
        "dwd",
        "order_id user_id goods_id goods_name gender category_name pay_amount refund_amount",
    ),
    "regional": ("dws", "dt city_code pay_amount buyer_cnt order_cnt"),
    "daily_members": ("dwm", "user_id dt first_order_date day_pay_amount day_order_cnt"),
    "lifetime": ("dws", "user_id city_code total_net_amount total_pay_amount"),
    "board": (
        "ads",
        "stat_date category_id category_buyer_cnt global_buyer_cnt global_order_cnt global_net_sales",
    ),
}


@pytest.fixture
def warehouse():
    with closing(sqlite3.connect(":memory:")) as db:
        schema = {"tables": [], "columns": []}
        for table, (layer, keys) in _TABLES.items():
            schema["tables"].append(
                {"table_name": table, "table_id": f"table:test:{layer}.{table}"}
            )
            for key in keys.split():
                schema["columns"].append(
                    {"table_name": table, "column_name": key, "column_type": "INT"}
                )
            db.execute(f"CREATE TABLE {table}({','.join(keys.split())})")
        db.executescript("""
        INSERT INTO purchases VALUES
          (1,10,8,1,10,0),(2,10,8,1,10,6),(3,10,8,2,25,6),
          (4,20,8,2,21,8),(5,10,9,2,28,12),(6,30,9,3,32,8),(7,10,9,3,35,0);
        INSERT INTO returns_log VALUES
          (71,2,1,2),(72,2,1,1),(73,2,4,2),(74,3,4,3),
          (75,4,2,5),(76,5,2,4),(77,5,3,3);
        INSERT INTO members VALUES (10,1),(10,1),(20,2),(30,3);
        INSERT INTO places VALUES (1,9),(2,9),(2,9),(3,8);
        INSERT INTO products VALUES (8,'E'),(8,'E'),(9,'G');
        INSERT INTO line_facts VALUES
          (1,10,8,'E','M','食品',6,2),(2,10,8,'E','M','食品',6,6),
          (3,20,8,'E','F','食品',0,0),(4,20,9,'G','F','运动',20,0);
        INSERT INTO regional VALUES
          (1,1,10,2,3),(1,2,20,5,8),(2,1,9,0,1),(2,2,4,2,2),(2,3,17,5,7),
          (3,1,0,1,1),(3,2,0,0,0);
        INSERT INTO daily_members VALUES
          (10,2,2,16,4),(10,4,2,10,3),(10,9,2,4,1),(20,1,1,0,2);
        INSERT INTO lifetime VALUES (10,1,2,7),(20,1,4,7),(30,1,6,7),(40,2,12,12);
        INSERT INTO board VALUES
          (1,1,5,8,15,50),(1,1,5,8,15,50),(1,2,5,8,15,50),(2,1,3,3,8,10);
        """)
        yield db, schema


def candidate(schema, text):
    return build(QueryPlan.from_question(text), Catalog(schema, "hive"))


def run(warehouse, text):
    db, schema = warehouse
    planned = candidate(schema, text)
    assert planned and planned.stages, text
    assert valid_grain(planned.sql, "hive", schema)
    assert not validate_column_bindings(planned.sql, schema, "hive")
    allowed = [t["table_name"] for t in schema["tables"]]
    stmt, _, _ = _render(planned.sql, "hive", allowed, schema)
    return list(db.execute(stmt))


PER_BUYER = "城市销售日表，只看人均实付额至少4元，用户数为正。输出城市代码、日期、用户数、实付额、人均实付额。"
DAILY = "城市销售日报，每天所有城市支付总额，只列本城市当日支付额高于全站支付额的三分之一。输出城市编码、日期、全站支付额、本城市支付额、占比。分母为零时跳过。"
BOARD = "大盘宽表，每天取一次全站用户数，各品类每天用户数只算一次。输出统计日、各品类用户数合计、全站用户数、前者减后者的差值。"
BENCHMARK = "买家消费汇总，按城市算累计净销售额的平均数，低于该平均数视为重点。给出城市代码、重点人数、重点买家累计净销售额总和、全市用户数。"
DAYS = "用户日订单汇总，按用户看首日。输出用户ID、首日实付额、后续天数、后续下单日的日均实付额。"
DETAIL = "从订单明细表，男买家（M）购买食品类目商品，类目名为「食品」，退款金额超过1元。输出用户编号、商品名称、订单号，按订单号降序。"
FULL = "订单明细按商品统计，实付额为正，退款额与实付额相等算全额退款。输出商品编号、全退订单数、正额订单数、全退率。"
REPEAT = "根据订单原表和退款记录，按商品和买家下单至少两次，其中至少一次发生退款。输出用户编号、商品编号、总订单数、订单实付额之和、退款订单数。"
SAME_DAY = "订单原表和退款记录各自的dt，下单当天收到退款，按商品汇总。给出商品编号、同日退款的不同订单数、同日退款笔数、当天退款金额之和。"
REGION = "根据买家资料和城市信息，原始订单和退款记录，至少三次退款的订单算多笔退款。按省份输出省编码、有退款的订单数、多笔退款订单数、多笔退款订单退款总额占全省所有退款总额的比例。仅列退款总额超过1的省份。"
FLOW = "订单原表按订单dt计支付，每笔退款记录按自身的dt计退款。任一项有记录都保留，缺失补零，按日期降序。给出日期、当天支付总额、当天退款总额、累计结余。"
FIRST = "订单原表看第一次买某商品的用户，每个商品按下单日dt给出商品编号、日期、首次购买该商品的人数、去重用户数。"
NEIGHBOR = "原始订单，按用户按下单时间升序，时间相同按订单号升序。与前一单比较，只保留实付额增加的订单，输出本单订单号、前一单订单号、买家ID、增加额。"
MEMBER = "每个商品至少两位用户买过的商品，个人在该商品上实付额合计超过该商品全部用户实付总额的一半。订单原表，输出用户ID、商品编号、商品资料中的名称、该用户购买该商品的实付总额、所有用户购买该商品的实付总额。"


def test_row_thresholds_and_exact_fraction_boundaries(warehouse):
    assert sorted(run(warehouse, PER_BUYER)) == [(1, 1, 2, 10, 5), (2, 1, 5, 20, 4)]
    assert run(warehouse, PER_BUYER.replace("为正", "超过两人")) == [(2, 1, 5, 20, 4)]
    assert run(warehouse, PER_BUYER.replace("至少4", "超过4.25")) == [(1, 1, 2, 10, 5)]
    assert sorted(run(warehouse, DAILY)) == [(2, 1, 30, 20, 2 / 3), (3, 2, 30, 17, 17 / 30)]
    inclusive = run(warehouse, DAILY.replace("高于", "不低于"))
    assert (1, 1, 30, 10, 1 / 3) in inclusive
    assert (
        run(warehouse, DAILY.replace("高于", "占").replace("三分之一", "三分之一以上")) == inclusive
    )
    assert run(warehouse, DAILY.replace("高于", "占").replace("三分之一", "超过三分之一")) == run(
        warehouse, DAILY
    )
    assert run(warehouse, DAILY.replace("高于", "达到").replace("三分之一", "五分之三")) == [
        (2, 1, 30, 20, 2 / 3)
    ]


def test_daily_dimension_keys_and_city_averages(warehouse):
    assert sorted(run(warehouse, BOARD)) == [(1, 10, 8, 2), (2, 3, 3, 0)]
    assert sorted(run(warehouse, BENCHMARK)) == [(1, 1, 2, 3), (2, 0, 0, 1)]
    assert sorted(
        run(warehouse, BENCHMARK.replace("低于", "至少").replace("净销售额", "支付额"))
    ) == [(1, 3, 21, 3), (2, 1, 12, 1)]
    assert sorted(run(warehouse, DAYS)) == [(10, 16, 2, 7), (20, 0, 0, None)]


def test_row_attributes_and_conditional_refund_counts(warehouse):
    assert run(warehouse, DETAIL) == [(10, "E", 2), (10, "E", 1)]
    assert run(warehouse, DETAIL.replace("超过1元", "等于2元")) == [(10, "E", 1)]
    assert sorted(run(warehouse, FULL)) == [(8, 1, 2, 0.5), (9, 0, 1, 0)]


def test_order_key_versus_event_key(warehouse):
    assert sorted(run(warehouse, REPEAT)) == [(10, 8, 3, 12, 2), (10, 9, 2, 12, 1)]
    assert run(warehouse, REPEAT.replace("至少一次", "至少两次")) == [(10, 8, 3, 12, 2)]
    assert sorted(run(warehouse, SAME_DAY)) == [(8, 2, 3, 8), (9, 1, 1, 4)]
    assert run(warehouse, REGION) == [(9, 4, 1, 0.25)]
    assert run(warehouse, REGION.replace("三次", "两次")) == [(9, 4, 2, 0.6)]
    assert not run(warehouse, REGION.replace("超过1", "超过20"))


def test_refund_only_days_and_reverse_display_order(warehouse):
    assert run(warehouse, FLOW) == [(4, 0, 5, 20), (3, 8, 3, 25), (2, 26, 9, 20), (1, 6, 3, 3)]


def test_cash_flow_keeps_unmatched_null_days_and_equal_events(warehouse, monkeypatch):
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 38, 5))
    db, _ = warehouse
    db.executescript("""
        DELETE FROM purchases;
        DELETE FROM returns_log;
        INSERT INTO purchases VALUES
          (1,10,8,NULL,10,NULL),(2,10,8,1,11,6),(3,10,8,1,11,6),(4,10,8,2,12,4);
        INSERT INTO returns_log VALUES
          (71,1,NULL,NULL),(72,2,2,1),(73,2,2,1),(74,2,3,3);
    """)
    # 两端未知日期不满足等值连接，应各留一行；同额事件分别计入各自发生日。
    expected = [(None, 0, 0, 0), (None, 0, 0, 0), (1, 12, 0, 12), (2, 4, 2, 14), (3, 0, 3, 11)]
    assert run(warehouse, FLOW.replace("降序", "升序")) == expected
    assert run(warehouse, FLOW) == expected[::-1]


def test_legacy_join_emulation_is_limited_to_daily_sums(warehouse):
    _, schema = warehouse
    sql = candidate(schema, FLOW).sql
    tree = parse_one(sql, read="hive")
    result = emulate_full_join(tree)
    assert [j.side for j in result.find_all(exp.Join)] == ["LEFT", "LEFT"]
    assert result.find(exp.Union).args["distinct"] is False
    assert tree.find(exp.Join).side == "FULL"
    for unsupported in (
        sql.replace("p.event_day=r.event_day", "p.event_day<=>r.event_day"),
        sql.replace("p.event_day=r.event_day", "p.event_day=r.event_day AND p.amount>0"),
        sql.replace("SUM(pay_amount)", "SUM(RAND())"),
        sql.replace("SELECT COALESCE", "SELECT DISTINCT COALESCE"),
        sql.replace("FULL OUTER", "RIGHT"),
    ):
        assert unsupported != sql
        query = parse_one(unsupported, read="hive")
        assert emulate_full_join(query) is query


def test_first_purchase_is_local_to_each_product(warehouse):
    warehouse[0].execute("INSERT INTO purchases VALUES(8,10,8,5,51,1)")
    assert sorted(run(warehouse, FIRST)) == [
        (8, 1, 1, 1),
        (8, 2, 1, 2),
        (8, 5, 0, 1),
        (9, 2, 1, 1),
        (9, 3, 1, 2),
    ]


def test_previous_id_and_amount_follow_the_same_tie_rule(warehouse):
    assert sorted(run(warehouse, NEIGHBOR)) == [(2, 1, 10, 6), (5, 3, 10, 6)]
    reverse = NEIGHBOR.replace("订单号升序", "订单号降序")
    assert sorted(run(warehouse, reverse)) == [(3, 1, 10, 6), (5, 3, 10, 6)]
    assert run(warehouse, NEIGHBOR.replace("增加", "减少")) == [(7, 5, 10, 12)]


@pytest.mark.parametrize("threshold", ["五成", "50%", "百分之五十", "二分之一", "0.5", "一半"])
def test_buyer_share_merges_multiple_orders_before_qualifying(warehouse, threshold):
    text = MEMBER.replace("一半", threshold)
    assert sorted(run(warehouse, text)) == [(10, 8, "E", 12, 20), (10, 9, "G", 12, 20)]
    assert not run(warehouse, text.replace("两位", "三位"))


def test_conflicting_names_cannot_select_an_arbitrary_label(warehouse):
    warehouse[0].execute("INSERT INTO products VALUES (8,'R')")
    assert sorted(run(warehouse, MEMBER)) == [(10, 8, None, 12, 20), (10, 9, "G", 12, 20)]


@pytest.mark.parametrize(
    "text",
    [
        PER_BUYER.replace("为正", "大于等于零"),
        PER_BUYER + "只看最近七天。",
        DAILY.replace("三分之一", "三分之一以上"),
        DAILY.replace("当日支付额", "当日退款额"),
        DAILY.replace("分母为零时跳过", "分母为零时占比记0"),
        DAILY + "仅看前两名。",
        BOARD.replace("只算一次", "重复次数也算"),
        BENCHMARK.replace("净销售额总和", "支付额总和"),
        DAYS.replace("后续天数", "全部天数"),
        DETAIL.replace("男买家", "女买家"),
        DETAIL.replace("「食品」", "「零食」"),
        DETAIL.replace("食品", "X'OR'1"),
        FULL.replace("相等", "不相等"),
        FULL.replace("为正", "大于等于零"),
        FULL + "只统计支付成功。",
        REPEAT.replace("至少两次", "一次"),
        REPEAT.replace("退款订单数", "退款笔数"),
        SAME_DAY.replace("下单当天", "下单后"),
        SAME_DAY.replace("dt", "退款时间"),
        REGION.replace("三次退款", "三次下单"),
        REGION.replace("退款总额占", "实付总额占"),
        FLOW.replace("缺失补零", "缺失留空"),
        FLOW.replace("任一项", "两项均"),
        FIRST.replace("买某商品", "下单"),
        FIRST + "只要新客。",
        NEIGHBOR.replace("时间相同", "同日"),
        NEIGHBOR.replace("增加额", "减少额"),
        MEMBER.replace("一半", "40%，含刚好40%"),
        MEMBER.replace("用户买过", "订单"),
        MEMBER + "不包含退款订单。",
        MEMBER + "再给我商品名称。",
    ],
)
def test_do_not_infer_missing_sources_or_ignore_constraints(warehouse, text):
    assert candidate(warehouse[1], text) is None


def test_metadata_remaps_columns_but_rejects_conflicting_keys(warehouse):
    db, schema = warehouse

    def field(s, table, key):
        return next(x for x in s["columns"] if x["table_name"] == table and x["column_name"] == key)

    schema = deepcopy(schema)
    field(schema, "returns_log", "order_id").update(
        column_name="purchase_ref", column_comment="订单ID"
    )
    db.execute("ALTER TABLE returns_log RENAME COLUMN order_id TO purchase_ref")
    assert sorted(run((db, schema), SAME_DAY)) == [(8, 2, 3, 8), (9, 1, 1, 4)]
    field(schema, "returns_log", "purchase_ref").update(column_type="STRING")
    assert candidate(schema, REPEAT) is None
    schema = deepcopy(warehouse[1])
    field(schema, "regional", "buyer_cnt").update(column_type="STRING")
    assert candidate(schema, PER_BUYER) is None
    field(schema, "members", "user_id").update(is_primary_key=True)
    field(schema, "members", "city_code").update(is_primary_key=True)
    assert candidate(schema, REGION) is None
    schema = deepcopy(warehouse[1])
    schema["columns"].append(
        {"table_name": "regional", "column_name": "paid", "column_comment": "支付金额"}
    )
    assert candidate(schema, PER_BUYER) is None
    schema["relationships"] = [
        dict(
            from_table="purchases",
            to_table="returns_log",
            from_column="order_id",
            to_column="order_id",
            condition="extra",
        )
    ]
    assert candidate(schema, REPEAT) is None
