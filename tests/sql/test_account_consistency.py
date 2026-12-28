"""用不同的列名、枚举和值执行候选；不读取现成题库或模型输出。"""

import sqlite3
from contextlib import closing

import pytest

from core.sql.account_consistency import repair_account


@pytest.fixture
def data():
    tables = {
        "wallet": {
            "key_id": ("VARCHAR", "资金账号（唯一）"),
            "holder": ("VARCHAR", "用户ID"),
            "kind": ("INT", "账户类型：7-企业账户 5-子账户 2-个人账户"),
            "iso": ("VARCHAR", "币种：CNY人民币 USD美元"),
            "risk": ("INT", "风控等级"),
            "fund": ("DECIMAL", "可用余额"),
            "is_deleted": ("INT", "删除标记：0-未删 1-已删"),
        },
        "blocked": {
            "id": ("INT", ""),
            "obj": ("VARCHAR", "拉黑对象"),
            "category": ("INT", "名单类型：4-用户 8-账号 9-IP"),
            "scene": ("VARCHAR", "限制场景"),
            "severity": ("INT", "风险等级：4-提醒 5-拦截 8-封禁"),
            "is_deleted": ("INT", ""),
        },
        "daily": {
            "id": ("INT", ""),
            "day_key": ("DATE", ""),
            "cnt": ("INT", ""),
        },
    }
    schema = {
        "tables": [{"table_name": n} for n in tables],
        "columns": [
            dict(
                table_name=n,
                column_name=k,
                column_type=t,
                column_comment=comment,
                is_primary_key=k == "id",
                is_nullable=False,
            )
            for n, cols in tables.items()
            for k, (t, comment) in cols.items()
        ],
    }
    with closing(sqlite3.connect(":memory:")) as db:
        for name, cols in tables.items():
            db.execute(
                f"CREATE TABLE {name}(" + ",".join(f"{k} {t}" for k, (t, _) in cols.items()) + ")"
            )
        db.executescript("""
        INSERT INTO wallet VALUES
          ('a','p',7,'USD',1,15,0),('b','q',2,'USD',1,25,0),('c','r',2,'USD',1,30,0),
          ('d','x',5,'USD',1,70,1),('e','p',7,'CNY',3,98,0),('f','y',5,'CNY',1,90,0),
          ('g','p',2,'USD',1,23,1),('h','u',2,'CNY',3,15,1);
        INSERT INTO blocked VALUES
          (1,'p',4,'one',5,0),(2,'q',4,'one',4,0),(3,'r',4,'two',8,0),(4,'p',4,'two',4,0),
          (5,'a',8,'one',8,1),(6,'b',8,'three',4,0),(7,'f',8,'three',4,0),(8,'x',4,'one',4,0),
          (9,'z',4,'two',5,0),(10,'u',4,'one',4,1),(11,'p',4,'two',5,0);
        INSERT INTO daily VALUES (1,'2026-01-01',7),(2,'2026-01-04',3),(3,'2026-01-04',2);
        PRAGMA query_only=ON;
        """)
        yield schema, db


def corrected(data, question, sql):
    schema, db = data
    fixed, notes = repair_account(sql, question, "mysql", schema)
    assert notes and fixed != sql
    assert repair_account(fixed, question, "mysql", schema) == (fixed, [])
    return sorted(db.execute(fixed).fetchall())


COMPARE = "给我单行，依次是两组平均值和前者减后者的差。"
DIFF = "SELECT AVG(CASE WHEN kind=7 THEN fund END)-AVG(CASE WHEN kind=5 THEN fund END) FROM wallet WHERE is_deleted=0"
DAILY = "每日显示截至当天的累积人数和订单笔数。"
RUNNING = """SELECT a.day_key,COUNT(DISTINCT a.id),SUM(b.cnt) FROM daily a
 LEFT JOIN (SELECT id,cnt FROM daily) b ON a.id=b.id GROUP BY a.day_key"""
TYPES = "按币种看哪些组开立过企业账户却没开立过子账户。给出全部未删除账户的总数。"
TYPE_SQL = """SELECT a.iso, COUNT(*) FROM wallet a
 WHERE a.kind=7 OR a.kind=2 AND a.kind<>5 AND a.is_deleted=0 GROUP BY a.iso"""
SCENE = "黑名单里，哪些限制场景没有出现过风险等级为8的记录？列记录数和最低等级，排除已删除记录。"
QUALIFY = """SELECT b.scene, COUNT(*), MIN(b.severity) FROM blocked b
 WHERE b.severity<>8 GROUP BY b.scene HAVING SUM(CASE WHEN b.severity=8 THEN 1 ELSE 0 END)=0"""
PEER = "非个人账户显示风险等级、币种，风险等级和币种都一样的个人账户有多少？没找到也要显示，双方均排除已删。"
PEER_SQL = """SELECT a.key_id, a.risk, a.iso, COUNT(CASE WHEN a.kind=2 THEN 1 END) AS peers
 FROM wallet a WHERE a.kind<>2 AND a.is_deleted=0 GROUP BY a.key_id,a.risk,a.iso"""
EXCLUDE = "用户黑名单里有未删除美元账户余额大于20的就排除，没开过户也要保留。忽略已删除的名单。"
ANTI = """SELECT b.obj,b.scene FROM blocked b LEFT JOIN wallet a ON b.obj=a.holder AND b.category=4
 WHERE b.is_deleted=0 AND a.holder IS NULL OR a.fund>20 GROUP BY b.obj,b.scene
 HAVING SUM(CASE WHEN a.holder IS NOT NULL AND a.fund>20 THEN 1 ELSE 0 END)=0"""
BOTH = "用户类黑名单命中持有人，或者资金账号命中对象类型编码为8的名单。两表都排除已删，给资金账号、用户ID，去重。"
UNION = """SELECT w.key_id,b.holder FROM wallet w JOIN blocked b ON w.holder=b.obj
 WHERE w.is_deleted=0 AND b.is_deleted=0 AND b.category=4 UNION ALL
 SELECT w.key_id,NULL FROM wallet w JOIN blocked b ON w.key_id=b.obj
 WHERE w.is_deleted=0 AND b.is_deleted=0 AND b.category=8"""
EITHER = """SELECT w.key_id,w.holder FROM wallet w
 WHERE EXISTS (SELECT 1 FROM blocked b WHERE b.obj=w.holder AND b.category=4 AND b.is_deleted=0)
 OR EXISTS (SELECT 1 FROM blocked c WHERE w.key_id=c.obj AND c.category=8 AND c.is_deleted=0)
 AND w.is_deleted=0"""


def test_aggregate_projection(data):
    expected = [(56.5, 90, -33.5)]
    assert corrected(data, COMPARE, DIFF) == expected
    left = "SELECT AVG(fund) FROM wallet WHERE kind=7 AND is_deleted=0"
    right = left.replace("kind=7", "kind=5")
    union = f"{left} UNION ALL {right} UNION ALL SELECT ({left})-({right})"
    assert corrected(data, COMPARE, union) == expected
    assert corrected(data, COMPARE, union.replace("kind=5", "kind=6")) == [(56.5, None, None)]


def test_running_projection_and_symmetric_join(data):
    assert corrected(data, DAILY, RUNNING) == [("2026-01-01", 1, 7), ("2026-01-04", 3, 12)]


def test_intersection_requires_all_rows(data):
    assert corrected(data, TYPES, TYPE_SQL) == [("USD", 3)]
    assert corrected(data, SCENE, QUALIFY) == [("one", 3, 4), ("three", 2, 4)]


def test_peer_count(data):
    assert corrected(data, PEER, PEER_SQL) == [
        ("a", 1, "USD", 2),
        ("e", 3, "CNY", 0),
        ("f", 1, "CNY", 0),
    ]


def test_owner_anti_condition(data):
    assert corrected(data, EXCLUDE, ANTI) == [
        ("p", "one"),
        ("p", "two"),
        ("p", "two"),
        ("x", "one"),
        ("z", "two"),
    ]


@pytest.mark.parametrize("sql", [UNION, EITHER])
def test_owner_from_both_memberships(data, sql):
    assert corrected(data, BOTH, sql) == [
        ("a", "p"),
        ("b", "q"),
        ("c", "r"),
        ("e", "p"),
        ("f", "y"),
    ]


@pytest.mark.parametrize(
    "question,sql",
    [
        (COMPARE, DIFF + " GROUP BY kind"),
        (COMPARE, DIFF.replace("AVG", "MAX")),
        (DAILY, RUNNING.replace("a.id=b.id", "a.day_key=b.day_key")),
        (DAILY, RUNNING.replace("DISTINCT a.id", "DISTINCT b.cnt")),
        (DAILY, RUNNING.replace("cnt FROM daily", "cnt FROM daily WHERE cnt>3")),
        (TYPES, TYPE_SQL.replace("kind=7", "kind=86")),
        (TYPES, TYPE_SQL.replace("OR a.kind", "OR a.risk")),
        (TYPES, TYPE_SQL + " HAVING COUNT(*) > 4"),
        (SCENE, QUALIFY.replace("severity=8", "severity=5")),
        (SCENE, QUALIFY.replace("b.severity<>8", "b.severity<>8 AND b.category=4")),
        (PEER, PEER_SQL.replace("a.kind<>2", "a.kind<>5")),
        (PEER, PEER_SQL.replace("a.kind=2", "a.kind=7")),
        (EXCLUDE, ANTI.replace("a.fund>20", "a.fund>50")),
        (EXCLUDE, ANTI.replace("b.category=4", "b.category=8")),
        (EXCLUDE, ANTI + " AND COUNT(*) > 5"),
        (BOTH, UNION.replace("category=8", "category=9")),
        (BOTH, UNION.replace("w.key_id=b.obj", "w.holder=b.obj")),
        (BOTH, EITHER.replace("c.is_deleted=0", "c.is_deleted=1")),
        (BOTH, EITHER.replace(" OR EXISTS", " AND EXISTS")),
        (BOTH, UNION + "; DELETE FROM wallet"),
        (TYPES, TYPE_SQL.replace("wallet", "other.wallet")),
        (SCENE, QUALIFY + " /*hint*/"),
        (SCENE, QUALIFY + " LIMIT 1"),
    ],
)
def test_skip_ambiguous_or_unsafe_candidates(data, question, sql):
    assert repair_account(sql, question, "mysql", data[0]) == (sql, [])


@pytest.mark.parametrize("change", ["scope", "reversed", "partial", "incompatible", "uncertain"])
def test_catalog_evidence_required(data, change):
    schema, _ = data
    if change == "scope":
        schema["columns"].append(dict(table_name="wallet", column_name="tenant_id"))
    elif change == "reversed":
        schema["columns"][6]["column_comment"] = "删除标记：0-已删 1-未删"
    elif change == "partial":
        schema["columns"][1]["column_comment"] = ""
    elif change == "incompatible":
        schema["tables"][0]["database_id"] = "a"
        schema["tables"][1]["database_id"] = "b"
    else:
        schema["columns"][0]["column_comment"] = "资金账号"
    assert repair_account(UNION, BOTH, "mysql", schema) == (UNION, [])


def test_inverted_group_indicator(data):
    sql = """SELECT b.scene, COUNT(*), MIN(b.severity) FROM blocked b GROUP BY b.scene
             HAVING SUM(CASE WHEN b.severity=8 THEN 0 ELSE 1 END)=0 AND COUNT(*)>0"""
    assert corrected(data, SCENE, sql) == [("one", 3, 4), ("three", 2, 4)]


def test_compatible_count_keeps_existing_sql(data):
    sql = """SELECT b.scene, COUNT(*), MIN(b.severity) FROM blocked b
             WHERE b.is_deleted=0 GROUP BY b.scene
             HAVING COUNT(CASE WHEN b.severity=8 THEN 1 END)=0"""
    assert repair_account(sql, SCENE, "mysql", data[0]) == (sql, [])


@pytest.mark.parametrize(
    "expr",
    [
        EITHER.replace("category=8", "category=4"),
        EITHER.replace("w.holder", "w.key_id"),
        EITHER.replace("OR EXISTS", "OR w.fund>0 OR EXISTS"),
        UNION.replace("category=4", "category=8"),
        UNION.replace("b.holder", "b.obj"),
        UNION.replace("b.holder", "NULL"),
    ],
)
def test_both_roles_need_independent_evidence(data, expr):
    assert repair_account(expr, BOTH, "mysql", data[0]) == (expr, [])


def test_preserve_repeated_blacklist_rows(data):
    schema, _ = data
    assert corrected(data, EXCLUDE, ANTI).count(("p", "two")) == 2
    assert repair_account(ANTI, EXCLUDE + "名单行去重。", "mysql", schema) == (ANTI, [])
