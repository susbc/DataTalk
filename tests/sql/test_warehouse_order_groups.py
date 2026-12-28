"""合成数仓检验订单粒度、退款存在性、组内并列和最终列数。"""

from contextlib import closing
import sqlite3
from unittest.mock import Mock

import pytest
from sqlglot import parse_one

from core.chain.query_plan import QueryPlan
from core.chain.sql_chain import SQLGenerationChain
from core.sql.candidate_plan import Catalog
from core.sql.candidate_selection import prepare
from core.sql.generator import SQLGenerator
from core.sql.warehouse_order_groups import order_groups


MONTH = "订单明细表按品类分组，2031年12月净销售额为正的订单。输出品类编号、不同商品数、去重用户数和实付总额。"
MEMBERS = "每个省份多少注册用户从来没有订单退款记录？未下单也计入。按注册城市归省，全部省份都保留，无人填零。返回省份编码、省份名称和人数。"
COVERAGE = "按用户注册城市，统计不同商品种数最多的品类，并列都保留。列出城市代码、品类编号、品类名称和不同商品种数。"
COHORT = "用户购买过至少2种不同商品，同时有一笔订单退款。返回用户编号、用户名、商品种数和全部订单实付总额。"
DISCOUNTS = "仅看实付额小于商品标价且无退款记录的订单。按用户性别和类目编号列出去重用户数、订单数和实付总额。"
SAVINGS = "按注册城市所在省份找累计优惠额最高的用户，并列都保留。每单优惠为商品原价减去实付额，不扣退款。返回省份编码、用户编号和累计优惠额，按省份编码、用户编号升序。"

_DATA = {
    "sales": "order_id user_id goods_id pay_amount",
    "splits": "refund_id order_id",
    "customers": "user_id user_name gender city_code",
    "regions": "city_code province_code province_name",
    "products": "goods_id category_id category_name price",
    "lines": "order_id user_id goods_id category_id dt pay_amount net_sales_amount",
}


@pytest.fixture
def schema():
    tables, columns = [], []
    for table, keys in _DATA.items():
        layer = "dwd" if table == "lines" else "ods"
        tables.append({"table_name": table, "table_id": f"table:shop:{layer}.{table}"})
        for key in keys.split():
            kind = (
                "STRING"
                if key in ("dt", "user_name", "gender", "category_name", "province_name")
                else "INT"
            )
            columns.append({"table_name": table, "column_name": key, "column_type": kind})
    return {"tables": tables, "columns": columns}


@pytest.fixture
def connection():
    with closing(sqlite3.connect(":memory:")) as db:
        for table, keys in _DATA.items():
            db.execute(f"CREATE TABLE {table}({','.join(keys.split())})")
        db.executescript("""
            INSERT INTO regions VALUES (1,10,'A'),(2,20,'B'),(3,30,'C');
            INSERT INTO customers VALUES (1,'Al','F',1),(2,'Bo','M',1),(3,'Cy','M',1),(4,'Jo','M',2);
            INSERT INTO products VALUES (1,7,'a',10),(1,7,'a',10),(2,8,'b',15),(3,7,'a',20);
            INSERT INTO sales VALUES
              (101,1,1,6),(102,1,2,11),(103,1,1,10),(104,2,1,2),(105,4,3,1);
            INSERT INTO splits VALUES (1,101),(2,101),(3,105);
            INSERT INTO lines VALUES
              (101,1,1,7,'2031-12-01',6,2),(102,1,2,8,'2031-11-30',11,11),
              (103,1,1,7,'2031-12-31',10,0),(104,2,1,7,'2031-12-31',2,2),
              (105,4,3,7,'2032-01-01',1,1),(106,4,3,7,'2031-12-15',8,-1);
        """)
        yield db


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (MONTH, [(7, 1, 2, 8)]),
        (MEMBERS, [(10, "A", 2), (20, "B", 0), (30, "C", 0)]),
        (COVERAGE, [(1, 7, "a", 1), (1, 8, "b", 1), (2, 7, "a", 1)]),
        (COHORT, [(1, "Al", 2, 27)]),
        (DISCOUNTS, [("F", 8, 1, 1, 11), ("M", 7, 1, 1, 2)]),
        (SAVINGS, [(10, 1, 8), (10, 2, 8), (20, 4, 19)]),
    ],
)
def test_compiled_before_model(schema, connection, query, expected):
    model = Mock()
    generator = SQLGenerator(model, Mock(), SQLGenerationChain(model))
    plan = prepare(query, schema, "hive")
    assert plan.stepped and plan.candidate
    ctx = dict(
        detected_dialect="hive",
        detected_database_id="fixture",
        schema_info=schema,
        final_query=query,
    )
    result = generator._compile_steps(ctx, plan)
    assert result and result["validation"]["selection"]["selected"] == "compiled"
    model.invoke.assert_not_called()
    sql = parse_one(result["sql"], read="hive").sql(dialect="sqlite")
    rows = connection.execute(sql).fetchall()
    assert (rows if query == SAVINGS else sorted(rows)) == expected


def _compile(query, schema):
    return order_groups(QueryPlan.from_question(query), Catalog(schema, "hive"))


def test_relative_list_order_date_rollover_and_boundary(schema, connection):
    q = (
        "从订单明细按类目统计2031年12月净销售额大于零的订单涉及多少名不同用户、"
        "多少种不同商品，另给出这些订单的实付总额。返回类目ID和这三项。"
    )
    for query, expected in (
        (q, [(7, 2, 1, 8)]),
        (q.replace("，另给出这些订单的实付总额", "").replace("三项", "两项"), [(7, 2, 1)]),
        (q.replace("2031年12月", "2032年1月"), [(7, 1, 1, 1)]),
        (COHORT.replace("至少2", "超过2"), []),
    ):
        layer = _compile(query, schema)
        assert layer
        assert (
            list(connection.execute(parse_one(layer.sql(), read="hive").sql(dialect="sqlite")))
            == expected
        )


@pytest.mark.parametrize(
    "query",
    [
        DISCOUNTS.replace("用户性别和类目编号", "类目编号和用户性别"),
        DISCOUNTS.replace("列出", "列出类目编号、用户性别、"),
    ],
)
def test_category_projection_order(schema, connection, query):
    layer = _compile(query, schema)
    assert layer
    sql = parse_one(layer.sql(), read="hive").sql(dialect="sqlite")
    assert sorted(connection.execute(sql)) == [(7, "M", 1, 1, 2), (8, "F", 1, 1, 11)]


@pytest.mark.parametrize(
    "query",
    [
        MONTH.replace("为正", "大于等于0"),
        MONTH.replace("12月", "13月"),
        MEMBERS.replace("未下单也计入", "仅统计下过单的人"),
        COVERAGE.replace("并列都保留", "只取一个"),
        COHORT + "只算退款订单。",
        DISCOUNTS + "只要男性。",
        DISCOUNTS.replace("列出", "列出用户性别、"),
        DISCOUNTS.replace("小于", "不高于"),
        SAVINGS.replace("不扣退款", "扣除退款"),
    ],
)
def test_incomplete_intent_declined(query, schema):
    assert _compile(query, schema) is None


def test_ambiguous_metadata_and_relationships_declined(schema):
    schema["relationships"] = [
        dict(
            from_table="sales",
            to_table="customers",
            from_column="user_id",
            to_column="user_id",
            extra_condition="tenant",
        )
    ]
    assert _compile(COHORT, schema) is None
    schema["relationships"] = []
    schema["tables"].append({"table_name": "competitor"})
    schema["columns"].extend(
        [
            dict(c, table_name="competitor")
            for c in schema["columns"]
            if c["table_name"] == "customers"
        ]
    )
    assert _compile(COHORT, schema) is None
    for field in schema["columns"]:
        if field["table_name"] == "lines" and field["column_name"] == "dt":
            field["column_type"] = "INT"
    assert _compile(MONTH, schema) is None


@pytest.mark.parametrize(
    ("query", "width"),
    [
        ("按支付渠道和交易类型分组输出交易笔数、人数和交易总额。", 5),
        ("按用户性别和类目ID列出去重买家数、订单笔数和支付总额。", 5),
        ("按省份编码列出省份编码、订单数和支付总额。", 3),
        ("按省份编码只输出人数、订单数和支付总额。", 3),
        ("按省份编码列出人数、订单数和支付总额，不显示省份编码。", 3),
        ("按用户性别和买家性别列出人数、订单数和支付总额。", 3),
        ("按省份编码列出用户ID、订单编号和付款时间。", 3),
    ],
)
def test_implicit_dimensions_are_consistent(schema, query, width):
    plan = prepare(query, schema, "hive")
    assert len(plan.intent.ir.outputs) == width
    assert len(plan.goal.slots) == width
