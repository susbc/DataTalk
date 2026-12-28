"""以自定义列、枚举、粒度及缺失记录验证候选，避免只比 SQL 文本。"""

from contextlib import closing
import sqlite3

import pytest

from core.sql.contract_repair import contract_warnings, repair_contract
from core.sql.generator import SQLGenerator


@pytest.fixture
def data():
    definitions = {
        "people": {
            "id": "INT",
            "day_key": "DATE",
            "region": "TEXT",
            "units": "INT",
            "tickets": "INT",
            "kind": "INT",
            "is_deleted": "INT",
        },
        "events": {"id": "INT", "member": "INT", "units": "INT", "is_deleted": "INT"},
    }
    schema = {
        "tables": [{"table_name": k} for k in definitions],
        "columns": [
            dict(
                table_name=k,
                column_name=n,
                column_type=t,
                is_primary_key=n == "id",
                is_nullable=False,
                column_comment={
                    "kind": "账户类型：7-个人账户 9-企业账户 4-子账户",
                    "units": "用量",
                    "is_deleted": "删除标识：0-未删 1-已删",
                }.get(n, ""),
            )
            for k, v in definitions.items()
            for n, t in v.items()
        ],
    }
    with closing(sqlite3.connect(":memory:")) as conn:
        for table, cols in definitions.items():
            conn.execute(
                f"CREATE TABLE {table}(" + ", ".join(f"{n} {t}" for n, t in cols.items()) + ")"
            )
        conn.executescript("""
        INSERT INTO people VALUES
          (1,'2026-01-01','a',2,3,7,0),(2,'2026-01-01','a',7,1,9,0),
          (3,'2026-01-04','b',4,4,7,0),(4,'2026-01-07','b',6,1,4,0),
          (5,'2026-01-08','a',23,1,4,1);
        INSERT INTO events VALUES (7,1,2,0),(8,2,5,1),(9,3,1,0);
        """)
        yield schema, conn


def corrected(data, question, sql):
    meta, conn = data
    fixed, notes = repair_contract(sql, "sqlite", meta, question)
    assert notes
    assert not repair_contract(fixed, "sqlite", meta, question)
    return list(conn.execute(fixed))


OPTIONAL = "双方只取未删除记录。用量至少为2的有效事件有多少，没有事件也要保留。"
LEFT = """SELECT p.id, COUNT(e.id) FROM people p LEFT JOIN events e ON e.member=p.id
WHERE p.is_deleted=0 AND e.is_deleted=0 AND e.units>=2 GROUP BY p.id ORDER BY p.id"""
RUNNING = "按天显示截至当天的累计用户数和累计用量"
DAILY = "SELECT day_key, COUNT(DISTINCT id),SUM(units) FROM people WHERE is_deleted=0 GROUP BY day_key ORDER BY day_key"
TYPES = "各区域要开过个人账户但从未开过子账户，统计全部未删除账户总数。"
TYPED = "SELECT region,COUNT(*) FROM people WHERE is_deleted=0 AND kind IN (7,9) GROUP BY region"


def test_match_conditions(data):
    assert corrected(data, OPTIONAL, LEFT) == [(1, 1), (2, 0), (3, 0), (4, 0)]
    assert contract_warnings(LEFT, "sqlite", OPTIONAL)
    assert not contract_warnings(LEFT, "sqlite", "只要匹配到事件的会员")


def test_active_subquery(data):
    sql = """SELECT a.id,(SELECT MAX(b.units) FROM people b WHERE b.region=a.region)-a.units
    FROM people a WHERE a.is_deleted=0 ORDER BY a.id"""
    assert corrected(data, "全程排除已删除记录，比较区域最高用量", sql) == [
        (1, 5),
        (2, 0),
        (3, 2),
        (4, 0),
    ]
    assert not repair_contract(sql, "sqlite", data[0], "仅主表排除已删除记录")
    assert not repair_contract(sql, "sqlite", data[0], "全程排除已删除记录，但子查询保留已删除记录")


def test_date_and_scope(data):
    assert corrected(data, RUNNING, DAILY) == [
        ("2026-01-01", 2, 9),
        ("2026-01-04", 3, 13),
        ("2026-01-07", 4, 19),
    ]
    assert not repair_contract(
        DAILY.replace("DISTINCT id", "DISTINCT region"), "sqlite", data[0], RUNNING
    )
    assert contract_warnings(DAILY, "sqlite", RUNNING)
    assert not repair_contract(DAILY, "sqlite", data[0], "只给每天的用量")


def test_group_qualifications_from_enum(data):
    assert corrected(data, TYPES, TYPED) == [("a", 2)]
    assert contract_warnings(TYPED, "sqlite", TYPES)
    assert not repair_contract(TYPED + " HAVING SUM(units)>5", "sqlite", data[0], TYPES)
    assert not repair_contract(TYPED.replace("(7,9)", "(7,93)"), "sqlite", data[0], TYPES)
    assert not repair_contract(
        TYPED.replace("GROUP BY region", "GROUP BY region,kind"), "sqlite", data[0], TYPES
    )


def test_ratio_of_sums(data):
    sql = (
        "SELECT COUNT(*),250*tickets/units FROM people WHERE tickets>0 AND units>0 AND is_deleted=0"
    )
    question = "看工单和订单的合计，求每250单工单量"
    assert corrected(data, question, sql)[0] == (4, pytest.approx(250 * 9 / 19))
    assert not repair_contract(sql, "sqlite", data[0], question.replace("250", "300"))
    assert not repair_contract(sql.replace("tickets>0", "tickets>=0"), "sqlite", data[0], question)


@pytest.mark.parametrize(
    "expr,value",
    [
        ("SUM(units)/COUNT(DISTINCT id)", 19 / 4),
        ("SUM(CASE WHEN kind=7 THEN units ELSE 0 END)/SUM(units)", 6 / 19),
        ("SUM(tickets)/SUM(units)", 9 / 19),
    ],
)
def test_decimal_division(data, expr, value):
    sql = f"SELECT {expr} FROM people WHERE is_deleted=0"
    assert corrected(data, "返回平均值或比率", sql)[0][0] == pytest.approx(value)
    assert not repair_contract(sql, "sqlite", data[0], "比率向下取整")


@pytest.mark.parametrize(
    "sql",
    [
        LEFT.replace(" AND e.units>=2", " OR e.units>=2"),
        LEFT.replace("e.units>=2", "e.units>=p.units"),
        LEFT.replace("e.units>=2", "e.id IS NULL"),
        LEFT.replace("LEFT JOIN", "INNER JOIN"),
        LEFT.replace("e.units>=2", "e.member=3"),
        LEFT.replace("e.units>=2", "e.units>=20"),
        LEFT.replace("e.units>=2", "e.id=2"),
        LEFT + ";SELECT 1",
        LEFT + " /* scope */",
    ],
)
def test_no_unsafe_move(data, sql):
    assert not repair_contract(sql, "sqlite", data[0], OPTIONAL)


@pytest.mark.parametrize(
    "changes",
    [
        dict(allowed_tables=["people"]),
        dict(allow_adjustment=False),
        dict(require_scope_validation=True),
    ],
)
def test_only_ordinary_generation(data, changes):
    opts = {"allowed_tables": ["people", "events"], **changes}
    result = SQLGenerator(None, None, None)._validate_generation_result(
        dict(status="success", sql=LEFT), "sqlite", schema_info=data[0], user_query=OPTIONAL, **opts
    )
    assert result["sql"] == LEFT
    assert not result["validation"].get("business_adjustments")


def test_namespace_and_tenant_are_boundaries(data):
    schema, _ = data
    schema["tables"][0].update(database_id="x")
    schema["tables"][1].update(database_id="y")
    assert not repair_contract(LEFT, "sqlite", schema, OPTIONAL)
    schema["tables"][0].update(database_id="y")
    schema["columns"].append(dict(table_name="events", column_name="tenant_id"))
    assert not repair_contract(LEFT, "sqlite", schema, OPTIONAL)
