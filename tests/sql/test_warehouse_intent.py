"""用自定义元数据和独立事件检查投影顺序、计数单位、适用粒度和回退。"""

from contextlib import closing
from copy import deepcopy
import sqlite3

import pytest
from sqlglot import parse_one

from core.chain.query_plan import QueryPlan
from core.sql.candidate_plan import Catalog
from core.sql.column_binding import validate_column_bindings
from core.sql.relation_proof import trace
from core.sql.structured_plan import valid_grain
from core.sql.warehouse_intent import build


@pytest.fixture
def warehouse():
    tables = {
        "sales": ("ods", "order_id user_id goods_id create_time dt pay_amount"),
        "repayments": ("ods", "refund_id order_id dt refund_amount"),
        "products": ("ods", "goods_id category_id"),
        "customers": ("ods", "user_id city_code"),
        "areas": ("ods", "city_code province_code"),
        "summary": ("dws", "user_id city_code total_pay_amount total_net_amount"),
        "daily": ("dws", "city_code dt pay_amount net_sales_amount"),
        "board": (
            "ads",
            "stat_date category_id category_order_cnt category_net_sales global_order_cnt global_net_sales",
        ),
    }
    schema = {"tables": [], "columns": []}
    with closing(sqlite3.connect(":memory:")) as db:
        for table, (layer, fields) in tables.items():
            schema["tables"].append(
                dict(table_id=f"table:sample:{layer}.{table}", table_name=table)
            )
            for name in fields.split():
                kind = "STRING" if name == "dt" else "INT"
                schema["columns"].append(dict(table_name=table, column_name=name, column_type=kind))
            db.execute(f"CREATE TABLE {table}({','.join(fields.split())})")
        db.executescript("""
        INSERT INTO sales VALUES
          (1,11,1,1,'A',3),(2,11,2,1,'B',8),(3,11,2,3,'C',5),
          (4,22,1,4,'C',5),(5,22,1,5,'D',5),(6,22,1,6,'E',3),
          (7,33,2,1,'F',7),(8,33,2,2,'G',4),(9,44,1,1,'Z',0);
        INSERT INTO repayments VALUES
          (1,1,'A',2),(2,1,'B',1),(3,1,'B',1),
          (4,2,'C',2),(5,4,'C',1),(6,4,'C',1),(7,9,'D',0);
        INSERT INTO products VALUES (1,81),(2,82),(2,82);
        INSERT INTO customers VALUES (11,7),(11,7),(22,8),(44,9);
        INSERT INTO areas VALUES (7,3),(8,3),(8,3),(9,4);
        INSERT INTO summary VALUES (11,7,12,10),(22,7,-2,-5),(33,8,0,-1),(44,9,7,8);
        INSERT INTO daily VALUES
          (7,'2024-04-22',6,3),(7,'2024-04-24',3,3),(7,'2024-04-26',1,-2),
          (7,'2024-05-01',2,12),(8,'2024-04-22',11,15),(8,'2024-05-03',8,1);
        INSERT INTO board VALUES
          (1,81,3,9,4,14),(1,81,3,9,4,14),(1,82,4,14,4,14),
          (2,81,0,4,5,4),(3,81,1,2,0,0),(4,82,2,5,4,4);
        """)
        yield db, schema


DETAIL = "订单原表，实付额介于3与5之间，含两端。输出日期、实付额、订单号、创建时间，按实付额升序、同额按订单号倒序。"
GAP = "按城市看买家消费汇总，只保留累计实付额为正的城市。给出城市代码、累计实付额减累计净销售额的差额之和、用户数、该差额之和除以本市累计实付额的比例。"
BOARD = "看板宽表，统计日与品类去重，品类与全站订单数均为正，品类均值低于全站均值。输出品类编号、全站单均净额、统计日、品类单均净额。"
TARGET = "城市销售日表按月逐日累计支付额，至少9元。输出年月、城市代码、当月累计支付额、最早达标日。"
CROSS = "订单原表按退款记录的dt，每单在至少两个不同日期退款，按买家输出用户编号、退款订单数、跨天退款订单数、跨天退款订单原实付额合计。"
REGION = "买家资料中注册城市和城市档案，订单原表关联退款明细，同一单至少三次退款。省内退款合计大于1元。输出省代码、退款订单数、多笔退款订单数、多笔退款订单的退款总额占全省退款总额的占比。"
CHANGE = "订单原表用商品档案，按下单时间升序，同秒按订单号升序。只看至少三单的用户，按首单品类输出品类编号、用户数、第三单换品类的用户数、换品类用户第三单实付额之和。"
RANKING = "按商品目录归类，订单原表实付额减去每单全部退款，无退款按实付额算。每个品类按净额降序取前一名，只保留净额之和为正，净额相同按用户编号降序。输出品类编号、用户编号、排名、订单数、净额之和。"


def candidate(schema, text, dialect="hive"):
    return build(QueryPlan.from_question(text), Catalog(schema, dialect))


def run(warehouse, text):
    db, schema = warehouse
    c = candidate(schema, text)
    assert c and c.stages, text
    assert valid_grain(c.sql, "hive", schema)
    assert not validate_column_bindings(c.sql, schema, "hive")
    proof = trace(c.sql, schema, "hive")
    assert proof and not proof.unsafe
    return list(db.execute(parse_one(c.sql, read="hive").sql(dialect="sqlite")))


def test_event_keys_and_amount_endpoints(warehouse):
    assert run(warehouse, DETAIL) == [
        ("E", 3, 6, 6),
        ("A", 3, 1, 1),
        ("G", 4, 8, 2),
        ("D", 5, 5, 5),
        ("C", 5, 4, 4),
        ("C", 5, 3, 3),
    ]
    assert run(warehouse, DETAIL.replace("含", "不含")) == [("G", 4, 8, 2)]
    refunds = "退款记录，退款金额介于0元到1元之间，恰好0和1都算。按退款单编号降序返回退款单编号、退款金额、dt。"
    assert run(warehouse, refunds) == [
        (7, 0, "D"),
        (6, 1, "C"),
        (5, 1, "C"),
        (3, 1, "B"),
        (2, 1, "B"),
    ]


def test_city_and_category_totals(warehouse):
    assert sorted(run(warehouse, GAP)) == [(7, 5, 2, 0.5), (9, -1, 1, -1 / 7)]
    assert run(warehouse, BOARD) == [(81, 3.5, 1, 3)]
    assert sorted(run(warehouse, BOARD.replace("低于", "不高于"))) == [
        (81, 3.5, 1, 3),
        (82, 3.5, 1, 3.5),
    ]


def test_target_filters_after_running_sum(warehouse):
    assert sorted(run(warehouse, TARGET)) == [
        ("2024-04", 7, 9, "2024-04-24"),
        ("2024-04", 8, 11, "2024-04-22"),
    ]
    assert ("2024-04", 7, 10, "2024-04-26") in run(warehouse, TARGET.replace("至少", "超过"))
    assert sorted(run(warehouse, TARGET.replace("支付额", "净销售额").replace("9", "6"))) == [
        ("2024-04", 7, 6, "2024-04-24"),
        ("2024-04", 8, 15, "2024-04-22"),
        ("2024-05", 7, 12, "2024-05-01"),
    ]


def test_refund_unit_and_location(warehouse):
    assert sorted(run(warehouse, CROSS)) == [(11, 2, 1, 3), (22, 1, 0, 0), (44, 1, 0, 0)]
    assert sorted(run(warehouse, CROSS.replace("按买家", "每位有过退款的买家"))) == sorted(
        run(warehouse, CROSS)
    )
    assert sorted(run(warehouse, CROSS.replace("两个", "三个"))) == [
        (11, 2, 0, 0),
        (22, 1, 0, 0),
        (44, 1, 0, 0),
    ]
    assert run(warehouse, REGION) == [(3, 3, 1, 0.5)]
    assert run(warehouse, REGION.replace("三次", "两笔")) == [(3, 3, 2, 0.75)]
    assert not run(warehouse, REGION.replace("1元", "8元"))


def test_category_pair_and_net_ranking(warehouse):
    assert sorted(run(warehouse, CHANGE)) == [(81, 2, 1, 5)]
    assert sorted(run(warehouse, CHANGE.replace("订单号升序", "订单号降序"))) == [
        (81, 1, 0, 0),
        (82, 1, 0, 0),
    ]
    assert sorted(run(warehouse, RANKING)) == [(81, 22, 1, 3, 11), (82, 33, 1, 2, 11)]
    ascending = RANKING.replace("编号降序", "编号升序")
    assert sorted(run(warehouse, ascending)) == [(81, 22, 1, 3, 11), (82, 11, 1, 2, 11)]
    assert (82, 33, 2, 2, 11) in run(warehouse, ascending.replace("前一", "前三"))


@pytest.mark.parametrize(
    "text",
    [
        DETAIL.replace("含两端", "恰好3和6都算"),
        DETAIL.replace("含两端", ""),
        DETAIL.replace("实付额升序", "创建时间升序"),
        DETAIL.replace("实付额升序、同额", "日期降序、金额相同"),
        "退款记录，退款额介于1元和3元之间，含两端。输出退款单号、退款额、下单日期。",
        DETAIL + "仅限已支付。",
        GAP.replace("正的城市", "正的买家"),
        GAP.replace("减累计", "加累计"),
        GAP + "按买家排行。",
        BOARD.replace("均为正", "均不为零"),
        BOARD.replace("品类均值", "买家均值"),
        BOARD + "保留两位小数。",
        BOARD + "只看品类单均净额。",
        BOARD + "仅列全站单均净额。",
        BOARD.replace("统计日、", "dt、"),
        BOARD.replace("统计日、", "下单日期、"),
        TARGET.replace("逐日累计", "单日"),
        TARGET + "只看月份。",
        TARGET.replace("最早", "最后"),
        TARGET + "还要达到当月8元的支付目标。",
        CROSS.replace("不同日期", "不同时间"),
        CROSS.replace("退款记录的dt", "订单的dt"),
        CROSS.replace("按买家", "每位买家"),
        CROSS.replace("按买家", "所有买家"),
        CROSS + "排除零退款。",
        REGION.replace("三次退款", "三次下单"),
        REGION.replace("注册城市", "送货城市"),
        REGION.replace("省代码", "品类编号"),
        CHANGE.replace("至少三单", "至少两单"),
        CHANGE.replace("同秒", "同日"),
        CHANGE.replace("实付额", "净额"),
        RANKING.replace("降序取", "升序取"),
        RANKING.replace("全部退款", "首笔退款"),
        RANKING.replace("每个品类", "所有品类"),
        RANKING + "并列全部保留。",
    ],
)
def test_constraints_not_fully_bound(warehouse, text):
    assert candidate(warehouse[1], text) is None


def test_reject_ambiguous_fields_and_bad_edges(warehouse):
    _, schema = warehouse
    assert not candidate(schema, CHANGE, "mysql")
    duplicate = deepcopy(schema)
    duplicate["columns"].append(
        dict(table_name="daily", column_name="paid", column_comment="支付金额", column_type="INT")
    )
    assert not candidate(duplicate, TARGET)
    for table, key, text in [
        ("repayments", "order_id", CROSS),
        ("products", "goods_id", CHANGE),
        ("areas", "city_code", REGION),
        ("board", "global_order_cnt", BOARD),
    ]:
        bad = deepcopy(schema)
        col = next(
            c for c in bad["columns"] if c["table_name"] == table and c["column_name"] == key
        )
        col.update(column_type="STRING")
        assert not candidate(bad, text)
