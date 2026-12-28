"""仅在单作用域下提升明确要求的小数合计比，不放宽原始校验。"""

from contextlib import closing
import sqlite3

import pytest

from core.chain.prompts import IncrementalSQLQuery
from core.sql.generator import SQLGenerator
from core.sql.ratio_repair import repair_ratio

QUESTION = "按线路给出运费合计除以货值合计，按小数返回。"
SQL = "SELECT route, SUM(cost) / NULLIF(SUM(amount), 0) AS ratio FROM freight WHERE active = 1 GROUP BY route"
SCHEMA = {
    "tables": [{"table_name": "freight"}],
    "columns": [
        dict(table_name="freight", column_name=key, column_type=dtype)
        for key, dtype in (
            ("cost", "INTEGER"),
            ("amount", "DECIMAL(12,2)"),
            ("active", "INT"),
            ("route", "TEXT"),
        )
    ],
}


@pytest.mark.parametrize("dialect", ["sqlite", "mysql", "hive"])
def test_promote_before_division_preserves_subset_and_null(dialect):
    fixed, notes = repair_ratio(SQL, dialect, SCHEMA, QUESTION)
    assert notes and not repair_ratio(fixed, dialect, SCHEMA, QUESTION)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE freight(route TEXT, cost INTEGER, amount INTEGER, active INTEGER)")
        db.executemany(
            "INSERT INTO freight VALUES (?,?,?,?)",
            [("a", 1, 1, 1), ("a", 0, 3, 1), ("a", 3, 8, 0), ("b", 8, 0, 1), ("c", None, 1, 1)],
        )
        assert dict(db.execute(SQL))["a"] == 0
        assert dict(db.execute(fixed)) == {"a": 0.25, "b": None, "c": None}


@pytest.mark.parametrize(
    "sql",
    [
        SQL.replace("cost", "route"),
        SQL.replace("cost", "amount"),
        SQL.replace("cost", "unknown"),
        SQL.replace("SUM(cost)", "SUM(DISTINCT cost)"),
        SQL.replace("SUM(cost)", "AVG(cost)"),
        SQL.replace("SUM(cost)", "CAST(SUM(cost) AS DOUBLE)"),
        SQL.replace("NULLIF(SUM(amount), 0)", "SUM(amount + 1)"),
        SQL.replace("FROM freight", "FROM freight f JOIN freight x ON x.route = f.route"),
        SQL.replace("active = 1", "active IN (SELECT active FROM freight)"),
        SQL + " HAVING COUNT(*) > 2",
        SQL + "; DELETE FROM freight",
        "SELECT * FROM (" + SQL + ") AS x",
        SQL.replace("route,", "SUM(amount) / SUM(cost), route,"),
    ],
)
def test_unsupported_ratio_shapes_are_unchanged(sql):
    assert repair_ratio(sql, "mysql", SCHEMA, QUESTION) is None


def validate(allowed=("freight",), query=QUESTION, **kwargs):
    return SQLGenerator(None, None, None)._validate_generation_result(
        dict(status="success", sql=SQL, raw_response=SQL),
        "sqlite",
        list(allowed),
        [],
        schema_info=SCHEMA,
        user_query=query,
        **kwargs,
    )


def test_ordinary_generation_revalidates_and_retains_raw_output():
    result = validate()
    assert result["validation"]["valid"] and result["validation"]["business_adjustments"]
    assert "1.0 * SUM" in result["sql"] and result["raw_response"] == SQL
    assert validate(allow_adjustment=False)["sql"] == SQL
    assert validate(query=IncrementalSQLQuery(QUESTION))["sql"] == SQL
    assert validate(require_scope_validation=True)["sql"] == SQL
    assert validate(allowed=["other"])["status"] == "error"
