"""用其他业务对象检验类型、外连接和比率修复的边界。"""

from contextlib import closing
import sqlite3

import pytest

from core.sql.generator import SQLGenerator
from core.sql.output_repair import repair_output
from core.sql.ratio_repair import repair_ratio

NOTE = "分别列出未删除团队中两类服务命中的不同成员数。服务表只考虑未删除记录，未命中填0。"
ANTI = "只返回没有匹配到已完成服务的团队成员。"
FLAG = "按是否停用分两类，停用记为1，其余记为0。"
RATE = "单笔手续费占本金的比例按小数返回，要求成功、持有人同币种、本金为正、双方未删除。"
SQL = """SELECT m.team, COUNT(DISTINCT CASE WHEN s.kind=1 THEN m.id END),
COUNT(DISTINCT CASE WHEN s.kind=2 THEN m.id END)
FROM members m LEFT JOIN service s ON (m.id=s.owner OR m.id=s.referrer)
WHERE m.is_deleted=0 GROUP BY m.team"""
NEGATIVE = """SELECT m.id FROM members m LEFT JOIN service s ON m.id=s.owner
WHERE m.is_deleted=0 AND s.state=3 AND s.is_deleted=0 AND s.id IS NULL"""
METRIC = """SELECT s.id, s.fee / s.amount AS ratio FROM service s
JOIN members m ON s.owner=m.id WHERE s.amount>0 AND s.fee/s.amount>=0.005
ORDER BY ratio DESC"""
CASE = "CASE WHEN state='0' THEN '1' ELSE '0' END"
MARK = f"SELECT {CASE} AS f, COUNT(*) FROM service GROUP BY {CASE}"


@pytest.fixture()
def catalog():
    tables = {
        "members": "id team is_deleted",
        "service": "id owner referrer state kind fee amount is_deleted",
    }
    return {
        "tables": [dict(table_name=t) for t in tables],
        "columns": [
            dict(
                table_name=t,
                column_name=c,
                column_type="INT",
                is_nullable=False,
                is_primary_key=c == "id",
            )
            for t, cols in tables.items()
            for c in cols.split()
        ],
    }


@pytest.fixture()
def conn():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
        CREATE TABLE members(id INT, team TEXT, is_deleted INT);
        INSERT INTO members VALUES(1,'a',0),(2,'a',0),(3,'b',0),(4,'c',1);
        CREATE TABLE service(id INT,owner INT,referrer INT,state TEXT,kind INT,fee INT,amount INT,is_deleted INT);
        INSERT INTO service VALUES(8,1,1,'3',1,2,400,0),(9,1,1,'3',1,1,500,0),
        (10,2,1,'3',2,0,500,1),(11,2,2,'0',1,0,0,0);
        """)
        yield db


@pytest.mark.parametrize("sql", [SQL, SQL.replace("GROUP BY", "AND s.is_deleted=0 GROUP BY")])
def test_zero_hit_groups_and_compound_join_survive(sql, catalog, conn):
    fixed, notes = repair_output(sql, "sqlite", catalog, NOTE)
    assert notes and not repair_output(fixed, "sqlite", catalog, NOTE)
    assert sorted(conn.execute(fixed)) == [("a", 2, 0), ("b", 0, 0)]


def test_only_matching_predicates_move_to_on(catalog, conn):
    assert list(conn.execute(NEGATIVE)) == []
    fixed, _ = repair_output(NEGATIVE, "sqlite", catalog, ANTI)
    assert sorted(conn.execute(fixed)) == [(2,), (3,)]
    assert repair_output(fixed, "sqlite", catalog, ANTI) is None
    next(
        c for c in catalog["columns"] if c["table_name"] == "service" and c["column_name"] == "id"
    )["is_nullable"] = True
    assert repair_output(NEGATIVE, "sqlite", catalog, ANTI) is None


@pytest.mark.parametrize(
    "sql",
    [
        NEGATIVE.replace("s.state=3", "(s.state=3 OR s.kind=1)"),
        NEGATIVE.replace("s.state=3", "s.kind=m.id"),
        NEGATIVE.replace(" AND s.id IS NULL", ""),
        NEGATIVE.replace("LEFT JOIN", "JOIN"),
        NEGATIVE + "; SELECT 1",
        NEGATIVE + " /* keep */",
        NEGATIVE.replace("SELECT m.id", "SELECT s.state"),
    ],
)
def test_never_peel_or_guess_missing_predicates(catalog, sql):
    assert repair_output(sql, "sqlite", catalog, ANTI) is None


def test_numeric_literals_are_not_applied_to_conditions(catalog, conn):
    fixed, _ = repair_output(MARK, "sqlite", catalog, FLAG)
    assert fixed.count("state = '0'") == 2
    assert dict(conn.execute(fixed)) == {0: 3, 1: 1}
    assert repair_output(fixed, "sqlite", catalog, FLAG) is None
    assert repair_output(MARK, "sqlite", catalog, FLAG + "用字符串格式。") is None


def test_row_threshold_and_projection_use_the_same_fraction(catalog, conn):
    assert not list(conn.execute(METRIC))
    fixed, _ = repair_ratio(METRIC, "sqlite", catalog, RATE)
    assert list(conn.execute(fixed)) == [(8, 0.005)]
    assert repair_ratio(fixed, "sqlite", catalog, RATE) is None


@pytest.mark.parametrize(
    "sql",
    [
        METRIC.replace("s.amount>0", "s.amount>=0"),
        METRIC.replace("s.fee/s.amount", "s.amount/s.fee"),
        METRIC.replace("s.fee /", "m.id /"),
        METRIC.replace("s.fee /", "1.0 * s.fee /"),
        METRIC.replace("s.amount>0", "(s.amount>0 OR s.state='1')"),
    ],
)
def test_do_not_guess_division_source_or_scope(catalog, sql):
    assert repair_ratio(sql, "sqlite", catalog, RATE) is None


@pytest.mark.parametrize(
    "options",
    [
        dict(allowed_tables=["members"]),
        dict(allowed_tables=["members", "service"], allow_adjustment=False),
        dict(allowed_tables=["members", "service"], require_scope_validation=True),
    ],
)
def test_scope_and_governed_generation_do_not_accept_repair(catalog, options):
    result = SQLGenerator(None, None, None)._validate_generation_result(
        dict(status="success", sql=NEGATIVE),
        "sqlite",
        schema_info=catalog,
        user_query=ANTI,
        **options,
    )
    assert result["sql"] == NEGATIVE
    assert "business_adjustments" not in result["validation"]
