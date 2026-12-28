"""跨问法检查语义约束和候选边界。仅运行本地内存数据。"""

from contextlib import closing
import sqlite3

import pytest

from core.sql.semantic_equivalence import equivalence_warnings, quote_ranking_alias
from core.sql.warehouse_repair import repair_warehouse


@pytest.mark.parametrize("alias", ["rank", "DENSE_RANK", "row_number", "percent_rank"])
def test_preserve_identifiers_and_string(alias):
    sql = f"SELECT DENSE_RANK() OVER(ORDER BY score) AS {alias}, 'rank' AS label FROM events ORDER BY {alias}"
    quoted, notes = quote_ranking_alias(sql, "分数排名")
    assert quoted.count(chr(96) + alias + chr(96)) == 2
    assert quoted.replace(chr(96), "") == sql and notes
    assert not quote_ranking_alias(quoted, "分数排名")


@pytest.mark.parametrize(
    "suffix",
    [
        "; SELECT 1",
        " FOR UPDATE",
        " ORDER BY t.rank",
        " WHERE rank > 1",
        " -- rank",
        " UNION ALL SELECT 0 FROM employees",
    ],
)
def test_do_not_rewrite_scope(suffix):
    sql = "SELECT RANK() OVER(ORDER BY score) AS rank FROM events t"
    assert not quote_ranking_alias(sql + suffix, "排名")
    assert not quote_ranking_alias(sql, "已有 SQL 修改排名")


@pytest.mark.parametrize(
    "question,draft",
    [
        ("一行给出两组均值和差额", "SELECT AVG(v) FROM a UNION ALL SELECT AVG(v) FROM b"),
        ("保留所有并列名次", "SELECT * FROM u ORDER BY x LIMIT 1"),
        ("商品既有没退款的订单也有多笔退款的订单，要求两类订单数", "SELECT COUNT(*) FROM x"),
        (
            "按最后一次退款的 dt 归入所有退款，给出订单量",
            "SELECT dt,COUNT(*) FROM returns GROUP BY dt",
        ),
        (
            "交易总笔数含免费交易，给出最小正手续费，未删除流水都统计",
            "SELECT COUNT(*),MIN(v) FROM t",
        ),
        (
            "账号每个币种成功交易里首次正手续费排第几笔，按创建时间和交易单号升序",
            "SELECT ROW_NUMBER() OVER(ORDER BY x) FROM t",
        ),
    ],
)
def test_partial_structure_warns(question, draft):
    assert equivalence_warnings(draft, "mysql", question)
    assert not equivalence_warnings(draft, "mysql", "已有 SQL，" + question)


@pytest.fixture
def schema():
    cols = {
        "m": {"who": "用户ID", "name": "用户名"},
        "purchases": {"who": "用户ID", "item": "商品ID", "oid": "订单ID"},
        "products": {"item": "商品ID", "label": "类目名称", "grp": "类目ID"},
        "payout": {"oid": "订单ID", "ticket": "退款单ID"},
    }
    return dict(
        tables=[dict(table_name=t) for t in cols],
        columns=[
            dict(table_name=t, column_name=k, column_comment=c, column_type="TEXT")
            for t, v in cols.items()
            for k, c in v.items()
        ],
    )


ABSENT = "哪位注册用户从没买过饮料？用商品资料取类目，给姓名和购买的类目数。"
SQL = """SELECT m.who,m.name,COUNT(DISTINCT g.grp)
 FROM m JOIN purchases b ON m.who=b.who JOIN products g ON g.item=b.item
 WHERE g.label <> '饮料' GROUP BY m.who,m.name"""
BOTH = "按商品统计既有没退款的订单又有至少三笔退款的订单，列出两项订单数。"
FREQ = """WITH payments AS (SELECT oid, COUNT(*) AS times FROM payout GROUP BY oid)
 SELECT p.item, COUNT(DISTINCT CASE WHEN r.oid IS NULL THEN p.oid END) AS n,
 COUNT(DISTINCT CASE WHEN r.times>=3 THEN p.oid END) AS m
 FROM purchases p LEFT JOIN payments r ON r.oid=p.oid GROUP BY p.item"""


def test_exclusion_is_per_buyer(schema):
    sql, _ = repair_warehouse(SQL, "sqlite", schema, ABSENT)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE m(who,name);
            CREATE TABLE purchases(who,item,oid);
            CREATE TABLE products(item,label,grp);
            INSERT INTO m VALUES(1,'甲'),(2,'乙'),(3,'丙');
            INSERT INTO purchases VALUES(1,11,9),(1,12,10),(2,12,11),(2,13,12);
            INSERT INTO products VALUES(11,'饮料','a'),(12,'食品','b'),(13,'服饰','c');
        """)
        assert len(db.execute(SQL).fetchall()) == 2
        assert db.execute(sql).fetchall() == [(2, "乙", 2)]
        assert not repair_warehouse(sql, "sqlite", schema, ABSENT)


def test_frequency_by_order(schema):
    sql, _ = repair_warehouse(FREQ, "sqlite", schema, BOTH)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE purchases(who,item,oid);
            CREATE TABLE payout(oid,ticket);
            INSERT INTO purchases VALUES(1,11,9),(1,11,10),(2,12,11),(2,13,12);
            INSERT INTO payout VALUES(9,1),(9,2),(9,3),(12,4),(12,5),(12,6);
        """)
        assert db.execute(sql).fetchall() == [(11, 1, 1)]
        assert not repair_warehouse(sql, "sqlite", schema, BOTH)


@pytest.mark.parametrize(
    "sql,query",
    [
        (FREQ.replace(">=3", ">=2"), BOTH),
        (FREQ.replace("r.oid=p.oid", "r.oid=p.item"), BOTH),
        (FREQ.replace("COUNT(*)", "SUM(ticket)"), BOTH),
        (FREQ.replace("LEFT JOIN", "JOIN"), BOTH),
        (FREQ, BOTH + "不要求两种同时满足。"),
        (SQL.replace("饮料", "鞋子"), ABSENT),
        (SQL.replace("JOIN", "LEFT JOIN"), ABSENT),
        (SQL.replace("g.label", "m.name"), ABSENT),
        (SQL, ABSENT + "跨库"),
    ],
)
def test_do_not_change_other_criteria(schema, sql, query):
    assert not repair_warehouse(sql, "sqlite", schema, query)
