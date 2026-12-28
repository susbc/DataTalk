"""主体金额和明细全称判断使用独立合成库，覆盖重复、空值与未匹配。"""

import sqlite3
from contextlib import closing

import pytest

from core.sql.column_binding import validate_column_bindings
from core.sql.grain_repair import repair_grain
from core.sql.validator import validate_query_scope


ONCE = "按城市汇总有通过记录的会员余额。每个会员的余额只能计入一次，不同会员的余额相同也都要算。"
ALL = "哪些会员只有通过记录，从未出现其他状态？没有记录的不算。输出会员编号、城市和记录数。"
SUM_SQL = (
    "SELECT m.city, SUM(m.balance) AS total "
    "FROM members m JOIN visits v ON m.code = v.member_code "
    "WHERE v.state = 2 AND m.active = 1 AND v.live = 1 GROUP BY m.city ORDER BY m.city"
)
ALL_SQL = (
    "SELECT m.code, m.city, COUNT(v.seq) AS n "
    "FROM members m INNER JOIN visits v ON m.code = v.member_code "
    "WHERE m.active = 1 AND v.live = 1 AND v.state = 2 "
    "GROUP BY m.code, m.city HAVING COUNT(CASE WHEN v.state <> 2 THEN 1 END) = 0"
)


def schema(**evidence):
    fields = {
        "members": ["code", "city", "balance", "active"],
        "visits": ["member_code", "seq", "state", "live"],
    }
    columns = [
        dict(table_name=t, column_name=c, is_primary_key=(c == "seq"))
        for t, names in fields.items()
        for c in names
    ]
    columns[0].update(evidence)
    return {"columns": columns}


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("""
            CREATE TABLE members(code TEXT UNIQUE, city TEXT, balance INT, active INT);
            CREATE TABLE visits(member_code TEXT, seq INT PRIMARY KEY, state INT, live INT);
            INSERT INTO members VALUES
              ('A','X',100,1),('B','X',100,1),('C','X',30,1),('D','Y',70,1),
              ('E','Y',10,1),('F','Z',10,1),('G','Z',10,0),('H','Z',10,1);
            INSERT INTO visits VALUES
              ('A',1,2,1),('A',2,2,1),('B',3,2,1),('B',4,1,0),('C',5,2,1),('C',6,1,1),
              ('D',7,2,1),('D',8,NULL,1),('E',9,NULL,1),('G',10,2,1),('H',11,2,0);
        """)
        yield conn


@pytest.mark.parametrize("dialect", ["mysql", "sqlite"])
@pytest.mark.parametrize(
    "key", [{"is_unique": True}, {"is_primary_key": True}, {"column_comment": "会员编号（唯一）"}]
)
def test_each_parent_contributes_once_not_each_distinct_value(db, key, dialect):
    catalog = schema(**key)
    candidate, notes = repair_grain(SUM_SQL, dialect, catalog, ONCE)
    assert notes and "EXISTS" in candidate and "DISTINCT" not in candidate
    assert validate_query_scope(candidate, ["members", "visits"], [], dialect=dialect)["valid"]
    assert not validate_column_bindings(candidate, catalog, dialect)
    assert db.execute(SUM_SQL).fetchall() == [("X", 330), ("Y", 70)]
    assert db.execute(candidate).fetchall() == [("X", 230), ("Y", 70)]
    assert repair_grain(candidate, dialect, catalog, ONCE) is None


def test_global_sum_keeps_the_only_remaining_predicate_inside_exists(db):
    sql = (
        "SELECT SUM(m.balance) FROM members m JOIN visits v ON v.member_code=m.code WHERE v.state=2"
    )
    request = "汇总有通过记录的会员余额，每位会员只计算一次。"
    candidate, _ = repair_grain(sql, "sqlite", schema(is_unique=True), request)
    assert db.execute(candidate).fetchone() == (320,)


@pytest.mark.parametrize("separator", ["。", "，", "；"])
def test_value_equality_and_next_clause_are_not_an_amount_dedup_request(separator):
    request = ONCE.rstrip("。") + separator + "只列出有记录的城市。"
    catalog = schema(column_comment="会员编号（唯一）")
    candidate, _ = repair_grain(SUM_SQL, "mysql", catalog, request)
    assert "EXISTS" in candidate and "SUM(DISTINCT" not in candidate
    assert repair_grain(SUM_SQL, "mysql", catalog, ONCE + "相同金额只计一次。") is None


@pytest.mark.parametrize("dialect", ["mysql", "sqlite"])
@pytest.mark.parametrize("count", ["COUNT(v.seq)", "COUNT(*)"])
def test_universal_condition_excludes_mixed_missing_and_null_details(db, dialect, count):
    catalog = schema(column_comment="会员编号(唯一)")
    original = ALL_SQL.replace("COUNT(v.seq)", count)
    candidate, notes = repair_grain(original, dialect, catalog, ALL)
    assert notes and "v.state" not in candidate.partition("HAVING")[0]
    assert not validate_column_bindings(candidate, catalog, dialect)
    assert sorted(row[0] for row in db.execute(original)) == ["A", "B", "C", "D"]
    assert sorted(db.execute(candidate).fetchall()) == [("A", "X", 2), ("B", "X", 1)]
    assert repair_grain(candidate, dialect, catalog, ALL) is None


@pytest.mark.parametrize(
    "sql, question",
    [
        (SUM_SQL, "按城市汇总有通过记录的会员余额"),
        (SUM_SQL, ONCE + "每笔到访都计入总额"),
        (SUM_SQL, ONCE + "相同余额只算一次"),
        (SUM_SQL, "已有 SQL：" + ONCE),
        (SUM_SQL.replace("SUM(m.balance)", "SUM(DISTINCT m.balance)"), ONCE),
        (SUM_SQL.replace("SUM(m.balance)", "SUM(v.seq)"), ONCE),
        (SUM_SQL.replace("m.city", "v.state"), ONCE),
        (SUM_SQL.replace("ORDER BY m.city", "ORDER BY v.state"), ONCE),
        (SUM_SQL.replace("v.live = 1", "v.live = 1 OR v.state IS NULL"), ONCE),
        (
            SUM_SQL.replace(
                "m.code = v.member_code", "m.code = v.member_code AND v.live = m.active"
            ),
            ONCE,
        ),
        (SUM_SQL.replace("JOIN", "LEFT JOIN"), ONCE),
        (SUM_SQL.replace("WHERE", "JOIN extra e ON m.code=e.code WHERE"), ONCE),
        (SUM_SQL.replace("visits v", "(SELECT * FROM visits) v"), ONCE),
        (SUM_SQL + " /* retain */", ONCE),
        (SUM_SQL.replace("m.balance", "m.`balance`"), ONCE),
        (ALL_SQL, "哪些会员至少有一次通过记录？"),
        (ALL_SQL, ALL + "没有记录也要列出。"),
        (ALL_SQL, ALL + "忽略空值。"),
        (ALL_SQL.replace("<> 2", "<> 3"), ALL),
        (ALL_SQL.replace("<> 2", "= 2"), ALL),
        (ALL_SQL.replace("v.state <>", "v.live <>"), ALL),
        (ALL_SQL.replace("THEN 1 END", "THEN 1 ELSE 0 END"), ALL),
        (ALL_SQL.replace("COUNT(v.seq)", "COUNT(v.state)"), ALL),
        (ALL_SQL.replace("GROUP BY m.code, m.city", "GROUP BY m.city"), ALL),
        (ALL_SQL.replace("INNER JOIN", "LEFT JOIN"), ALL),
        (ALL_SQL.replace("GROUP BY", "AND v.state=2 GROUP BY"), ALL),
        (ALL_SQL + " AND COUNT(*) > 2", ALL),
    ],
)
def test_skip_ambiguous_requirements_or_unsupported_shapes(sql, question):
    assert repair_grain(sql, "mysql", schema(is_unique=True), question) is None


@pytest.mark.parametrize("sql, question", [(SUM_SQL, ONCE), (ALL_SQL, ALL)])
def test_reject_missing_or_composite_key_evidence(sql, question):
    assert repair_grain(sql, "mysql", schema(), question) is None
    assert repair_grain(sql, "mysql", schema(column_comment="某对象唯一ID"), question) is None
    assert repair_grain(sql, "hive", schema(is_unique=True), question) is None
    catalog = schema(is_primary_key=True)
    catalog["columns"][1]["is_primary_key"] = True
    assert repair_grain(sql, "mysql", catalog, question) is None
