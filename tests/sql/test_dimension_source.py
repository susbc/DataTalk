"""同名维度限定来源，逐步验证字段归属、原筛选和未指明的条件求和。"""

from contextlib import closing
import sqlite3

import pytest
from sqlglot import parse_one

from core.sql.dimension_source import dimension_source


def schema():
    tables = {
        "user_account": "account_no currency_code open_channel is_deleted balance",
        "transaction_record": "account_no currency_code trans_no trans_type trans_status actual_amount pay_channel is_deleted",
    }
    return {
        "tables": [dict(table_name=k) for k in tables],
        "columns": [
            dict(table_name=k, column_name=c) for k, names in tables.items() for c in names.split()
        ],
    }


SQL = """SELECT a.open_channel, a.currency_code AS cc, COUNT(DISTINCT a.account_no) AS cnt,
SUM(CASE WHEN a.currency_code=t.currency_code THEN t.actual_amount ELSE NULL END) AS amt
FROM user_account a JOIN transaction_record t ON a.account_no=t.account_no
WHERE t.trans_status=2 AND a.is_deleted=0 AND t.is_deleted=0 AND t.pay_channel='alipay'
GROUP BY a.open_channel, a.currency_code ORDER BY a.open_channel, a.currency_code"""
QUESTION = "按流水里的币种区分，分别汇总各开户渠道的实际金额。"


@pytest.mark.parametrize(
    "text",
    [
        QUESTION,
        "统计交易币种、账号数和实际收付总额，按流水中的币种分组。",
        "按开户渠道和交易币种汇总实际收付金额。",
        "以流水币种为准，各组的实际收付合计是多少？",
        "分组用交易的货币区分，统计实付合计。",
    ],
)
def test_currency_comes_from_the_transaction_and_other_constraints_survive(text):
    q = parse_one(SQL, read="mysql")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
        CREATE TABLE user_account(account_no, currency_code, open_channel, is_deleted, balance);
        CREATE TABLE transaction_record(account_no, currency_code, trans_no, trans_type, trans_status, actual_amount, pay_channel, is_deleted);
        INSERT INTO user_account VALUES ('U1','CNY','APP',0,200), ('U2','USD','APP',0,60), ('U3','CNY','APP',1,70);
        INSERT INTO transaction_record VALUES
          ('U1','CNY',1,1,2,13,'alipay',0),
          ('U1','USD',2,1,2,7,'alipay',0),
          ('U1','USD',3,1,2,2,'alipay',0),
          ('U2','USD',4,1,2,10,'alipay',0),
          ('U2','CNY',5,1,2,50,'alipay',1),
          ('U3','USD',6,1,2,70,'alipay',0),
          ('U2','USD',7,1,3,40,'alipay',0),
          ('U1','USD',8,1,2,70,'wechat',0);
        """)
        assert db.execute(SQL).fetchall() == [("APP", "CNY", 1, 13), ("APP", "USD", 1, 10)]
        where = q.args["where"].sql()
        assert dimension_source(q, text, schema())
        assert q.args["where"].sql() == where and "SUM(t.actual_amount)" in q.sql()
        assert q.sql().count("t.currency_code") == 3
        assert db.execute(q.sql()).fetchall() == [("APP", "CNY", 1, 13), ("APP", "USD", 2, 19)]
        assert not dimension_source(q, text, schema())


def test_other_sources_and_other_shared_dimension_names():
    q = parse_one(
        "SELECT p.zone, SUM(CASE WHEN e.zone=p.zone THEN e.cost END) "
        "FROM charges e JOIN plans p ON e.pid=p.pid GROUP BY p.zone"
    )
    meta = {
        "tables": [
            dict(table_name="charges", table_comment="费用明细表"),
            dict(table_name="plans", table_comment="方案表"),
        ],
        "columns": [
            dict(table_name=t, column_name=c, column_comment="地区" if c == "zone" else "")
            for t in ("charges", "plans")
            for c in ("pid", "zone", "cost")
        ],
    }
    assert dimension_source(q, "按费用明细中的地区汇总成本", meta)
    assert "e.zone, SUM(e.cost)" in q.sql() and "GROUP BY e.zone" in q.sql()


def test_explicit_account_grain_regardless_of_alias_order():
    q = parse_one(
        SQL.replace("a.currency_code", "t.currency_code").replace(
            "WHEN t.currency_code", "WHEN a.currency_code"
        )
    )
    assert dimension_source(q, "按账户币种分组统计实际金额", schema())
    assert q.sql().count("a.currency_code") == 3 and "SUM(t.actual_amount)" in q.sql()


@pytest.mark.parametrize(
    "text",
    [
        "按币种汇总流水金额",
        "请显示交易币种、实际金额、账户数",
        "按开户币种分别统计交易金额",
        "按流水币种汇总，但只统计同币种的账户",
        "按交易币种分组，交易与账户两边币种必须相同",
        "按交易币种统计，要求两边都能匹配",
        "按交易币种分组，币种不同的才计入金额",
        "按交易币种分组，交易币种与账户币种对得上才计入",
        "按交易币种分组，汇总交易币种为CNY的交易",
        "只统计美元，按交易币种分组",
        "按账户币种和交易币种分别汇总",
        "请不要按流水币种分组",
        "无需按流水币种分组",
        "按流水币种分组，对方账号用来匹配持有人",
        "按流水币种分组，收款账户和付款账户都要有效",
        "按@分组",
    ],
)
def test_uncertain_comparison_filter_or_role_keeps_original(text):
    q = parse_one(SQL)
    assert not dimension_source(q, text, schema()) and q == parse_one(SQL)


@pytest.mark.parametrize(
    "sql",
    [
        SQL.replace("JOIN transaction_record", "LEFT JOIN transaction_record"),
        SQL.replace("ELSE NULL", "ELSE 0"),
        SQL.replace("THEN t.actual_amount", "AND t.trans_type=1 THEN t.actual_amount"),
        SQL.replace("THEN t.actual_amount", "THEN t.actual_amount+1"),
        SQL.replace("a.currency_code=t.currency_code", "a.currency_code<>t.currency_code"),
        SQL.replace("SUM(", "AVG("),
        SQL.replace(
            "t.account_no\nWHERE", "t.account_no AND a.currency_code=t.currency_code WHERE"
        ),
        SQL.replace("WHERE", "WHERE t.currency_code='USD' AND"),
        SQL.replace("WHERE", "WHERE a.currency_code=t.currency_code AND"),
        SQL.replace("WHERE", "JOIN user_account c ON c.account_no=t.account_no WHERE"),
        SQL.replace("t.account_no\nWHERE", "t.trans_no WHERE"),
        SQL.replace(
            "GROUP BY a.open_channel, a.currency_code", "GROUP BY a.open_channel, t.currency_code"
        ),
        SQL.replace(
            "ORDER BY a.open_channel, a.currency_code", "ORDER BY a.open_channel, t.currency_code"
        ),
        SQL.replace("DISTINCT a.account_no", "DISTINCT a.currency_code"),
        SQL.replace("t.actual_amount", "t.missing"),
        SQL + " LIMIT 2",
    ],
)
def test_scope_or_business_condition_cannot_be_dropped(sql):
    q = parse_one(sql)
    assert not dimension_source(q, QUESTION, schema()) and q == parse_one(sql)


@pytest.mark.parametrize("problem", ["cross", "missing", "duplicate", "tenant"])
def test_schema_must_support_unambiguous_binding(problem):
    m = schema()
    if problem == "cross":
        for k, t in enumerate(m["tables"], 1):
            t["database_id"] = k
    if problem == "missing":
        m["columns"] = [
            c
            for c in m["columns"]
            if not (c["table_name"] == "transaction_record" and c["column_name"] == "currency_code")
        ]
    if problem == "duplicate":
        m["columns"].append(m["columns"][-1])
    if problem == "tenant":
        m["columns"].append(dict(table_name="user_account", column_name="tenant_id"))
    q = parse_one(SQL)
    assert not dimension_source(q, QUESTION, m) and q == parse_one(SQL)
