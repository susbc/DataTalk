"""同一输出的实体在不同 SQL 角色下，使用合成数据核对粒度和状态枚举。"""

from contextlib import closing
from copy import deepcopy
import sqlite3

import pytest

from core.sql.entity_repair import repair_entity

PAIR_Q = "两两配对资金账号，账户类型不同、币种一致、开户渠道相同。双方未删，每对按字典序仅一次。"
ACT_Q = "用户黑名单按风险等级看名下账户不同支付渠道和失败笔数，没有账户、无流水均保留并补零，排除已删除。"
DAY_Q = "每笔退款按退款日期和用户注册城市的省编码分组，按 ds 求下单当日和下单日之后金额，缺失补零。"
PAIRS = """SELECT a.wallet,b.wallet,a.origin,a.unit FROM wallets a JOIN wallets b
 ON a.origin=b.origin AND a.unit=b.unit AND a.category<b.category AND a.wallet<b.wallet
 WHERE a.deleted=0 AND b.deleted=0"""
ACT = """SELECT f.ref_id,f.grade,COUNT(DISTINCT e.gateway),
 SUM(CASE WHEN e.state!=7 THEN 1 ELSE 0 END) FROM flags f
 LEFT JOIN wallets w ON f.ref_id=w.holder AND w.deleted=0
 LEFT JOIN events e ON w.wallet=e.wallet AND e.deleted=0
 WHERE f.deleted=0 AND f.kind=4 GROUP BY f.ref_id,f.grade"""
DAYS = """SELECT r.ds AS refund_day,a.region_code,
 SUM(CASE WHEN r.ds=o.ds THEN r.value ELSE 0 END) AS today,
 SUM(CASE WHEN r.ds>=o.ds THEN r.value ELSE 0 END) AS later
 FROM returns r JOIN sales o ON r.sale_id=o.sale_id
 JOIN area_info a ON o.member_id=a.member_id AND o.ds=a.ds
 GROUP BY r.ds,a.region_code ORDER BY r.ds,a.region_code"""


@pytest.fixture
def schema():
    cols = {
        "wallets": {
            "seq": "内部主键",
            "wallet": "资金账号（唯一）",
            "origin": "开户渠道",
            "unit": "币种",
            "category": "账户类型",
            "holder": "用户编号",
            "deleted": "",
        },
        "events": {
            "gateway": "支付渠道",
            "state": "状态：4-待处理 7-成功 9-失败",
            "wallet": "资金账号",
            "deleted": "",
        },
        "flags": {"ref_id": "对象ID", "grade": "风险等级", "kind": "分类：4-用户", "deleted": ""},
        "sales": {"sale_id": "订单ID", "member_id": "用户ID", "ds": ""},
        "returns": {"sale_id": "订单ID", "ds": "", "value": "退款金额"},
        "member_info": {"member_id": "用户ID", "area_code": "城市编码", "ds": ""},
        "area_info": {"area_code": "城市编码", "region_code": "省编码", "ds": ""},
        "dim_area": {"area_code": "城市编码", "region_code": "省编码", "ds": ""},
    }
    return {
        "tables": [dict(table_name=t) for t in cols],
        "columns": [
            dict(
                table_name=t,
                column_name=k,
                column_comment=v,
                column_type="TEXT" if k == "wallet" else "INT",
                is_primary_key=k == "seq",
            )
            for t, f in cols.items()
            for k, v in f.items()
        ],
    }


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE wallets(seq INTEGER PRIMARY KEY,wallet TEXT UNIQUE,origin TEXT,unit TEXT,category INTEGER,holder INTEGER,deleted INT);
            INSERT INTO wallets VALUES(3,'10','web','U',8,1,0),(2,'2','web','U',3,1,0),(1,'3','web','U',8,2,0),
                (4,'4','app','U',1,3,0),(5,'5','web','C',2,5,0),(6,'1','web','U',6,1,1);
            CREATE TABLE events(wallet TEXT,gateway TEXT,state INT,deleted INT);
            INSERT INTO events VALUES('10','mobile',4,0),('10','web',7,0),('2','mobile',9,0),('2','fax',9,1),('1','zip',9,0);
            CREATE TABLE flags(ref_id INT,grade INT,kind INT,deleted INT);
            INSERT INTO flags VALUES (1,3,4,0),(2,2,4,0),(6,1,4,0),(7,4,3,0),(8,4,4,1);
            CREATE TABLE sales(sale_id INT,member_id INT,ds INT);
            INSERT INTO sales VALUES(1,3,1),(2,4,2),(3,5,3);
            CREATE TABLE returns(sale_id INT,ds INT,value REAL);
            INSERT INTO returns VALUES(1,2,3),(1,2,3),(2,2,7),(3,3,2);
            CREATE TABLE member_info(member_id INT,area_code INT,ds INT);
            INSERT INTO member_info VALUES (3,10,8),(4,11,8),(5,12,8);
            CREATE TABLE area_info(area_code INT,region_code INT,ds INT);
            INSERT INTO area_info VALUES (10,91,7),(11,91,7),(12,92,7);
        """)
        yield db


@pytest.mark.parametrize("dialect", ["sqlite", "mysql", "hive"])
@pytest.mark.parametrize(
    "query,question,expected",
    [
        (PAIRS, PAIR_Q, [("10", "2", "web", "U"), ("2", "3", "web", "U")]),
        (ACT, ACT_Q, [(1, 3, 2, 1), (2, 2, 0, 0), (6, 1, 0, 0)]),
        (DAYS, DAY_Q, [(2, 91, 7, 6), (3, 92, 2, 0)]),
        (
            DAYS.replace("area_info a", "member_info a").replace(">=", ">"),
            DAY_Q,
            [(2, 91, 7, 6), (3, 92, 2, 0)],
        ),
    ],
)
def test_entity_roles_use_correct_identity_grain_and_enum(
    schema, db, query, question, expected, dialect
):
    original = deepcopy(schema)
    fixed, notes = repair_entity(query, dialect, schema, question)
    assert notes and schema == original
    assert sorted(db.execute(fixed)) == expected
    assert repair_entity(fixed, dialect, schema, question) is None


@pytest.mark.parametrize(
    "sql,question",
    [
        (PAIRS.replace("a.wallet<b.wallet", "a.seq<b.seq"), PAIR_Q),
        (PAIRS.replace("a.unit=b.unit", "a.unit<>b.unit"), PAIR_Q),
        (PAIRS.replace("a.deleted=0", "a.deleted=1"), PAIR_Q),
        (PAIRS, PAIR_Q + "按类型排序。"),
        (ACT, ACT_Q + "所有非成功交易都算失败。"),
        (ACT.replace("!=7", "!=4"), ACT_Q),
        (ACT.replace("e.deleted=0", "e.deleted=1"), ACT_Q),
        (ACT.replace("LEFT JOIN", "INNER JOIN"), ACT_Q),
        (DAYS.replace("o.ds=a.ds", "o.ds<a.ds"), DAY_Q),
        (DAYS.replace("o.ds=a.ds", "o.ds=a.ds AND r.value>0"), DAY_Q),
        (DAYS.replace("r.ds>=o.ds", "r.ds<=o.ds"), DAY_Q),
        (DAYS, DAY_Q + "分区必须一致。"),
        (DAYS + "; SELECT 1", DAY_Q),
    ],
)
def test_does_not_alter_unverified_conditions(schema, sql, question):
    assert repair_entity(sql, "sqlite", schema, question) is None


@pytest.mark.parametrize(
    "issue", ["multi_key", "competing_city", "partition", "role", "declared", "tenant", "cross_db"]
)
def test_no_speculative_dimension_join(schema, issue):
    cols = schema["columns"]
    if issue == "multi_key":
        cols.append(dict(table_name="member_info", column_name="shipping_area_code"))
    elif issue == "competing_city":
        schema["tables"].append(dict(table_name="area"))
        cols.extend([dict(c, table_name="area") for c in cols if c["table_name"] == "area_info"])
    elif issue == "partition":
        next(c for c in cols if c["table_name"] == "area_info" and c["column_name"] == "ds")[
            "is_partition_key"
        ] = True
    elif issue == "role":
        next(c for c in cols if c["table_name"] == "sales" and c["column_name"] == "member_id")[
            "column_comment"
        ] = "销售ID"
    elif issue == "declared":
        schema["relationships"] = [
            dict(from_table="sales", to_table="member_info", extra_condition="x=1")
        ]
    elif issue == "tenant":
        cols.append(dict(table_name="member_info", column_name="tenant_id"))
    elif issue == "cross_db":
        schema["database_name"] = "main"
        next(c for c in cols if c["table_name"] == "member_info")["database_name"] = "other"
    sql = DAYS.replace("area_info a", "member_info a") if issue == "competing_city" else DAYS
    assert repair_entity(sql, "sqlite", schema, DAY_Q) is None


def test_pair_grain_not_coalesced_into_type_groups(schema, db):
    sql = """SELECT CASE WHEN a.category<b.category THEN a.wallet ELSE b.wallet END AS smaller,
        CASE WHEN a.category<b.category THEN b.wallet ELSE a.wallet END AS larger,
        a.origin,a.unit FROM wallets a JOIN wallets b ON a.origin=b.origin AND a.unit=b.unit
        WHERE a.seq<b.seq AND a.category<>b.category AND a.deleted=0 AND b.deleted=0
        GROUP BY a.origin,a.unit,a.category,b.category HAVING COUNT(DISTINCT a.wallet,b.wallet)>0"""
    fixed, _ = repair_entity(sql, "mysql", schema, PAIR_Q)
    assert sorted(db.execute(fixed)) == [("10", "2", "web", "U"), ("2", "3", "web", "U")]
    assert repair_entity(sql.replace(")>0", ")>1"), "mysql", schema, PAIR_Q) is None
