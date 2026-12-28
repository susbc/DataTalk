"""用独立的枚举值、表名和反例确认限定名及角色绑定。"""

import sqlite3
from contextlib import closing

import pytest

from core.sql.role_scope_repair import repair_role_scope

HOLDER = "逐条列出未删除对象类型为7的记录，按对象ID匹配未删除账户的资金账号，未匹配时持有人留空。"
LEFT = """SELECT l.subject_id,l.scene,a.owner FROM flags l LEFT JOIN wallets a
 ON l.subject_id=a.acct AND l.subject_type=3 WHERE l.deleted=0 AND l.subject_type=7"""
TRANSFER = "成功转账支出的对方账号是收款方账号，按收款方风险等级和交易币种统计不同付款账号数与转出本金，双方都未删除。"
OUT = """SELECT w.grade,w.unit,COUNT(DISTINCT w.acct),SUM(f.principal)
 FROM wallets w JOIN ledger f ON f.peer=w.acct WHERE f.kind=8 AND w.deleted=0
 GROUP BY w.grade,w.unit ORDER BY w.grade,w.unit"""
PAIRED = "找出本账号同一自然日同币种成功充值之外的非充值交易，每笔只列一次，流水未删除。"
PAIR = """SELECT f.acct FROM ledger f WHERE f.kind=8 AND EXISTS(
 SELECT 1 FROM ledger p WHERE p.kind=5 AND p.acct=f.acct AND p.unit=f.unit AND p.day=f.day)
 AND f.deleted=0 AND p.deleted=0"""
OTHER = "同一用户退款当天新下的其他订单，比较两侧 day，订单号不同。按用户编号、退款日期和原订单号返回不重复的组合。"
SECOND = """SELECT DISTINCT s.client_id,r.day,s.sale_id FROM sales s JOIN returns r
 ON s.client_id=r.client_id AND s.day=r.day WHERE s.sale_id!=r.sale_id"""
THIRD = """SELECT DISTINCT s.client_id,r.day,s.sale_id,n.sale_id FROM returns r
 JOIN sales s ON r.sale_id=s.sale_id JOIN sales n ON s.client_id=n.client_id AND n.sale_id!=s.sale_id
 WHERE n.day=r.day AND n.client_id=r.client_id"""


@pytest.fixture
def schema():
    cols = {
        "flags": {
            "subject_id": "对象ID",
            "subject_type": "类型：3-客户 7-账户",
            "scene": "原因",
            "deleted": "",
        },
        "wallets": {
            "acct": "资金账号（唯一）",
            "owner": "用户编号",
            "grade": "风险等级",
            "unit": "币种",
            "deleted": "",
        },
        "ledger": {
            "acct": "资金账号",
            "unit": "币种",
            "peer": "对方账号",
            "principal": "交易本金",
            "kind": "交易类型：5-充值 8-转账支出",
            "deleted": "",
            "day": "",
        },
        "sales": {"sale_id": "订单ID", "client_id": "买家ID", "day": ""},
        "returns": {"return_id": "退款ID", "sale_id": "订单ID", "day": ""},
    }
    return {
        "tables": [dict(table_name=t) for t in cols],
        "columns": [
            dict(table_name=t, column_name=k, column_comment=v, column_type="INT")
            for t, f in cols.items()
            for k, v in f.items()
        ],
    }


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE flags(subject_id,subject_type,scene,deleted);
            CREATE TABLE wallets(acct,owner,grade,unit,deleted);
            CREATE TABLE ledger(acct,unit,peer,principal,kind,deleted,day);
            CREATE TABLE sales(sale_id,client_id,day);
            CREATE TABLE returns(return_id,sale_id,day);
            INSERT INTO flags VALUES (1,7,8,0),(2,7,9,0),(3,7,9,0),(1,3,7,0),(1,7,9,1);
            INSERT INTO wallets VALUES (1,20,4,9,0),(2,21,5,9,1);
            INSERT INTO ledger VALUES (10,3,1,11,8,0,1),(11,3,1,12,8,0,1),(12,3,1,15,8,1,1),
                (10,3,0,20,5,1,1),(11,3,0,20,5,0,1),(11,3,0,11,5,0,1),(10,4,0,2,5,0,1);
            INSERT INTO sales VALUES (1,9,1),(2,9,5),(3,9,5),(4,8,3),(5,7,3);
            INSERT INTO returns VALUES (10,1,5),(11,1,5),(12,4,3);
        """)
        yield db


@pytest.mark.parametrize(
    "sql,question,expected",
    [
        (LEFT, HOLDER, [(1, 8, 20), (2, 9, None), (3, 9, None)]),
        (OUT, TRANSFER, [(4, 3, 2, 23)]),
        (OUT.replace("w.grade", "f.grade").replace("w.unit", "f.unit"), TRANSFER, [(4, 3, 2, 23)]),
        (PAIR, PAIRED, [(11,)]),
        (SECOND, OTHER, [(9, 5, 1)]),
        (THIRD, OTHER, [(9, 5, 1)]),
    ],
)
def test_preserves_required_grain_and_roles(schema, db, sql, question, expected):
    fixed, notes = repair_role_scope(sql, "sqlite", schema, question)
    assert notes and sorted(db.execute(fixed)) == expected
    assert repair_role_scope(fixed, "sqlite", schema, question) is None


@pytest.mark.parametrize(
    "sql,question",
    [
        (LEFT, HOLDER.replace("为7", "为3")),
        (LEFT.replace("l.subject_type=3", "l.subject_type=3 AND a.grade=5"), HOLDER),
        (LEFT.replace("LEFT JOIN", "JOIN"), HOLDER),
        (OUT, TRANSFER.replace("转账支出", "转账收入")),
        (OUT.replace("f.kind=8", "f.kind=5"), TRANSFER),
        (OUT.replace("f.peer=w.acct", "f.acct=w.acct"), TRANSFER),
        (OUT.replace("w.deleted=0", "w.deleted=1"), TRANSFER),
        (PAIR.replace("AND p.deleted=0", "OR p.deleted=0"), PAIRED),
        (PAIR.replace("p.kind=5", "p.kind=5 AND p.deleted=1"), PAIRED),
        (PAIR.replace("p.deleted=0", "p.deleted=1"), PAIRED),
        (SECOND + " AND s.day > 3", OTHER),
        (SECOND.replace("DISTINCT", ""), OTHER),
        (THIRD, OTHER.replace("原订单号", "新订单号")),
        (SECOND, OTHER.replace("原订单号", "新订单号")),
        (THIRD, OTHER + "附上新订单号。"),
        (THIRD.replace("n.day=r.day", "n.day=s.day"), OTHER),
        (THIRD + "; SELECT 1", OTHER),
    ],
)
def test_conflicting_or_incomplete_evidence_never_guesses(schema, sql, question):
    assert repair_role_scope(sql, "sqlite", schema, question) is None


def test_type_selected_in_request_and_rhs_deletion_explicit(schema, db):
    q = "对象类型编码仅取7，按对象ID查资金账号，查不到时持有人填NULL，账户均须未删。"
    sql = LEFT.replace("=3 WHERE", "=3 AND a.deleted=0 WHERE")
    fixed, _ = repair_role_scope(sql, "sqlite", schema, q)
    assert sorted(db.execute(fixed)) == [(1, 8, 20), (2, 9, None), (3, 9, None)]


@pytest.mark.parametrize("payer", ["f.peer", "w.acct"])
def test_recipient_group_uses_event_payer_and_preserves_sort_alias(schema, db, payer):
    sql = (
        OUT.replace("DISTINCT w.acct", "DISTINCT " + payer)
        .replace("w.grade,w.unit,COUNT", "w.grade AS rating,w.unit AS denomination,COUNT")
        .replace("ORDER BY w.grade,w.unit", "ORDER BY rating,denomination")
    )
    question = TRANSFER.replace("收款方风险", "收款账户风险").replace(
        "双方都", "流水和收款账户均须"
    )
    fixed, _ = repair_role_scope(sql, "sqlite", schema, question)
    assert db.execute(fixed).fetchall() == [(4, 3, 2, 23)]


def test_same_day_filter_does_not_cross_currencies(schema, db):
    db.execute("UPDATE ledger SET day='2025-04-13'")
    next(
        c for c in schema["columns"] if c["table_name"] == "ledger" and c["column_name"] == "unit"
    )["column_comment"] = "币种"
    sql = """SELECT f.acct FROM ledger f JOIN (
        SELECT DISTINCT acct,DATE(day) AS d FROM ledger WHERE kind=5 AND deleted=0
        ) p ON f.acct=p.acct AND DATE(f.day)=p.d WHERE f.kind=8 AND f.deleted=0"""
    assert sorted(db.execute(sql)) == [(10,), (11,)]
    fixed, _ = repair_role_scope(sql, "mysql", schema, PAIRED)
    assert db.execute(fixed).fetchall() == [(11,)]
    assert repair_role_scope(fixed, "mysql", schema, PAIRED) is None
    assert (
        repair_role_scope(sql.replace("SELECT DISTINCT", "SELECT"), "mysql", schema, PAIRED) is None
    )


def test_redundant_date_interval_removed_only_on_same_timestamp(schema):
    next(c for c in schema["columns"] if c["table_name"] == "ledger" and c["column_name"] == "day")[
        "column_type"
    ] = "DATETIME"
    sql = PAIR.replace("p.day=f.day", "DATE(p.day)=DATE(f.day) AND p.deleted=0").replace(
        "AND f.deleted=0 AND p.deleted=0",
        "AND f.deleted=0 AND f.day>=DATE(f.day) AND f.day<DATE(f.day)+INTERVAL 1 DAY",
    )
    fixed, _ = repair_role_scope(sql, "mysql", schema, PAIRED)
    assert "INTERVAL" not in fixed and "DATE(p.day) = DATE(f.day)" in fixed
    assert (
        repair_role_scope(sql.replace("INTERVAL 1 DAY", "INTERVAL 2 DAY"), "mysql", schema, PAIRED)
        is None
    )


@pytest.mark.parametrize("extra", ["", " AND s.sale_id!=r.sale_id"])
def test_second_order_uses_separate_role_for_new_purchase(schema, db, extra):
    sql = (
        """SELECT DISTINCT s.client_id,r.day,s.sale_id FROM sales s JOIN returns r
    ON s.sale_id=r.sale_id WHERE s.client_id=r.client_id AND s.day<>r.day"""
        + extra
    )
    q = "用户发生退款的那天买了别的单，比较退款和新订单的 day，订单号不能相同。按用户编号和原订单号等组合只列一次。"
    fixed, _ = repair_role_scope(sql, "sqlite", schema, q)
    assert db.execute(fixed).fetchall() == [(9, 5, 1)]
    assert repair_role_scope(sql + " AND s.day>0", "sqlite", schema, q) is None
