"""分组极值使用与真实数据库无关的车队和比赛成绩。"""

import sqlite3

import pytest

from core.sql.group_extrema import repair_extrema

SQL = """
    SELECT f.region, f.race_id, f.points
    FROM fleets f JOIN races r ON f.fleet_id=r.fleet_id
    WHERE f.is_deleted=0 AND r.official=1 AND r.points>0
    GROUP BY f.region,r.race_id,r.points ORDER BY f.region,r.points DESC
"""
QUESTION = "每个赛区的积分最高的比赛，所有并列都保留，返回比赛编号。车队与比赛均未删除。"


@pytest.fixture
def schema():
    tables = {
        "fleets": {"region": "赛区", "fleet_id": "车队编号（唯一）", "is_deleted": "0-未删 1-已删"},
        "races": {
            "fleet_id": "车队编号",
            "race_id": "比赛编号（全局唯一）",
            "points": "积分",
            "official": "正式比赛",
            "is_deleted": "逻辑删除",
        },
    }
    return {
        "tables": [{"table_name": t} for t in tables],
        "columns": [
            {"table_name": t, "column_name": k, "column_type": "INT", "column_comment": v}
            for t, cols in tables.items()
            for k, v in cols.items()
        ],
    }


def test_rank_per_group_preserves_filters_and_every_tie(schema):
    result, notes = repair_extrema(SQL, "mysql", schema, QUESTION)
    assert notes and "DENSE_RANK()" in result
    assert repair_extrema(result, "mysql", schema, QUESTION) is None
    db = sqlite3.connect(":memory:")
    try:
        db.executescript("""
            CREATE TABLE fleets(region, fleet_id, is_deleted);
            INSERT INTO fleets VALUES (1,10,0),(1,11,0),(2,20,0),(3,30,1);
            CREATE TABLE races(fleet_id, race_id, points, official, is_deleted);
            INSERT INTO races VALUES (10,1,5,1,0),(11,2,5,1,0),(11,3,4,1,0),
                 (20,4,3,1,0),(20,5,50,1,1),(10,6,200,0,0),(30,7,50,1,0);
        """)
        assert sorted(db.execute(result)) == [(1, 1, 5), (1, 2, 5), (2, 4, 3)]
    finally:
        db.close()


def test_no_inferred_deletion_when_scope_not_explicit(schema):
    result, _ = repair_extrema(SQL, "mysql", schema, QUESTION.split("。")[0])
    assert "f.is_deleted" in result and "r.is_deleted" not in result


@pytest.mark.parametrize(
    "change",
    [
        ("JOIN", "LEFT JOIN"),
        (" DESC", " ASC"),
        ("f.region,r.points DESC", "r.points DESC"),
        ("GROUP BY f.region,r.race_id", "GROUP BY f.region,r.points"),
        ("f.is_deleted=0", "f.is_deleted=1"),
        ("r.official=1 AND", "r.official=1 OR"),
        ("r.points>0", "r.official=1"),
        ("f.points", "f.region"),
        (" DESC", " DESC LIMIT 1"),
        (" DESC", " DESC; SELECT 1"),
    ],
)
def test_unproven_shape(schema, change):
    assert repair_extrema(SQL.replace(*change), "mysql", schema, QUESTION) is None


@pytest.mark.parametrize("omit", ["每个赛区", "积分最高", "比赛编号", "并列都保留"])
def test_missing_semantic_evidence(schema, omit):
    assert repair_extrema(SQL, "mysql", schema, QUESTION.replace(omit, "")) is None


@pytest.mark.parametrize("column", ["race_id", "fleet_id"])
def test_join_and_detail_keys_must_be_unique(schema, column):
    for field in schema["columns"]:
        if field["column_name"] == column:
            field["column_comment"] = field["column_comment"].split("（")[0]
    assert repair_extrema(SQL, "mysql", schema, QUESTION) is None


QUALIFY = """
SELECT f.region, r.race_id, r.points
FROM fleets f JOIN races r ON f.fleet_id=r.fleet_id
WHERE f.is_deleted=0 AND r.is_deleted=0 AND r.official=1 AND r.points>0
QUALIFY ROW_NUMBER() OVER (PARTITION BY f.region ORDER BY r.points DESC)=1
"""
TIED = "分赛区找积分并列第一的比赛，同分都要，返回赛区、比赛编号和积分。"


def _generate(schema, sql=QUALIFY, question=TIED, tables=("fleets", "races"), **kwargs):
    from core.sql.generator import SQLGenerator

    return SQLGenerator(None, None, None)._validate_generation_result(
        {"sql": sql, "status": "success"}, "mysql", list(tables), [], schema_info=schema,
        user_query=question, **kwargs,
    )


def test_qualify_conversion_keeps_partitions_ties_and_source_filters(schema):
    result = _generate(schema)
    assert result["validation"]["valid"] and result["validation"]["business_adjustments"]
    assert "QUALIFY" not in result["sql"] and "DENSE_RANK()" in result["sql"]
    db = sqlite3.connect(":memory:")
    try:
        db.executescript("""
            CREATE TABLE fleets(region, fleet_id, is_deleted);
            INSERT INTO fleets VALUES (1,10,0),(1,11,0),(2,20,0),(3,30,1);
            CREATE TABLE races(fleet_id, race_id, points, official, is_deleted);
            INSERT INTO races VALUES (10,1,5,1,0),(11,2,5,1,0),(11,3,4,1,0),
                 (20,4,3,1,0),(20,5,50,1,1),(10,6,200,0,0),(30,7,50,1,0);
        """)
        assert sorted(db.execute(result["sql"])) == [(1, 1, 5), (1, 2, 5), (2, 4, 3)]
    finally:
        db.close()


@pytest.mark.parametrize("change", [
    ("DESC", "ASC"), ("DESC", "DESC, r.race_id"), ("DESC)=1", "DESC)=2"),
    ("f.region ORDER", "f.fleet_id ORDER"), ("r.points DESC", "r.official DESC"),
    ("SELECT", "SELECT DISTINCT"), ("SELECT", "SELECT /* hint */"),
    ("r.points>0", "r.bad>0"), ("r.points>0", "r.points>ABS(0)"),
    ("DESC)=1", "DESC)=1; SELECT 1"), ("DESC)=1", "DESC)=1 LIMIT 1"),
])
def test_qualify_unsupported_or_invalid_keeps_original(schema, change):
    original = QUALIFY.replace(*change)
    result = _generate(schema, original)
    assert result["sql"] == original
    assert not result["validation"].get("business_adjustments")


@pytest.mark.parametrize("options", [
    {"question": "每个赛区积分最高的只选一个"}, {"question": TIED+"但同分不保留"},
    {"question": TIED+"已有 SQL：SELECT 1"}, {"tables": ("fleets",)},
    {"allow_adjustment": False}, {"require_scope_validation": True},
])
def test_qualify_respects_constraints_and_table_access(schema, options):
    result = _generate(schema, **options)
    assert result["sql"] == QUALIFY and not result["validation"]["valid"]
    assert not result["validation"].get("business_adjustments")
