"""使用独立的表名、枚举和内存数据覆盖整户判定、方向与角色约束。"""

from contextlib import closing
import sqlite3

import pytest

from core.sql.ledger_consistency import repair_ledger


@pytest.fixture
def schema():
    tables = {
        "wallets": dict(
            num="资金账号（唯一）",
            client="用户编号",
            risk="风险等级",
            channel="开户渠道",
            currency="币种",
            is_deleted="逻辑删除：0-未删 1-已删",
        ),
        "movements": dict(
            ref="平台交易单号（唯一）",
            num="资金账号",
            peer="对方账号",
            fx="交易币种",
            amount="本金",
            state="交易状态：5-初始化 7-成功 8-失败 9-处理中",
            kind="交易类型：2-充值 6-转账支出 9-转账收入",
            is_deleted="",
        ),
    }
    return {
        "tables": [dict(table_name=t) for t in tables],
        "columns": [
            dict(
                table_name=t,
                column_name=k,
                column_comment=v,
                column_type="INT",
                is_nullable=k == "peer",
            )
            for t, cols in tables.items()
            for k, v in cols.items()
        ],
    }


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("""
        CREATE TABLE wallets(num PRIMARY KEY, client, risk, channel, currency, is_deleted);
        INSERT INTO wallets VALUES
          (1,10,1,'app','C',0),(2,20,2,'app','C',0),(3,10,3,'app','C',0),
          (4,40,2,'app','C',0),(5,50,2,'app','C',1),(6,60,2,'web','C',0),
          (7,70,1,'web','C',0);
        CREATE TABLE movements(ref PRIMARY KEY, num, peer, fx, amount, state, kind,is_deleted);
        INSERT INTO movements VALUES
          (1,1,2,'D',100,7,6,0),(2,1,2,'D',100,7,6,0),(3,2,1,'D',80,7,9,0),
          (4,1,2,'C',20,8,6,0),(5,2,3,'D',15,7,6,0),(6,2,3,'C',33,7,9,0),
          (7,3,2,'C',15,5,6,0),(8,4,1,'C',35,7,6,1),(9,3,2,'D',10,9,6,0),
          (10,5,2,'C',15,7,6,0),(11,1,5,'C',15,7,6,0),(12,1,2,'C',25,7,2,0),
          (13,6,NULL,'C',7,7,6,0),(14,6,'','C',1,7,6,0),(15,6,2,'D',20,8,6,1),
          (16,2,10,'D',2,8,6,1),(17,2,33,'C',3,7,6,0);
        PRAGMA query_only=ON;
        """)
        yield conn


BUCKET_Q = "未删除的资金账号按开户渠道和账户币种分三组，发生过成功交易的、有交易但从未成功的、从未发生过交易的分别有多少账户？只用未删除流水。"
BUCKET = """SELECT w.channel,w.currency,
 COUNT(DISTINCT CASE WHEN m.state=7 THEN w.num END) good,
 COUNT(DISTINCT CASE WHEN m.state<>7 AND m.state<>5 THEN w.num END) bad,
 COUNT(DISTINCT CASE WHEN m.state IS NULL THEN w.num END) missing
 FROM wallets w LEFT JOIN movements m ON m.num=w.num
 WHERE w.is_deleted=0 GROUP BY w.channel,w.currency ORDER BY w.channel,w.currency"""
NEVER_Q = "仅统计有交易、没有失败过的账户。在任意币种失败过都排除整户。流水和账户均未删除，按开户渠道和交易币种列不同账号数、所有状态的流水笔数。"
NEVER = """SELECT w.channel,w.currency,COUNT(DISTINCT w.num),COUNT(m.ref)
 FROM wallets w JOIN movements m ON m.num=w.num
 WHERE w.is_deleted=0 AND m.is_deleted=0 AND m.state<>8 GROUP BY w.channel,w.currency
 HAVING COUNT(CASE WHEN m.state=8 THEN 1 END)=0"""
PAIR_Q = "按付款方风险等级、收款方风险等级、交易币种，汇总成功转出本金。本方和对方两端账户均需匹配，流水和账户都未删除。"
PAIR = """SELECT m.risk AS r1,w.risk AS r2,m.fx,SUM(m.amount)
 FROM movements m JOIN wallets w ON w.num=m.peer
 WHERE m.num=w.num AND w.is_deleted=0 AND m.is_deleted=0 AND m.kind=6 AND m.state=7
 GROUP BY m.risk,w.risk,m.fx ORDER BY m.risk,w.risk,m.fx"""
DUAL_Q = "核对成功转账，支出本方是付款，收入本方是收款，另一端看对方。双方账户都必须匹配。流水和账户均未删除，按付款方用户ID、收款方用户ID、交易币种汇总支出本金减收入本金，单边也保留。"
DUAL = """SELECT w.client AS sender,r.client AS recipient,m.fx,
 SUM(CASE WHEN m.kind=6 THEN m.amount ELSE 0 END)-SUM(CASE WHEN m.kind=9 THEN m.amount ELSE 0 END) AS net
 FROM movements m JOIN wallets w ON m.num=w.num
 JOIN wallets r ON m.peer=r.num
 WHERE m.state=7 AND m.kind IN(6,9) AND m.is_deleted=0 AND w.is_deleted=0 AND r.is_deleted=0
 GROUP BY w.client,r.client,m.fx"""
OUTER_Q = "每个未删账户报成功转账支出笔数和去重对方账号数。对方为NULL或空串不计人数，无转出的填零，流水要排除已删除项。"
OUTER = """SELECT w.num,COUNT(CASE WHEN m.kind=6 AND m.state=7 THEN m.ref END),
 COUNT(DISTINCT CASE WHEN m.kind=6 AND m.state=7 AND m.peer IS NOT NULL AND m.peer<>'' THEN m.peer END)
 FROM wallets w LEFT JOIN movements m ON m.num=w.num
 WHERE w.is_deleted=0 AND m.is_deleted=0 GROUP BY w.num"""


@pytest.mark.parametrize(
    "sql,question,expected",
    [
        (BUCKET, BUCKET_Q, [("app", "C", 2, 1, 1), ("web", "C", 1, 0, 1)]),
        (
            BUCKET.replace(
                "COUNT(DISTINCT CASE WHEN m.state IS NULL THEN w.num END) missing",
                "COUNT(m.ref) total",
            ).replace("WHERE w.is_deleted=0", "AND m.is_deleted=0"),
            BUCKET_Q,
            [("app", "C", 2, 1, 1), ("web", "C", 1, 0, 1)],
        ),
        (NEVER, NEVER_Q, [("app", "C", 2, 3), ("app", "D", 2, 3), ("web", "C", 1, 2)]),
        (
            NEVER.split("HAVING")[0],
            NEVER_Q,
            [("app", "C", 2, 3), ("app", "D", 2, 3), ("web", "C", 1, 2)],
        ),
        (PAIR, PAIR_Q, [(1, 2, "D", 200), (2, 3, "D", 15)]),
        (
            PAIR.replace("kind=6", "kind=9"),
            PAIR_Q.replace("转出", "转入"),
            [(1, 2, "D", 80), (3, 2, "C", 33)],
        ),
        (
            PAIR,
            PAIR_Q.replace("付款方风险等级、收款方", "收款方风险等级、付款方"),
            [(2, 1, "D", 200), (3, 2, "D", 15)],
        ),
        (DUAL, DUAL_Q, [(10, 20, "D", 120), (20, 10, "D", 15), (10, 20, "C", -33)]),
        (
            DUAL.replace("kind=6", "kind=X")
            .replace("kind=9", "kind=6")
            .replace("kind=X", "kind=9"),
            DUAL_Q.replace("支出本金减收入本金", "收入本金减支出本金"),
            [(10, 20, "D", -120), (20, 10, "D", -15), (10, 20, "C", 33)],
        ),
        (OUTER, OUTER_Q, [(1, 3, 2), (2, 2, 2), (3, 0, 0), (4, 0, 0), (6, 2, 0), (7, 0, 0)]),
    ],
)
def test_repaired_rows_and_idempotence(schema, db, sql, question, expected):
    adjusted = repair_ledger(sql, "mysql", question, schema)
    assert adjusted
    query, notes = adjusted
    assert notes
    assert sorted(db.execute(query)) == sorted(expected)
    assert not repair_ledger(query, "mysql", question, schema)


@pytest.mark.parametrize(
    "sql,question",
    [
        (BUCKET.replace("m.state<>5", "m.state<>9"), BUCKET_Q),
        (BUCKET.replace("m.num=w.num", "m.num=w.num AND m.fx=w.currency"), BUCKET_Q),
        (BUCKET.replace("m.num=w.num", "m.num=w.num AND w.risk=3"), BUCKET_Q),
        (NEVER.replace("END)=0", "END)=1"), NEVER_Q),
        (NEVER.replace("m.state<>8", "m.state<>7"), NEVER_Q),
        (NEVER.replace("m.state<>8", "m.state<>8 AND m.kind=6"), NEVER_Q),
        (NEVER.replace("m.state<>8", "m.state<>8 OR w.risk=2"), NEVER_Q),
        (PAIR.replace("m.state=7", "m.state=8"), PAIR_Q),
        (PAIR.replace("m.state=7", "m.state=7 AND w.channel='app'"), PAIR_Q),
        (PAIR.replace("m.num=w.num", "m.amount=w.num"), PAIR_Q),
        (PAIR.replace("m.num=w.num", "m.num=w.num AND m.amount>100"), PAIR_Q),
        (DUAL.replace("m.state=7", "m.state=7 AND w.client=r.client AND w.channel='app'"), DUAL_Q),
        (DUAL.replace("m.fx,", "w.risk,"), DUAL_Q),
        (DUAL.replace("m.kind=9", "m.kind=9 AND m.amount>0"), DUAL_Q),
        (DUAL + " LIMIT 2", DUAL_Q),
        (DUAL + "; SELECT 1", DUAL_Q),
        (DUAL + " -- a", DUAL_Q),
        (DUAL.replace("movements", "other.movements"), DUAL_Q),
        (OUTER.replace("w.is_deleted=0", "w.is_deleted=1"), OUTER_Q),
    ],
)
def test_leave_unverified_filters_untouched(schema, sql, question):
    assert repair_ledger(sql, "mysql", question, schema) is None


@pytest.mark.parametrize(
    "change", ["ambiguous", "incompatible", "deleted", "scope", "unique", "cross", "dup", "missing"]
)
def test_require_metadata(schema, change):
    columns = schema["columns"]

    def get(table, column):
        return next(c for c in columns if c["table_name"] == table and c["column_name"] == column)

    if change == "ambiguous":
        get("movements", "kind")["column_comment"] += " 8-转账收入"
    elif change == "incompatible":
        get("movements", "peer")["column_type"] = "CHAR"
    elif change == "deleted":
        get("wallets", "is_deleted")["column_comment"] = "0-已删 1-未删"
    elif change == "scope":
        columns.append(dict(get("wallets", "client"), column_name="tenant_id"))
    elif change == "unique":
        get("wallets", "num")["column_comment"] = "资金账号"
    elif change == "cross":
        get("movements", "num")["database_name"] = "B"
        get("wallets", "num")["database_name"] = "A"
    elif change == "dup":
        columns.append(dict(get("wallets", "client")))
    else:
        columns.remove(get("movements", "amount"))
    assert repair_ledger(DUAL, "mysql", DUAL_Q, schema) is None


@pytest.mark.parametrize("owner_qualifier", [True, False])
def test_count_scope_shared_by_distinct_recipients(schema, db, owner_qualifier):
    expr = "COUNT(CASE WHEN m.kind=6 AND m.state=7 THEN 1 END),COUNT(DISTINCT CASE WHEN m.peer IS NOT NULL AND m.peer<>'' THEN m.peer END)"
    if owner_qualifier:
        expr = expr.replace("m.", "w.")
    sql = f"SELECT w.num,{expr} FROM wallets w LEFT JOIN movements m ON m.num=w.num AND m.is_deleted=0 WHERE w.is_deleted=0 GROUP BY w.num"
    query, _ = repair_ledger(sql, "mysql", OUTER_Q, schema)
    assert sorted(db.execute(query)) == [
        (1, 3, 2),
        (2, 2, 2),
        (3, 0, 0),
        (4, 0, 0),
        (6, 2, 0),
        (7, 0, 0),
    ]
    assert not repair_ledger(query, "mysql", OUTER_Q, schema)


def test_duplicate_payer_cases_do_not_turn_payment_into_self_transfer(schema, db):
    field = "CASE WHEN m.kind=6 THEN w.client ELSE r.client END"
    sql = (
        DUAL.replace(
            "w.client AS sender,r.client AS recipient,m.fx,",
            f"{field} AS sender,{field} AS recipient,w.currency AS unit,",
        )
        .replace("JOIN wallets r", "LEFT JOIN wallets r")
        .replace("GROUP BY w.client,r.client,m.fx", "GROUP BY sender,recipient,unit")
    )
    query, _ = repair_ledger(sql, "mysql", DUAL_Q, schema)
    assert sorted(db.execute(query)) == [(10, 20, "C", -33), (10, 20, "D", 120), (20, 10, "D", 15)]
    assert not repair_ledger(query, "mysql", DUAL_Q, schema)


def test_missing_qualifier_must_name_the_requested_attribute(schema, db):
    sql = (
        PAIR.replace("JOIN wallets w", "JOIN wallets h ON h.num=m.num JOIN wallets w")
        .replace("m.num=w.num AND ", "")
        .replace("w.risk", "unknown_owner.risk")
    )
    query, _ = repair_ledger(sql, "mysql", PAIR_Q, schema)
    assert sorted(db.execute(query)) == [(1, 2, "D", 200), (2, 3, "D", 15)]
    assert not repair_ledger(
        sql.replace("unknown_owner.risk", "unknown_owner.channel"), "mysql", PAIR_Q, schema
    )


@pytest.mark.parametrize(
    "condition", ["w.client=r.client", "w.num=r.num", "w.risk<>r.risk", "m.fx=w.currency"]
)
def test_explicit_party_comparisons_are_preserved(schema, condition):
    sql = DUAL.replace("WHERE", "WHERE " + condition + " AND")
    assert not repair_ledger(sql, "mysql", DUAL_Q, schema)


def test_all_counterparties_not_limited_to_successful_outgoing(schema, db):
    question = (
        "对每个未删除账户，统计成功转出笔数。另外按全部未删除流水统计去重对方账号数，"
        "不限交易类型和状态，空串或NULL不计，缺失填零。"
    )
    sql = """SELECT w.num, COUNT(CASE WHEN m.kind=6 AND m.state=7 THEN 1 END),
        COUNT(DISTINCT CASE WHEN m.peer IS NOT NULL AND m.peer<>'' THEN m.peer END)
        FROM wallets w LEFT JOIN movements m ON w.num=m.num AND m.is_deleted=0
        WHERE w.is_deleted=0 GROUP BY w.num"""
    # 2 收过 1 的款，3 只有未成功流水；去重口径均应包含对应对方。
    rows = sorted(db.execute(sql))
    assert (2, 2, 3) in rows and (3, 0, 1) in rows
    assert not repair_ledger(sql, "mysql", question, schema)


@pytest.mark.parametrize("first,second", [("receiver", "payer"), ("side_a", "side_b")])
def test_complementary_receiver_first_projection_preserves_values_and_aliases(
    schema, db, first, second
):
    sql = DUAL.replace(
        "w.client AS sender,r.client AS recipient",
        f"CASE WHEN m.kind=6 THEN r.client ELSE w.client END AS {first},"
        f"CASE WHEN m.kind=6 THEN w.client ELSE r.client END AS {second}",
    ).replace("GROUP BY w.client,r.client,m.fx", f"GROUP BY {first},{second},fx")
    cursor = db.execute(sql)
    assert [d[0] for d in cursor.description][:2] == [first, second]
    assert sorted(cursor) == [(10, 20, "D", 15), (20, 10, "C", -33), (20, 10, "D", 120)]
    assert not repair_ledger(sql, "mysql", DUAL_Q + "列序不限。", schema)


def test_role_labels_are_not_reassigned_to_the_other_party(schema):
    sql = DUAL.replace(" AS sender", " AS receiver_id").replace(" AS recipient", " AS payer_id")
    assert not repair_ledger(sql, "mysql", DUAL_Q, schema)
