"""在独立的内存表上验证方向、边界、空集、排序和跨表引用。"""

from contextlib import closing
import sqlite3

import pytest
from sqlglot import parse_one

from core.sql.analytical_consistency import repair_analytical


@pytest.fixture
def data():
    fields = {
        "cash": {
            "code": ("TEXT", "资金账号（唯一）"),
            "posted": ("DATETIME", "开户时间"),
            "cur": ("TEXT", "账户币种"),
            "channel": ("TEXT", "开户渠道"),
            "available": ("DECIMAL(14,2)", "可用余额"),
            "risk": ("INT", "风险等级"),
            "is_deleted": ("TINYINT", "逻辑删除：0-未删 1-已删"),
        },
        "clients": {
            "lost": ("INT", "流失标记"),
            "tickets": ("INT", "工单数"),
        },
        "sales_day": {
            "stamp": ("DATE", "业务日期"),
            "client": ("TEXT", "会员ID"),
            "units": ("BIGINT", "当日订单数"),
            "paid": ("DECIMAL(12,2)", "当日实付金额"),
            "active": ("INT", "参与标记"),
        },
        "board": {
            "city_code": ("STRING", "城市编码"),
            "city_order_total": ("INT", "城市订单数"),
            "stat_day": ("DATE", "统计日期"),
            "category_id": ("STRING", "类目ID"),
        },
        "daily": {
            "city_code": ("STRING", "城市编码"),
            "qty": ("INT", "订单数"),
            "dt": ("DATE", ""),
        },
        "purchase": {
            "purchase_id": ("STRING", "订单ID"),
            "client": ("STRING", "客户ID"),
        },
        "returned": {
            "purchase_id": ("STRING", "订单ID"),
            "ref": ("STRING", "退款单号"),
        },
    }
    schema = {"tables": [], "columns": []}
    with closing(sqlite3.connect(":memory:")) as conn:
        for table, columns in fields.items():
            schema["tables"].append({"table_name": table})
            defs = []
            for key, (kind, title) in columns.items():
                schema["columns"].append(
                    dict(
                        table_name=table,
                        column_name=key,
                        column_type=kind,
                        column_comment=title,
                        is_nullable=False,
                    )
                )
                defs.append(f"{key} {kind}")
            conn.execute(f"CREATE TABLE {table}(" + ",".join(defs) + ")")
        conn.executescript("""
            INSERT INTO cash VALUES
            ('a','2024-02-02','USD','app',10,1,0),
            ('b','2024-02-01','USD','app',20,2,0),
            ('c','2024-02-02','USD','app',10,2,0),
            ('d','2024-02-03','USD','app',11,1,1),
            ('e','2024-02-02','EUR','app',15,2,0),
            ('f','2024-02-02','CNY','web',0,2,0),
            ('g','2024-02-04','CHF','web',20,2,0);
            INSERT INTO clients VALUES (0,0),(0,1),(1,3);
            INSERT INTO sales_day VALUES
            ('2025-01-01','c',1,12,1),('2025-01-05','c',0,0,1),
            ('2025-01-09','c',2,8,1),('2025-01-11','c',1,11,1),
            ('2025-01-12','c',1,3,0),('2025-01-13','d',1,-2,1);
            INSERT INTO daily VALUES
            ('BJ',9,'2025-01-01'),('BJ',3,'2025-01-04'),('HK',1,'2025-01-02');
            INSERT INTO board VALUES ('BJ',90,'2025-01-01','x'),('BJ',60,'2025-01-04','y');
            INSERT INTO purchase VALUES ('a','c'),('b','c'),('d','e');
            INSERT INTO returned VALUES ('a','p'),('a','q');
            PRAGMA query_only=ON;
        """)
        yield conn, schema


NEAR_Q = (
    "同一开户渠道、同一币种里，每个未删除账号，取高于本户的最低余额，双方均未删除。没有就留NULL。"
)
NEAR = """SELECT a.code, a.available, MIN(b.available) peer
FROM cash a LEFT JOIN cash b ON a.channel=b.channel AND a.cur=b.cur
WHERE a.is_deleted=0 AND b.is_deleted=0 GROUP BY a.code, a.available ORDER BY a.code"""
SUM_Q = "按币种分开累加余额，先开户的先加，同一时间开户按账号升序。"
SUM = """SELECT cur,code,available,SUM(available) OVER (PARTITION BY cur ORDER BY code) running
FROM cash WHERE is_deleted=0 ORDER BY code"""
PORTION_Q = "低风险账户的可用余额占全部余额的比例，按币种拆分。"
PORTION = """SELECT cur,SUM(available),CASE WHEN SUM(available)=0 THEN NULL ELSE
 CAST(SUM(CASE WHEN risk=1 THEN available ELSE 0 END) AS DECIMAL(12,3))/SUM(available) END AS part
 FROM cash WHERE is_deleted=0 GROUP BY cur ORDER BY cur"""
CHURN_Q = "按流失标记分组，返回标记和人数。"
CHURN = """SELECT CASE WHEN lost=1 THEN '流失' ELSE '未流失' END AS cat,lost,COUNT(*)
FROM clients GROUP BY cat,lost ORDER BY cat"""
CHANGE_Q = "从用户日汇总按会员找出实付金额下降的日期，列上个下单日的实付金额以及差额。"
LAG = "LAG(paid,1,0) OVER (PARTITION BY client ORDER BY stamp)"
CHANGE = f"""SELECT client,stamp AS current_date,{LAG} AS prior,paid-{LAG} AS gap
FROM sales_day WHERE active=1 AND paid<{LAG}"""
TWO_LAYERS = f"""WITH base AS (SELECT client,stamp,paid,{LAG} AS prior FROM sales_day WHERE active=1)
SELECT client,stamp AS current_date,prior,paid-prior AS delta FROM base WHERE paid<prior"""
DAYS_Q = "城市销售日报统计天数、平均订单量和最高订单量，排除只有一个日报日期的城市。"
DAYS = """SELECT city_code,COUNT(DISTINCT stat_day),AVG(city_order_total),MAX(city_order_total)
FROM board GROUP BY city_code HAVING COUNT(DISTINCT stat_day)>0"""
RATIO_Q = "原始订单和退款流水按客户列出，有退款的订单数占全部订单的几成？多笔退款只计一次，没退款的也列出。"
RATIO = """SELECT b.client,COUNT(DISTINCT a.purchase_id),COUNT(DISTINCT b.purchase_id),
 CAST(COUNT(DISTINCT b.purchase_id) AS DOUBLE)/COUNT(DISTINCT a.purchase_id)
 FROM purchase a LEFT JOIN returned b ON a.purchase_id=b.purchase_id
 GROUP BY b.client ORDER BY b.client"""


def execute(data, q, sql, dialect="mysql"):
    conn, schema = data
    result = repair_analytical(sql, dialect, q, schema)
    assert result is not None
    fixed, notes = result
    assert notes and fixed != sql
    assert repair_analytical(fixed, dialect, q, schema) is None
    return list(conn.execute(parse_one(fixed, read=dialect).sql(dialect="sqlite")))


def test_higher_excludes_ties_deleted_and_other_currency(data):
    rows = execute(data, NEAR_Q, NEAR)
    assert rows == [
        ("a", 10, 20),
        ("b", 20, None),
        ("c", 10, 20),
        ("e", 15, None),
        ("f", 0, None),
        ("g", 20, None),
    ]


def test_lower_and_missing_activity_scope(data):
    sql = NEAR.replace("MIN(", "MAX(").replace(" AND b.is_deleted=0", "")
    question = NEAR_Q.replace("高于", "小于").replace("最低", "最高")
    assert execute(data, question, sql)[1] == ("b", 20, 10)


@pytest.mark.parametrize(
    "sql",
    [
        SUM,
        SUM.replace(
            "BY cur ORDER BY code",
            "BY cur,code ORDER BY posted,code ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW",
        ),
    ],
)
def test_accounts_tied_by_creation_in_currency(data, sql):
    assert [r[3] for r in execute(data, SUM_Q, sql)] == [30, 20, 40, 15, 0, 20]


@pytest.mark.parametrize("wrapper", ["CAST({} AS DECIMAL(12,3))", "{}"])
def test_fractional_balances_and_empty_numerator(data, wrapper):
    expr = "SUM(CASE WHEN risk=1 THEN available ELSE 0 END)"
    sql = PORTION.replace("CAST(" + expr + " AS DECIMAL(12,3))", wrapper.format(expr))
    assert execute(data, PORTION_Q, sql) == [
        ("CHF", 20, 0),
        ("CNY", 0, None),
        ("EUR", 15, 0),
        ("USD", 40, 0.25),
    ]


@pytest.mark.parametrize("sql", [CHURN, CHURN.replace(",lost", "")])
def test_flag_carries_raw_value_once(data, sql):
    assert sorted(execute(data, CHURN_Q, sql)) == [(0, 2), (1, 1)]


@pytest.mark.parametrize("sql", [CHANGE, TWO_LAYERS])
def test_previous_order_day_ignores_no_order_and_preserves_filter(data, sql):
    assert execute(data, CHANGE_Q, sql, "hive") == [("c", "2025-01-09", 12, 4)]


def test_payment_increase_keeps_direction(data):
    assert execute(
        data, CHANGE_Q.replace("下降", "增加"), CHANGE.replace("paid<", "paid>"), "hive"
    ) == [("c", "2025-01-11", 8, 3)]


def test_daily_extrema_share_filtered_day_count(data):
    assert execute(data, DAYS_Q, DAYS, "hive") == [("BJ", 2, 6, 9)]


def test_daily_missing_field_only_if_unique_catalog_match(data):
    sql = DAYS.replace("city_order_total", "qty")
    assert execute(data, DAYS_Q, sql, "hive") == [("BJ", 2, 6, 9)]
    assert repair_analytical(sql.replace("qty", "unknown"), "hive", DAYS_Q, data[1]) is None


def test_order_rate_keeps_nonrefund_owners(data):
    assert execute(data, RATIO_Q, RATIO, "hive") == [("c", 2, 1, 0.5), ("e", 1, 0, 0)]


@pytest.mark.parametrize(
    "question,sql",
    [
        (NEAR_Q, NEAR.replace(" AND a.cur=b.cur", "")),
        (NEAR_Q, NEAR.replace("a.cur=b.cur", "a.cur=b.cur AND b.available<a.available")),
        (NEAR_Q, NEAR.replace("LEFT JOIN", "JOIN")),
        (NEAR_Q, NEAR.replace("b.is_deleted=0", "b.is_deleted=1")),
        (NEAR_Q, NEAR + " LIMIT 1"),
        (SUM_Q, SUM.replace("BY code)", "BY code DESC)")),
        (SUM_Q, SUM.replace("BY code)", "BY code ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)")),
        (SUM_Q, SUM.replace("PARTITION BY cur", "PARTITION BY cur,channel")),
        (PORTION_Q, PORTION.replace("THEN available", "THEN 1")),
        (PORTION_Q, PORTION.replace("risk=1", "risk=1 /*literal*/")),
        (PORTION_Q, PORTION.replace("DECIMAL(12,3)", "DOUBLE")),
        (CHURN_Q, CHURN.replace("lost=1", "tickets=1")),
        (DAYS_Q, DAYS.replace(">0", ">5")),
        (DAYS_Q, DAYS.replace("FROM board", "FROM board WHERE city_code='HK'")),
        (CHANGE_Q, CHANGE.replace("paid,1,0", "paid,2,0")),
        (CHANGE_Q, CHANGE.replace("paid,1,0", "paid,1,100")),
        (CHANGE_Q, CHANGE.replace("ORDER BY stamp", "ORDER BY stamp DESC")),
        (CHANGE_Q, CHANGE.replace("active=1", "units=0")),
        (CHANGE_Q, TWO_LAYERS.replace("sales_day", "other.sales_day")),
        (CHANGE_Q, TWO_LAYERS + "; SELECT 1"),
    ],
)
def test_conflicting_or_unverified_scope(data, question, sql):
    assert repair_analytical(sql, "mysql", question, data[1]) is None


def test_ambiguous_or_tenant_bound_daily_source(data):
    schema = data[1]
    schema["columns"].append(dict(table_name="daily", column_name="tenant_id", column_type="INT"))
    assert repair_analytical(DAYS, "hive", DAYS_Q, schema) is None
    schema["columns"].pop()
    schema["tables"].append(dict(table_name="second_daily"))
    schema["columns"].extend(
        [
            dict(c, table_name="second_daily")
            for c in schema["columns"]
            if c["table_name"] == "daily"
        ]
    )
    assert repair_analytical(DAYS, "hive", DAYS_Q, schema) is None


@pytest.mark.parametrize(
    "question,sql,expected",
    [
        (
            "城市销售日报按城市列出天数、日均订单量和最高单日订单量，只有一天的城市不要剔除。",
            "SELECT city_code,COUNT(DISTINCT dt),AVG(qty),MAX(qty) FROM daily GROUP BY city_code",
            [("BJ", 2, 6, 9), ("HK", 1, 1, 1)],
        ),
        (
            "用户每日订单支付金额下降时，显示与上一个下单日的金额差额（当日减上个下单日）。",
            "WITH hist AS (SELECT client,stamp,paid,LAG(paid) OVER(PARTITION BY client ORDER BY stamp) AS prev "
            "FROM sales_day WHERE units>0 AND active=1) SELECT client,stamp,paid-prev AS delta FROM hist WHERE paid<prev",
            [("c", "2025-01-09", -4)],
        ),
        (
            "按流失标记分组，返回“流失”和“未流失”两种分组名与各组人数。",
            CHURN.replace(",lost", ""),
            [("未流失", 2), ("流失", 1)],
        ),
    ],
)
def test_preserve_explicit_output_and_scope(data, question, sql, expected):
    conn, schema = data
    assert sorted(conn.execute(sql)) == sorted(expected)
    assert repair_analytical(sql, "mysql", question, schema) is None


def test_same_tier_excludes_deleted_peers_and_equal_amounts(data):
    q = "每个没删掉的账户在同开户渠道、同币种的未删除账户中，找低一档的余额，余额相同为同档，最低档填空。"
    sql = NEAR.replace("MIN(", "MAX(").replace(" AND b.is_deleted=0", "")
    rows = execute(data, q, sql)
    assert rows[0] == ("a", 10, None)
    assert rows[1] == ("b", 20, 10)


def test_nonconsecutive_orders_compare_last_active_day(data):
    q = "用户日汇总找出花费下降的日期，比前一次有下单的日子少花多少？两次下单日不必相邻。"
    assert execute(data, q, TWO_LAYERS, "hive") == [("c", "2025-01-09", 12, 4)]


@pytest.mark.parametrize("strict", ["b.available > a.available", "a.available < b.available"])
def test_nearest_nullable_side_comparison_stays_in_join(data, strict):
    sql = NEAR.replace(" GROUP BY", f" AND ({strict}) GROUP BY")
    assert execute(data, NEAR_Q, sql) == execute(data, NEAR_Q, NEAR)


def test_lower_comparison_in_where_keeps_unmatched_wallets(data):
    question = NEAR_Q.replace("高于", "低于").replace("最低", "最高")
    base = NEAR.replace("MIN(", "MAX(")
    sql = base.replace(" GROUP BY", " AND b.available < a.available GROUP BY")
    assert execute(data, question, sql) == execute(data, question, base)


@pytest.mark.parametrize(
    "predicate",
    [
        "b.available >= a.available",
        "b.available < a.available",
        "b.available>a.available OR b.available IS NULL",
        "b.available>a.available AND b.risk=3",
    ],
)
def test_unproved_comparisons_are_not_moved(data, predicate):
    sql = NEAR.replace(" GROUP BY", f" AND ({predicate}) GROUP BY")
    assert repair_analytical(sql, "mysql", NEAR_Q, data[1]) is None
