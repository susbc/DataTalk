"""在合成的多币种台账验证窗口、未匹配收入和名单范围，不使用业务库。"""

from contextlib import closing
import sqlite3

import pytest

from core.sql.flow_repair import repair_flow


@pytest.fixture
def catalog():
    ledger = dict(
        event="平台交易单号（全局唯一）",
        wallet="资金账号",
        peer="对方账号",
        unit="交易币种",
        stamp="创建时间",
        amount="交易本金",
        cost="手续费金额",
        kind="交易类型：7-转账支出 8-转账收入",
        state="交易状态：4-失败 6-成功",
        is_deleted="",
    )
    wallets = dict(
        wallet="本方账号（唯一）",
        customer="用户编号",
        base="币种",
        is_deleted="逻辑删除：0-未删 1-已删",
    )
    alerts = dict(
        subject="拉黑对象", flag="对象类型：8-用户 9-设备", created="创建时间", is_deleted=""
    )
    definitions = {"ledger": ledger, "wallets": wallets, "alerts": alerts}
    return {
        "tables": [
            dict(table_name=t, table_comment=title)
            for t, title in zip(definitions, ["流水", "资金账户", "名单"], strict=True)
        ],
        "columns": [
            dict(
                table_name=t,
                column_name=k,
                column_type="INT"
                if k in {"state", "flag", "kind", "is_deleted", "amount", "cost"}
                else "TEXT",
                column_comment=label,
                is_nullable=False,
            )
            for t, fields in definitions.items()
            for k, label in fields.items()
        ],
    }


LAG = """WITH events AS (
 SELECT wallet,unit,event,amount,stamp,
 ROW_NUMBER() OVER (PARTITION BY wallet,unit ORDER BY stamp,event) AS seq
 FROM ledger WHERE state=6 AND is_deleted=0)
 SELECT e.event, LAG(e.amount,1) OVER (PARTITION BY e.wallet,e.unit ORDER BY e.stamp,e.event) AS prior,
 e.amount FROM events e WHERE e.seq>1
 AND e.amount<LAG(e.amount,1) OVER (PARTITION BY e.wallet,e.unit ORDER BY e.stamp,e.event)"""
LAG_Q = "每个资金账号按交易币种查未删除的成功流水，按创建时间升序、交易单号升序，本笔本金比前一笔低的有哪些？"
LIST = """SELECT a.base, COUNT(l.event), SUM(CASE WHEN l.stamp>=b.created THEN 1 ELSE 0 END)
 FROM wallets a JOIN ledger l ON a.wallet=l.wallet
 LEFT JOIN alerts b ON a.customer=b.subject AND b.flag=8
 WHERE a.is_deleted=0 AND l.is_deleted=0 GROUP BY a.base ORDER BY a.base"""
LIST_Q = "不限交易状态，按交易币种看未删流水总笔数、创建时间达到或晚于持有人未删除的用户类黑名单录入时间的笔数，没有名单也算，忽略到期时间。"
NEVER = """SELECT l.wallet, l.unit, COUNT(l.event), SUM(l.cost) FROM ledger l
 WHERE l.kind=7 AND l.state=6 GROUP BY l.wallet,l.unit
 HAVING l.wallet NOT IN (SELECT DISTINCT e.wallet FROM ledger e
 WHERE e.kind=8 AND e.state=6 AND e.is_deleted=0) ORDER BY l.wallet"""
NEVER_Q = "未删除的资金账户有成功转出，本方账号在任意币种没有成功转入流水，按交易币种统计未删流水的转出笔数与手续费。"
REVERSE = """SELECT s.event,s.wallet,s.peer,s.amount FROM ledger s LEFT JOIN ledger r
 ON s.peer=r.wallet AND s.unit=r.unit AND s.amount=r.amount
 WHERE s.state=6 AND s.kind=7 AND s.is_deleted=0 AND s.wallet=r.peer AND s.peer=r.wallet
 AND r.state=6 AND r.kind=8 AND r.is_deleted=0 AND r.event IS NULL"""
REVERSE_Q = "找未删除的成功转账支出中未匹配成功转账收入的记录，双方本方账号与对方账号互换，本金相等，交易币种相同，不限时间。"


@pytest.mark.parametrize(
    "sql,question,expected",
    [
        (LAG, LAG_Q, [(102, 100, 60), (112, 20, 8)]),
        (LIST, LIST_Q, [("C", 5, 4), ("D", 3, 1)]),
        (NEVER, NEVER_Q, [("c", "D", 2, 5)]),
        (
            REVERSE,
            REVERSE_Q,
            [
                (102, "a", "c", 60),
                (105, "a", "b", 80),
                (109, "c", "b", 20),
                (110, "d", "b", 30),
                (111, "e", "b", 33),
                (112, "c", "b", 8),
            ],
        ),
    ],
    ids=["lag", "holder", "no-incoming", "reverse"],
)
def test_preserve_scope_and_currency_roles(catalog, sql, question, expected):
    adjusted, notes = repair_flow(sql, "sqlite", catalog, question)
    assert notes and repair_flow(adjusted, "sqlite", catalog, question) is None
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE ledger(event INTEGER PRIMARY KEY,wallet,peer,unit,stamp,amount,cost,kind,state,is_deleted);
            INSERT INTO ledger VALUES
             (101,'a','b','C',1,100,4,7,6,0),(102,'a','c','C',1,60,2,7,6,0),
             (103,'a','b','C',2,40,1,7,4,0),(104,'a','b','C',3,30,1,7,6,1),
             (105,'a','b','C',4,80,3,7,6,0),(106,'a','c','D',5,10,0,8,6,0),
             (107,'b','a','C',1,100,0,8,6,0),(108,'c','a','C',1,60,0,8,6,1),
             (109,'c','b','D',2,20,3,7,6,0),(110,'d','b','C',2,30,3,7,6,0),
             (111,'e','b','D',5,33,3,7,6,0),(112,'c','b','D',2,8,2,7,6,0);
            CREATE TABLE wallets(wallet PRIMARY KEY,customer,base,is_deleted);
            INSERT INTO wallets VALUES ('a','AA','C',0),('b','BB','D',0),('c','CC','C',0),('d','DD','C',1);
            CREATE TABLE alerts(subject,flag,created,is_deleted, UNIQUE(subject,flag));
            INSERT INTO alerts VALUES ('AA',8,1,0),('BB',9,1,0),('CC',8,1,1);
        """)
        assert sorted(db.execute(adjusted)) == expected


@pytest.mark.parametrize(
    "sql,question",
    [
        (LAG.replace("e.amount,1", "e.amount,2"), LAG_Q),
        (LAG.replace("ORDER BY stamp,event", "ORDER BY stamp DESC,event"), LAG_Q),
        (LAG.replace("e.seq>1", "e.seq>2"), LAG_Q),
        (LAG.replace("e.amount<", "e.amount<="), LAG_Q),
        (LAG.replace("state=6", "state=4"), LAG_Q),
        (LAG.replace("AS prior", "AS seq"), LAG_Q),
        (LAG.replace("FROM events", "FROM archive.events"), LAG_Q),
        (LIST.replace("flag=8", "flag=9"), LIST_Q),
        (LIST.replace("LEFT JOIN", "INNER JOIN"), LIST_Q),
        (LIST.replace("l.stamp>=", "l.stamp>"), LIST_Q),
        (LIST, LIST_Q.replace("未删除的用户类", "用户类")),
        (NEVER.replace("e.kind=8", "e.kind=7"), NEVER_Q),
        (NEVER.replace("e.state=6", "e.state=6 AND e.unit=l.unit"), NEVER_Q),
        (NEVER + " LIMIT 1", NEVER_Q),
        (NEVER, NEVER_Q.replace("任意币种", "同币种")),
        (REVERSE.replace("s.wallet=r.peer", "s.wallet=r.wallet"), REVERSE_Q),
        (REVERSE.replace("r.event IS NULL", "r.peer IS NULL"), REVERSE_Q),
        (REVERSE.replace("s.unit=r.unit AND ", ""), REVERSE_Q),
        (REVERSE.replace("r.state=6", "r.state=4"), REVERSE_Q),
        (REVERSE + "; SELECT 1", REVERSE_Q),
    ],
)
def test_do_not_infer_when_direction_scope_or_filters_differ(catalog, sql, question):
    assert repair_flow(sql, "sqlite", catalog, question) is None


@pytest.mark.parametrize(
    "alteration", ["tenant", "duplicate", "foreign", "nullable", "not-unique", "conflicting-code"]
)
def test_only_single_authoritative_master_key_in_same_scope(catalog, alteration):
    fields = catalog["columns"]
    key = next(c for c in fields if c["table_name"] == "wallets" and c["column_name"] == "wallet")
    if alteration == "tenant":
        fields.append(dict(table_name="wallets", column_name="tenant_id"))
    elif alteration == "duplicate":
        catalog["tables"].append(dict(table_name="dupe", table_comment="主账户"))
        fields.extend([dict(c, table_name="dupe") for c in fields if c["table_name"] == "wallets"])
    elif alteration == "foreign":
        catalog["database_name"] = "first"
        key["database_name"] = "second"
    elif alteration == "nullable":
        key["is_nullable"] = True
    elif alteration == "not-unique":
        key["column_comment"] = "资金账号"
    elif alteration == "conflicting-code":
        next(c for c in fields if c["column_name"] == "is_deleted")["column_comment"] = (
            "0-已删 1-未删"
        )
    assert repair_flow(NEVER, "mysql", catalog, NEVER_Q) is None
