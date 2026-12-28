"""用不同命名的流水表、枚举和反例行验证交易校验器。"""

from contextlib import closing
import sqlite3

import pytest

from core.sql.transaction_consistency import repair_transaction


@pytest.fixture
def schema():
    labels = {
        "book": dict(
            seq="平台交易单号（唯一）",
            wallet="资金账号",
            peer="对方账号",
            fx="交易币种",
            tag="支付渠道",
            at_time="创建时间",
            amt="本金金额",
            cost="手续费",
            state="交易状态：4-处理中 7-成功 8-失败",
            kind="类型：5-充值 6-转账支出 7-转账收入",
            is_deleted="",
        ),
        "owners": dict(
            wallet="资金账号（全局唯一）",
            client="用户编号",
            channel="开户渠道",
            unit="币种",
            is_deleted="逻辑删除：0-未删 1-已删",
        ),
        "bans": dict(
            subject="拉黑对象", btype="类型：9-用户 8-设备", logged="创建时间", is_deleted=""
        ),
    }
    return {
        "tables": [dict(table_name=t) for t in labels],
        "columns": [
            dict(
                table_name=t, column_name=k, column_comment=v, column_type="INT", is_nullable=False
            )
            for t, desc in labels.items()
            for k, v in desc.items()
        ],
    }


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("""
            CREATE TABLE owners(wallet PRIMARY KEY,client,channel,unit,is_deleted);
            INSERT INTO owners VALUES (1,10,'app','C',0),(2,20,'app','D',0),(3,30,'web','C',0),(4,30,'app','C',1);
            CREATE TABLE bans(subject,btype,logged,is_deleted);
            INSERT INTO bans VALUES (10,9,1,0),(20,9,1,1),(30,8,1,0);
            CREATE TABLE book(seq PRIMARY KEY,wallet,peer,fx,tag,at_time,amt,cost,state,kind,is_deleted);
            INSERT INTO book VALUES
              (1,1,2,'C','x',1,20,0,7,6,0),
              (2,1,3,'C','x',1,10,2,7,6,0),
              (3,1,3,'C','y',2,35,1,7,6,0),
              (4,1,3,'C','x',3,30,4,7,6,1),
              (5,2,1,'C','x',3,0,0,7,6,0),
              (6,1,2,'D','y',3,20,0,7,5,0),
              (7,2,3,'C','x',4,50,0,4,5,0),
              (8,2,3,'C','x',5,25,0,8,5,0),
              (9,2,3,'C','x',6,10,2,7,5,1);
            PRAGMA query_only=ON;
        """)
        yield conn


EXTREME = """SELECT b.fx, COUNT(b.seq), MIN(b.cost) AS low_cost
 FROM book b WHERE b.state=7 AND b.is_deleted=0 GROUP BY b.fx"""
EXTREME_Q = "未删除成功交易的最低正手续费，分交易币种统计总交易笔数，免费交易也计入。"
RATE = """SELECT b.tag, COUNT(*), CAST(SUM(CASE WHEN b.state<>7 THEN 1 ELSE 0 END) AS DECIMAL(8,3))/COUNT(*)
 FROM book b WHERE b.kind=5 AND b.is_deleted=0 GROUP BY b.tag"""
RATE_Q = "忽略已删除的充值交易，按渠道列总笔数和失败率，全部状态均参与。"
AMOUNT = """SELECT fx, SUM(amt), SUM(CASE WHEN state=8 THEN amt ELSE 0 END) AS failed,
 1.0*SUM(CASE WHEN state=8 THEN amt ELSE 0 END)/SUM(amt)
 FROM book WHERE is_deleted=0 GROUP BY fx"""
AMOUNT_Q = "未删流水按交易币种统计所有状态的本金合计、失败交易的本金占比。"
ROLES = """SELECT b.seq FROM book b JOIN owners p ON p.wallet=b.wallet JOIN owners r ON r.wallet=b.peer
 WHERE p.is_deleted=0 AND r.is_deleted=0 AND b.kind=6 AND b.state=7"""
ROLES_Q = "成功转出流水的双方账户都找到，忽略已删除的流水和账户。"
ORDER = """ROW_NUMBER() OVER (PARTITION BY b.wallet,b.fx ORDER BY b.at_time,b.seq) AS pos"""
ORDINAL = f"""SELECT b.wallet,b.fx,{ORDER} FROM book b
 WHERE b.state=7 AND b.is_deleted=0 AND b.cost>0 GROUP BY b.wallet,b.fx,pos"""
LAYER = f"""WITH ranked AS (SELECT b.wallet,b.fx,b.cost,{ORDER} FROM book b
 WHERE b.state=7 AND b.is_deleted=0 AND b.cost>0)
 SELECT wallet,fx,MIN(pos) FROM ranked GROUP BY wallet,fx"""
ORDINAL_Q = (
    "按资金账号和币种统计未删除成功流水，依创建时间及平台交易单号升序，第一笔正手续费是第几笔？"
)
NEVER = """SELECT b.tag,b.fx,COUNT(DISTINCT b.wallet),SUM(b.cost) FROM book b JOIN owners o ON o.wallet=b.wallet
 WHERE b.state=7 AND b.kind=5 AND b.is_deleted=0 AND o.is_deleted=0
 GROUP BY b.tag,b.fx HAVING COUNT(DISTINCT b.wallet)>0 AND SUM(b.cost)>0"""
NEVER_Q = "未曾成功充值的账户，不论任何渠道或币种。统计成功交易的不同账号数和手续费合计。账户和流水都排除已删除项。"
MARKED = """SELECT a.unit,COUNT(*),SUM(CASE WHEN b.at_time>=n.logged THEN 1 ELSE 0 END)
 FROM owners a JOIN book b ON b.wallet=a.wallet LEFT JOIN bans n ON n.subject=a.client AND n.btype=9
 WHERE b.is_deleted=0 AND a.is_deleted=0 GROUP BY a.unit"""
MARKED_Q = "账户、流水和名单均排除已删除记录。不限交易状态，按流水币种统计总笔数和交易时间不早于持有人加入用户黑名单时间的笔数。"
FLAG = """SELECT b.fx,CASE WHEN EXISTS(SELECT 1 FROM bans n
 WHERE n.subject=b.client AND n.btype=9 AND n.is_deleted=0) THEN 1 ELSE 0 END AS hit,
 COUNT(DISTINCT b.client),SUM(b.amt) FROM book b JOIN owners a ON b.wallet=a.wallet
 WHERE a.is_deleted=0 AND b.is_deleted=0 GROUP BY b.fx,hit HAVING SUM(b.amt)<>0"""
FLAG_Q = "账户、流水和名单均排除已删除记录。不分交易状态，按交易币种、持有人是否上用户黑名单的标记统计去重人数和本金。"
PEERS = """SELECT e.fx,CASE WHEN e.tag=s.tag THEN 1 ELSE 0 END AS same_channel,
 COUNT(DISTINCT e.seq), SUM(e.cost) FROM book e
 JOIN book s ON e.wallet=s.peer AND e.state=7 AND e.kind=6 AND s.state=7 AND s.kind=7
 JOIN owners p ON e.wallet=p.wallet AND p.is_deleted=0
 JOIN owners r ON s.peer=r.wallet AND r.is_deleted=0
 WHERE s.is_deleted=0 AND e.is_deleted=0 GROUP BY e.fx,same_channel"""
PEERS_Q = "核对转出成功的流水，付款和收款双方都匹配，比较开户渠道相同和不同的各有几笔，手续费合计多少？流水和账户均未删除，按交易币种统计。"
PRECEDING = """SELECT b.seq,b.amt AS prior,b.amt FROM book b
 JOIN (SELECT wallet,seq,amt,at_time,
 ROW_NUMBER() OVER(PARTITION BY wallet,fx ORDER BY at_time,seq) AS pos
 FROM book WHERE state=7 AND is_deleted=0) s ON b.wallet=s.wallet AND b.seq=s.seq AND b.fx=s.fx
 WHERE b.is_deleted=0 AND b.state=7 AND b.amt<(SELECT amt FROM book WHERE wallet=b.wallet AND fx=b.fx
 AND is_deleted=0 AND state=7 ORDER BY at_time,seq LIMIT 1 OFFSET 1)"""
PRECEDING_Q = "查未删除的成功流水，在同一账号和币种中按创建时间及交易单号升序，哪些本金比前一笔少？"
LEFT_FLAG = """SELECT a.unit,CASE WHEN n.btype=9 THEN 1 ELSE 0 END AS hit,
 COUNT(DISTINCT a.client),SUM(b.amt) FROM book b JOIN owners a ON b.wallet=a.wallet
 LEFT JOIN bans n ON n.subject=a.client AND n.btype=9
 WHERE a.is_deleted=0 AND b.is_deleted=0 AND n.is_deleted=0
 GROUP BY a.unit,hit HAVING SUM(b.amt)>0"""


@pytest.mark.parametrize(
    "sql,question,expected",
    [
        (PEERS, PEERS_Q, [("C", 0, 2, 3), ("C", 1, 2, 0)]),
        (PRECEDING, PRECEDING_Q, [(2, 20, 10)]),
        (PRECEDING, PRECEDING_Q.replace("少", "多"), [(3, 10, 35)]),
        (LEFT_FLAG, FLAG_Q, [("C", 0, 1, 75), ("C", 1, 1, 65), ("D", 1, 1, 20)]),
        (EXTREME, EXTREME_Q, [("C", 4, 1), ("D", 1, None)]),
        (
            EXTREME.replace("b.state=7", "b.cost>0 AND b.state=7"),
            EXTREME_Q,
            [("C", 4, 1), ("D", 1, None)],
        ),
        (RATE, RATE_Q, [("x", 2, 0.5), ("y", 1, 0.0)]),
        (AMOUNT, AMOUNT_Q, [("C", 140, 25 / 140), ("D", 20, 0)]),
        (ROLES, ROLES_Q, [(1,), (2,), (3,), (5,)]),
        (ORDINAL, ORDINAL_Q, [(1, "C", 2)]),
        (LAYER, ORDINAL_Q, [(1, "C", 2)]),
        (LAYER.replace("b.fx,b.cost,", "b.fx,"), ORDINAL_Q, [(1, "C", 2)]),
        (ORDINAL, ORDINAL_Q.replace("第一笔", "最后一笔"), [(1, "C", 3)]),
        (NEVER, NEVER_Q, [("x", "C", 1, 0)]),
        (MARKED, MARKED_Q, [("C", 6, 3), ("D", 1, 1)]),
        (
            MARKED.replace("b.is_deleted=0", "n.is_deleted=0 AND b.is_deleted=0"),
            MARKED_Q,
            [("C", 6, 3), ("D", 1, 1)],
        ),
        (FLAG, FLAG_Q, [("C", 0, 1, 75), ("C", 1, 1, 65), ("D", 1, 1, 20)]),
    ],
)
def test_execution_and_idempotence(sql, question, expected, schema, db):
    candidate, notes = repair_transaction(sql, question, "sqlite", schema)
    assert notes
    assert repair_transaction(candidate, question, "sqlite", schema) == (candidate, [])
    assert sorted(db.execute(candidate)) == expected


@pytest.mark.parametrize(
    "sql,question",
    [
        (PEERS, PEERS_Q.replace("相同和不同", "相同填0和不同填1")),
        (PEERS.replace("e.wallet=s.peer", "s.wallet=e.peer"), PEERS_Q),
        (PEERS.replace("s.state=7", "s.state=4"), PEERS_Q),
        (PRECEDING.replace("OFFSET 1", "OFFSET 2"), PRECEDING_Q),
        (PRECEDING.replace("b.state=7", "b.state=7 AND b.tag='x'"), PRECEDING_Q),
        (PRECEDING, PRECEDING_Q.replace("前一笔", "前两笔")),
        (EXTREME, EXTREME_Q.replace("也计入", "不计入")),
        (EXTREME.replace("b.state=7", "b.cost>=10 AND b.state=7"), EXTREME_Q),
        (EXTREME.replace("COUNT(b.seq)", "COUNT(DISTINCT b.wallet)"), EXTREME_Q),
        (EXTREME.replace("b.cost", "b.amt"), EXTREME_Q),
        (RATE.replace("b.state<>7", "b.state=4"), RATE_Q),
        (RATE, RATE_Q.replace("全部状态", "成功与失败两种状态")),
        (AMOUNT, AMOUNT_Q + "另列失败本金。"),
        (ROLES, ROLES_Q.replace("流水和账户", "账户")),
        (ROLES, ROLES_Q + "但包含已删除流水。"),
        (ROLES + "; SELECT 1", ROLES_Q),
        (ROLES + " /* other */", ROLES_Q),
        (ROLES.replace("book b", "other.book b"), ROLES_Q),
        (ORDINAL.replace("b.at_time,", "b.at_time DESC,"), ORDINAL_Q),
        (ORDINAL.replace("b.state=7", "b.state=4"), ORDINAL_Q),
        (LAYER.replace("b.cost>0", "b.cost>3"), ORDINAL_Q),
        (LAYER.replace("MIN(pos)", "MAX(pos)"), ORDINAL_Q),
        (LAYER.replace("b.wallet,b.fx ORDER", "b.wallet,b.tag ORDER"), ORDINAL_Q),
        (NEVER, NEVER_Q + "手续费合计必须为正。"),
        (NEVER, NEVER_Q.replace("任何渠道或币种", "同一币种")),
        (NEVER.replace("b.state=7", "b.state=7 AND b.tag='x'"), NEVER_Q),
        (FLAG, FLAG_Q + "只要本金合计大于0的组合。"),
    ],
)
def test_conflicting_or_unsupported(schema, sql, question):
    assert repair_transaction(sql, question, "mysql", schema) == (sql, [])


@pytest.mark.parametrize("change", ["scope", "ambiguous", "tenant", "delete", "nullable", "no-key"])
def test_evidence_required(schema, change):
    field = next(
        c
        for c in schema["columns"]
        if c["column_name"] == "is_deleted" and c["table_name"] == "owners"
    )
    if change == "scope":
        schema["database_name"] = "first"
        field["database_name"] = "second"
    elif change == "ambiguous":
        schema["columns"].append(dict(field))
    elif change == "tenant":
        schema["columns"].append(dict(field, column_name="tenant_id"))
    elif change == "delete":
        field["column_comment"] = "1-未删 0-已删"
    elif change == "nullable":
        field["is_nullable"] = True
    else:
        next(
            c
            for c in schema["columns"]
            if c["table_name"] == "owners" and c["column_name"] == "wallet"
        )["column_comment"] = "资金账号"
    assert repair_transaction(ROLES, ROLES_Q, "mysql", schema) == (ROLES, [])


FRACTION = """SELECT fx,COUNT(*),SUM(CASE WHEN cost>0 THEN 1 ELSE 0 END) AS partial_count,
 CAST(SUM(CASE WHEN cost>0 THEN 1 ELSE 0 END) AS DECIMAL(10, 4))/COUNT(*) AS share
 FROM book WHERE is_deleted=0 AND state=7 GROUP BY fx"""
FRACTION_Q = "对未删成功流水按币种算笔数和收费覆盖率，收费指正手续费，用小数。"
NEIGHBOR = """WITH prior AS (
 SELECT b.seq,b.amt AS now_amt,LAG(b.amt,1,0) OVER(PARTITION BY b.wallet,b.fx ORDER BY b.at_time,b.seq) AS prev
 FROM book b WHERE b.state=7 AND b.is_deleted=0)
 SELECT p.seq,p.prev,p.now_amt FROM prior p WHERE p.now_amt>p.prev"""
NEIGHBOR_Q = (
    "按账户与交易币种分析成功且未删除的交易，按创建时间和交易单号升序，哪笔本金比上一笔高？"
)
TWICE = f"""WITH ranked AS (SELECT b.wallet,b.fx,b.cost,{ORDER} FROM book b
 WHERE b.state=7 AND b.is_deleted=0 AND b.cost>0)
 SELECT wallet, fx, pos FROM (
 SELECT wallet,fx,pos,ROW_NUMBER() OVER(PARTITION BY wallet,fx ORDER BY pos) AS priority_no
 FROM ranked WHERE cost>0) eligible WHERE priority_no=1"""
KEEP = """SELECT a.wallet, COUNT(CASE WHEN a.state=7 AND a.kind=6 THEN 1 END),
 COUNT(DISTINCT CASE WHEN a.kind=6 AND a.state=7 AND a.peer IS NOT NULL AND a.peer<>'' THEN a.peer END)
 FROM owners a LEFT JOIN book b ON a.wallet=b.wallet WHERE b.is_deleted=0 GROUP BY a.wallet"""
KEEP_Q = (
    "给每个未删除账户显示成功转出交易笔数和转给过多少不同账号，没转过也显示0。流水也排除已删记录。"
)
BOTH = """SELECT a.channel AS outgoing,b.channel AS incoming,b.fx AS event_unit,SUM(b.amt)
 FROM book b JOIN owners a ON b.wallet=a.wallet WHERE b.state=7 AND b.kind=6 AND a.is_deleted=0 AND b.is_deleted=0
 GROUP BY outgoing,incoming,event_unit ORDER BY outgoing,incoming,event_unit"""
BOTH_Q = "成功的转账支出流水，付款人按本方账号，收款人按对方账号。双方账户都匹配，流水和双方账户都排除已删除项。按付款账户开户渠道、收款账户开户渠道和交易币种汇总本金。"
EXCLUDED = """SELECT b.fx,COUNT(DISTINCT a.wallet),COUNT(b.seq) FROM owners a
 JOIN book b ON a.wallet=b.wallet WHERE a.is_deleted=0 AND b.is_deleted=0 AND b.state<>8
 GROUP BY b.fx HAVING COUNT(b.seq)>0 AND b.state<>8 AND a.wallet NOT IN
 (SELECT f.wallet FROM book f WHERE f.is_deleted=0 AND f.state=8)"""
EXCLUDED_Q = "哪些账户从未失败过？任意币种失败过都排除，账户和交易都要忽略已删除记录。按交易币种列所有状态的总笔数。"


@pytest.mark.parametrize(
    "sql,question,expected",
    [
        (FRACTION, FRACTION_Q, [("C", 4, 0.5), ("D", 1, 0)]),
        (FRACTION.replace("DECIMAL(10, 4)", "REAL"), FRACTION_Q, [("C", 4, 0.5), ("D", 1, 0)]),
        (NEIGHBOR, NEIGHBOR_Q, [(3, 10, 35)]),
        (NEIGHBOR.replace("b.amt", "b.cost"), NEIGHBOR_Q.replace("本金", "手续费"), [(2, 0, 2)]),
        (TWICE, ORDINAL_Q, [(1, "C", 2)]),
        (KEEP, KEEP_Q, [(1, 3, 2), (2, 1, 1), (3, 0, 0)]),
        (BOTH, BOTH_Q, [("app", "app", "C", 20), ("app", "web", "C", 45)]),
        (EXCLUDED, EXCLUDED_Q, [("C", 1, 3), ("D", 1, 1)]),
    ],
)
def test_role_and_boundary_repairs(db, schema, sql, question, expected):
    # 多个成功状态和账号时，首笔有正金额也不能视为相邻增长。
    candidate, notes = repair_transaction(sql, question, "sqlite", schema)
    assert notes
    assert sorted(db.execute(candidate)) == expected
    assert repair_transaction(candidate, question, "sqlite", schema) == (candidate, [])


@pytest.mark.parametrize(
    "sql,question",
    [
        (FRACTION, FRACTION_Q + "返回百分数。"),
        (FRACTION.replace("cost>0", "cost>8"), FRACTION_Q),
        (FRACTION.replace("cost>0", "amt>0"), FRACTION_Q),
        (NEIGHBOR.replace("b.amt,1,0", "b.amt,2,0"), NEIGHBOR_Q),
        (NEIGHBOR.replace("b.amt,1,0", "b.amt,1,10"), NEIGHBOR_Q),
        (NEIGHBOR.replace("b.at_time,b.seq", "b.at_time DESC,b.seq"), NEIGHBOR_Q),
        (NEIGHBOR, NEIGHBOR_Q + "首笔默认填0。"),
        (TWICE.replace("priority_no=1", "priority_no=2"), ORDINAL_Q),
        (TWICE.replace("ORDER BY pos", "ORDER BY pos DESC"), ORDINAL_Q),
        (TWICE.replace("cost>0", "cost>5"), ORDINAL_Q),
        (KEEP.replace("LEFT JOIN", "JOIN"), KEEP_Q),
        (KEEP.replace("a.wallet=b.wallet", "a.wallet=b.peer"), KEEP_Q),
        (KEEP.replace("a.state=7", "a.state=8"), KEEP_Q),
        (KEEP, KEEP_Q.replace("没转过也显示0", "没转过不列出")),
        (BOTH.replace("b.state=7", "b.state=8"), BOTH_Q),
        (BOTH.replace("b.wallet=a.wallet", "b.peer=a.wallet"), BOTH_Q),
        (BOTH, BOTH_Q.replace("、收款账户开户渠道", "")),
        (BOTH, BOTH_Q.replace("按本方账号", "按对方账号")),
        (EXCLUDED.replace("f.state=8", "f.state=4"), EXCLUDED_Q),
        (EXCLUDED.replace("f.state=8", "f.state=8 AND f.fx=b.fx"), EXCLUDED_Q),
        (EXCLUDED, EXCLUDED_Q.replace("任意币种", "同一币种")),
    ],
)
def test_role_and_boundary_conflicts(schema, sql, question):
    assert repair_transaction(sql, question, "mysql", schema) == (sql, [])


def test_amount_and_status_conditions_are_not_interchangeable(schema, db):
    query = FRACTION.replace("cost>0", "state=7").replace("AND state=7", "")
    question = "取未删流水，按交易币种列全部状态的交易笔数和成功率。"
    candidate, notes = repair_transaction(query, question, "sqlite", schema)
    assert notes
    assert sorted(db.execute(candidate)) == [("C", 6, 4 / 6), ("D", 1, 1)]
    other = question.replace("成功率", "处理中占比")
    assert repair_transaction(query, other, "sqlite", schema) == (query, [])


def test_outer_rows_with_plain_non_null_key_count(schema, db):
    query = """SELECT a.wallet,COUNT(b.seq) FROM owners a LEFT JOIN book b ON a.wallet=b.wallet
             WHERE a.is_deleted=0 AND b.state=7 AND b.kind=6 AND b.is_deleted=0 GROUP BY a.wallet"""
    candidate, notes = repair_transaction(query, KEEP_Q, "sqlite", schema)
    assert notes and sorted(db.execute(candidate)) == [(1, 3), (2, 1), (3, 0)]
    unsafe = query.replace("COUNT(b.seq)", "COUNT(*)")
    assert repair_transaction(unsafe, KEEP_Q, "sqlite", schema) == (unsafe, [])
