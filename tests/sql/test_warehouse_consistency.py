"""独立合成数据核对跨日购买、退款多次、首笔事件后无订单和同一极值出现多次。"""

import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest
from sqlglot import parse_one

from core.sql.warehouse_consistency import repair_reporting


@pytest.fixture
def data():
    defs = {
        "ranks": {"area": "区域编码", "metric": "季度排名", "record_day": "统计日期"},
        "shop_sale": {
            "sale_id": "订单ID",
            "client": "客户ID",
            "item_id": "商品ID",
            "created": "下单时间",
            "day_stamp": "下单日期",
        },
        "reversal": {"sale_id": "订单ID", "part": "退款流水号", "paid_at": "退款时间"},
        "item_info": {"item_id": "商品ID", "label": "商品名称", "day_stamp": "日期"},
        "dwm_report": {"client": "客户ID", "orders": "订单数"},
        "ads_panel": {
            "city_code": "城市编码",
            "reported": "统计日期",
            "regional_count": "城市订单数",
        },
        "dws_shop": {"city_code": "城市编码", "dt": "", "orders": "订单数"},
    }
    schema = {"tables": [], "columns": []}
    with closing(sqlite3.connect(":memory:")) as db:
        for name, cols in defs.items():
            layer = name.split("_")[0] if name.startswith(("dwm_", "ads_", "dws_")) else "ods"
            schema["tables"].append(
                {"table_name": name, "table_id": f"table:hive:demo:{layer}.{name}"}
            )
            sql_cols = []
            for k, title in cols.items():
                typ = "INT" if k in ("metric", "orders") else "STRING"
                schema["columns"].append(
                    dict(table_name=name, column_name=k, column_comment=title, column_type=typ)
                )
                sql_cols.append(k + (" TEXT" if typ == "STRING" else " INT"))
            db.execute(f"CREATE TABLE {name}(" + ",".join(sql_cols) + ")")
        db.executescript("""
        INSERT INTO ranks VALUES ('x',4,'day1'),('x',2,'day3'),('x',2,'day2'),('y',1,'day1'),('z',NULL,'day2');
        INSERT INTO shop_sale VALUES
         ('1','c','i','A','d1'),('2','c','i','B','d1'),('3','c','i','C','d2'),('4','c','i','D','d3'),
         ('5','e','i','C','d2'),('6','e','i','D','d3'),('7','c','j','F','d4'),('8','f','j','B','d1');
        INSERT INTO reversal VALUES ('1','a','B'),('1','b','C'),('2','c','E'),('8','d','F'),('99','e','B');
        INSERT INTO item_info VALUES ('i','apple','d1'),('j','orange','d3');
        INSERT INTO dws_shop VALUES ('c1','day1',7),('c1','day2',6),('c1','day3',4),('c2','day1',10);
        PRAGMA query_only=ON;
        """)
        yield schema, db


RANK = "各区域历史上最佳名次是多少，第一次达到该名次的统计日期是哪天？"
EXTREME = """SELECT area,MIN(metric) AS best,MIN(CASE WHEN metric=MIN(metric) THEN record_day END) AS reached
 FROM ranks GROUP BY area ORDER BY area"""
AFTER = "原始订单里每位客户首次退款以后下一笔订单的创建时间，严格晚于退款时刻。之后没下单的不用列。"
NEXT = """SELECT s.client, MIN(r.paid_at) AS refunded, MIN(CASE WHEN s.created>MIN(r.paid_at) THEN s.created END) AS later
 FROM shop_sale s JOIN reversal r ON s.sale_id=r.sale_id GROUP BY s.client HAVING MIN(r.paid_at) IS NOT NULL"""
RATE = "买家退款率按原始订单和退款流水计算，给订单总数、退款订单数及占比，同单多笔只计一次，未退款买家仍保留。"
RATIO = """SELECT r.client,COUNT(DISTINCT s.sale_id) AS n,COUNT(DISTINCT r.sale_id) AS hits,
 CAST(COUNT(DISTINCT r.sale_id) AS DOUBLE)/NULLIF(COUNT(DISTINCT s.sale_id),0) AS rate
 FROM dwm_report s LEFT JOIN reversal r ON s.sale_id=r.sale_id GROUP BY r.client ORDER BY r.client"""
REPORT = "按城市销售日报算平均每天有多少订单，至少三天有记录。"
DAILY = """SELECT city_code,COUNT(DISTINCT reported),ROUND(AVG(orders),2) AS per_day
 FROM ads_panel GROUP BY city_code HAVING COUNT(DISTINCT reported)>=3 ORDER BY per_day DESC"""
REPEAT = "原始订单按下单日期算，同个商品跨日购买至少三天的买家人数，没人复购记零。"
BUYERS = """SELECT s.item_id,g.label,COUNT(DISTINCT s.client),
 SUM(CASE WHEN s.client IN (
 SELECT t.client FROM shop_sale t WHERE t.item_id=s.item_id AND t.day_stamp=s.day_stamp
 GROUP BY t.client HAVING COUNT(DISTINCT t.day_stamp)>=3)
 THEN 1 ELSE 0 END) AS repeaters
 FROM shop_sale s JOIN item_info g ON s.item_id=g.item_id AND s.day_stamp=g.day_stamp
 GROUP BY s.item_id,g.label"""


def corrected(data, q, sql):
    schema, db = data
    fixed, notes = repair_reporting(sql, q, "hive", schema)
    assert fixed != sql and notes
    assert repair_reporting(fixed, q, "hive", schema) == (fixed, [])
    return sorted(db.execute(parse_one(fixed, read="hive").sql(dialect="sqlite")))


def test_earliest_tie_and_nulls(data):
    assert corrected(data, RANK, EXTREME) == [("x", 2, "day2"), ("y", 1, "day1"), ("z", None, None)]
    late = RANK.replace("第一次", "最后一次")
    assert corrected(data, late, EXTREME.replace("MIN(CASE", "MAX(CASE"))[0] == ("x", 2, "day3")


def test_extreme_column_is_not_independent_of_date(data):
    sql = EXTREME.replace("CASE WHEN metric=MIN(metric) THEN record_day END", "record_day")
    assert corrected(data, RANK, sql)[0] == ("x", 2, "day2")


def test_after_first_event_is_not_filtered_to_orders_with_refunds(data):
    assert corrected(data, AFTER, NEXT) == [("c", "B", "C")]


def test_daily_source_is_unique_and_does_not_round(data):
    assert corrected(data, REPORT, DAILY) == [("c1", 3, 17 / 3)]


@pytest.mark.parametrize(
    "sql",
    [
        RATIO,
        RATIO.replace("DISTINCT ", "").replace("COUNT(r.sale_id)", "COUNT(r.part)"),
        RATIO.replace("DISTINCT ", "").replace(
            "CAST(COUNT(r.sale_id) AS DOUBLE)", "COUNT(r.sale_id)"
        ),
        RATIO.replace("dwm_report", "shop_sale")
        .replace("r.client", "s.client")
        .replace("r.sale_id)", "r.part)"),
    ],
)
def test_order_not_refund_row_is_unit(data, sql):
    assert corrected(data, RATE, sql) == [("c", 5, 2, 0.4), ("e", 2, 0, 0.0), ("f", 1, 1, 1.0)]


@pytest.mark.parametrize("n,count", [(2, 2), (3, 1), (4, 0)])
def test_repeaters_are_unique_and_dates_do_not_constrain_product_lookup(data, n, count):
    assert corrected(data, REPEAT.replace("三", str(n)), BUYERS.replace(">=3", ">=" + str(n))) == [
        ("i", "apple", 2, count),
        ("j", "orange", 2, 0),
    ]


@pytest.mark.parametrize(
    "question,sql",
    [
        (RATE, RATIO + " LIMIT 4"),
        (RATE, RATIO.replace("r.sale_id GROUP BY", "r.sale_id AND r.part IS NOT NULL GROUP BY")),
        (RATE, RATIO.replace("LEFT JOIN", "JOIN")),
        (RATE, RATIO.replace("DISTINCT r.sale_id", "DISTINCT s.sale_id")),
        (RATE, RATIO.replace("dwm_report", "private.dwm_report")),
        (RATE, RATIO.replace("dwm_report", "absent")),
        (RATE, RATIO + "; SELECT * FROM reversal"),
        (RATE, RATIO + " /*note*/"),
        (REPEAT, BUYERS.replace(">=3", ">=4")),
        (REPEAT, BUYERS.replace("t.day_stamp=s.day_stamp", "t.day_stamp<s.day_stamp")),
        (REPEAT, BUYERS.replace("s.day_stamp=g.day_stamp", "s.client=g.label")),
        (REPEAT, BUYERS.replace("GROUP BY t.client", "AND t.client <> 'x' GROUP BY t.client")),
        (AFTER, NEXT.replace("created>", "created>=")),
        (AFTER, NEXT.replace("s.sale_id=r.sale_id", "s.sale_id=r.part")),
        (AFTER, NEXT.replace("GROUP BY", "WHERE s.day_stamp='d2' GROUP BY")),
        (RANK, EXTREME.replace("metric=MIN", "metric=MAX")),
        (RANK, EXTREME.replace("MIN(CASE", "MAX(CASE")),
        (RANK, EXTREME.replace("record_day", "area")),
        (REPORT, DAILY.replace("GROUP BY", "WHERE regional_count>0 GROUP BY")),
        (REPORT, DAILY.replace("AVG", "MAX")),
        (REPORT, DAILY.replace("ROUND(AVG(orders),2)", "AVG(regional_count)")),
    ],
)
def test_unsupported_or_conflicting_scope(data, question, sql):
    assert repair_reporting(sql, question, "hive", data[0]) == (sql, [])


@pytest.mark.parametrize("change", ["namespace", "conflict", "scope", "unknown", "ambiguous"])
@pytest.mark.parametrize(
    "question,sql,n,other,key",
    [
        (RATE, RATIO, "shop_sale", "second_sale", "client"),
        (REPORT, DAILY, "dws_shop", "dws_second", "city_code"),
    ],
)
def test_metadata_and_role_must_be_unambiguous(data, change, question, sql, n, other, key):
    schema, _ = data
    col = next(c for c in schema["columns"] if c["table_name"] == n and c["column_name"] == key)
    table = next(t for t in schema["tables"] if t["table_name"] == n)
    if change == "namespace":
        table["table_id"] = table["table_id"].replace(":demo:", ":other:")
    elif change == "conflict":
        col["column_type"] = "BIGINT"
    elif change == "scope":
        schema["columns"].append(dict(col, column_name="tenant_id"))
    elif change == "unknown":
        col["column_comment"] = ""
    else:
        schema["tables"].append(
            dict(table, table_name=other, table_id=table["table_id"].replace(n, other))
        )
        schema["columns"].extend(
            [dict(c, table_name=other) for c in deepcopy(schema["columns"]) if c["table_name"] == n]
        )
    assert repair_reporting(sql, question, "hive", schema) == (sql, [])


def test_secondary_day_key_can_indicate_a_snapshot(data):
    schema, _ = data
    for field in schema["columns"]:
        if field["column_name"] == "day_stamp":
            field["column_name"] = "day_key"
    sql = BUYERS.replace("day_stamp", "day_key")
    assert repair_reporting(sql, REPEAT, "hive", schema) == (sql, [])


@pytest.mark.parametrize(
    "identity",
    [
        None,
        "table:hive:demo:ods.unrelated",
        "table:hive:other:ods.shop_sale",
        "table:hive:demo:ods.shop_sale.invalid",
    ],
)
def test_no_guessing_incomplete_or_ambiguous_source_ids(data, identity):
    schema, _ = data
    next(t for t in schema["tables"] if t["table_name"] == "shop_sale")["table_id"] = identity
    assert repair_reporting(RATIO, RATE, "hive", schema) == (RATIO, [])


def test_same_source_correct_distinct_counts_remain_unchanged(data):
    sql = RATIO.replace("dwm_report", "shop_sale").replace("r.client", "s.client")
    assert repair_reporting(sql, RATE, "hive", data[0]) == (sql, [])


def test_scaled_numerator(data):
    sql = RATIO.replace(
        "CAST(COUNT(DISTINCT r.sale_id) AS DOUBLE)", "1.0 * COUNT(DISTINCT r.sale_id)"
    )
    assert corrected(data, RATE, sql)[0] == ("c", 5, 2, 0.4)
