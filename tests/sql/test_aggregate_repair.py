"""普通生成只在主体唯一、查询结构清晰时修正统计口径，修正后再走完整校验。"""
from contextlib import closing
import sqlite3

import pytest

from core.chain.prompts import IncrementalSQLQuery
from core.chain.sql_chain import SQLGenerationChain
from core.sql.aggregate_repair import repair_aggregate
from core.sql.generator import SQLGenerator


SUBSET = "各地区的会员总数和其中到店过的会员数，没有的填零。"
DELETED = "排除已删除记录。"
SQL = (
    "SELECT m.region, COUNT(m.code) AS total, "
    "COUNT(DISTINCT CASE WHEN v.kind = 2 AND v.cost = 0 THEN m.code END) AS hits "
    "FROM members m LEFT JOIN visits v ON m.code = v.member_code "
    "WHERE m.is_deleted = 0 GROUP BY m.region ORDER BY m.region"
)


def schema(**key_info):
    fields = {"members": ["code", "region", "is_deleted"], "visits": ["member_code", "kind", "cost", "is_deleted"]}
    cols = [
        dict(table_name=t, column_name=c, column_type="INTEGER")
        for t, names in fields.items() for c in names
    ]
    cols[0].update(key_info)
    return {"columns": cols}


@pytest.mark.parametrize("evidence", [
    {"is_primary_key": True}, {"is_unique": True}, {"column_comment": "会员编号（唯一）"},
])
def test_count_one_per_member_and_preserve_members_with_only_deleted_visits(evidence):
    catalog = schema(**evidence)
    sql, notes = repair_aggregate(SQL, "sqlite", catalog, SUBSET + DELETED)
    assert len(notes) == 2
    assert "COUNT(DISTINCT m.code)" in sql
    assert "v.is_deleted = 0" in sql.partition(" WHERE ")[0]
    assert repair_aggregate(sql, "sqlite", catalog, SUBSET + DELETED) is None
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("""
            CREATE TABLE members(code INT UNIQUE, region INT, is_deleted INT);
            INSERT INTO members VALUES (1,1,0),(2,1,0),(3,1,0),(4,2,0),(5,2,1),(6,3,0);
            CREATE TABLE visits(member_code INT, kind INT, cost INT, is_deleted INT);
            INSERT INTO visits VALUES
              (1,2,0,0),(1,2,0,0),(1,2,10,0),(2,2,0,1),(3,1,0,0),(4,2,0,1),(5,2,0,0);
        """)
        assert conn.execute(SQL).fetchall() == [(1, 5, 2), (2, 1, 1), (3, 1, 0)]
        assert conn.execute(sql).fetchall() == [(1, 3, 1), (2, 1, 0), (3, 1, 0)]


@pytest.mark.parametrize("sql", [
    SQL.replace("COUNT(m.code)", "COUNT(*)"),
    SQL.replace("COUNT(m.code)", "COUNT(v.kind)"),
    SQL.replace("COUNT(m.code)", "SUM(m.code)"),
    SQL.replace(" THEN m.code", " THEN v.member_code"),
    SQL.replace("m.code END", "m.code ELSE 0 END"),
    SQL.replace("DISTINCT CASE", "CASE"),
    SQL.replace("LEFT JOIN", "JOIN"),
    SQL.replace("m.code = v.", "m.region = v."),
    SQL.replace("GROUP BY m.region", "GROUP BY v.kind"),
    SQL.replace("WHERE", "AND m.region = v.kind WHERE"),
    SQL.replace("WHERE", "JOIN extra e ON v.kind=e.id WHERE"),
    SQL.replace("WHERE", "WHERE v.kind=1 AND"),
    SQL.replace("ORDER BY", "HAVING COUNT(m.code)>1 ORDER BY"),
    SQL.replace("visits v", "(SELECT * FROM visits) v"),
    SQL.replace("AND v.cost", "OR v.cost"),
    SQL.replace("v.kind = 2", "m.region = 2"),
    SQL.replace("COUNT(m.code)", "COUNT(m.code) OVER ()"),
    SQL.replace("m.code", 'm."code"'),
    SQL + " /* keep */",
    "WITH x AS (SELECT 1) " + SQL,
])
def test_do_not_infer_grain_or_rewrite_complex_queries(sql):
    assert repair_aggregate(sql, "mysql", schema(is_unique=True), SUBSET) is None


@pytest.mark.parametrize("question", [
    "列出全部会员和其中免费到店的笔数", "列出命中标记", "列出总数和其中免费到店次数",
    "会员访问总数和其中免单的会员数，多次到店需要重复计数", SUBSET + "按次统计", SUBSET + "逐条计入",
    SUBSET + "允许重复", SUBSET + "已有 SQL：" + SQL, SUBSET + " SELECT * FROM members",
])
def test_entity_count_must_be_requested(question):
    assert repair_aggregate(SQL, "mysql", schema(is_unique=True), question) is None


def test_not_all_identifiers_are_unique_in_the_parent():
    for fields in ({}, {"column_comment": "平台用户唯一ID"}, {"type_discriminator": "kind"}):
        assert repair_aggregate(SQL, "mysql", schema(**fields), SUBSET) is None
    composite = schema(is_primary_key=True)
    composite["columns"][1]["is_primary_key"] = True
    assert repair_aggregate(SQL, "mysql", composite, SUBSET) is None


def test_soft_delete_needs_an_explicit_global_request_and_compatible_flags():
    sql = SQL.replace(" WHERE m.is_deleted = 0", "")
    for question in (
        "仅对会员排除已删除记录", "包含已删除记录", "只排除已删除记录", "不要排除已删除记录",
        "对会员，排除已删除记录，访问记录无论是否删除都要列出", "会员都未删除，访问记录含已删除的也列出",
        "排除已删除记录。访问表是否已删除不限。", "会员都未删除，列出访问记录",
    ):
        assert repair_aggregate(SQL, "mysql", schema(), question) is None
    assert repair_aggregate(sql, "mysql", schema(), DELETED) is None
    catalog = schema()
    catalog["columns"][2]["column_comment"] = "逻辑删除：0-未删 1-已删"
    fixed, notes = repair_aggregate(sql, "mysql", catalog, "两张表均排除已删除记录")
    assert len(notes) == 2 and "v.is_deleted = 0 WHERE m.is_deleted = 0" in fixed
    assert repair_aggregate(SQL.replace("= 0 GROUP", "= 1 GROUP"), "mysql", catalog, DELETED) is None
    for comment in ("1-未删 0-已删", "10-未删 20-已删", "0-未删 2-未删 3-已删", "0-未删 0-已删"):
        catalog["columns"][-1]["column_comment"] = comment
        assert repair_aggregate(SQL, "mysql", catalog, DELETED) is None
    catalog["columns"][-1].update(column_comment="", column_type="TEXT")
    assert repair_aggregate(SQL, "mysql", catalog, DELETED) is None


def test_only_use_adjusted_sql_after_revalidation_and_in_ordinary_generation():
    gen = SQLGenerator(None, None, SQLGenerationChain(None))

    def validate(query=SUBSET, tables=("members", "visits"), **kwargs):
        return gen._validate_generation_result(
            dict(sql=SQL, status="success"), "mysql", list(tables), [], schema_info=schema(is_unique=True),
            user_query=query, **kwargs,
        )

    checked = validate()
    assert checked["validation"]["valid"] and checked["validation"]["business_adjustments"]
    assert not checked["validation"].get("business_warnings")
    assert "COUNT(DISTINCT m.code)" in checked["sql"]
    assert validate(query=IncrementalSQLQuery(SUBSET))["sql"] == SQL
    assert validate(require_scope_validation=True)["sql"] == SQL
    assert validate(tables=["members"])["status"] == "error"
    gen.config["sql_max_length"] = len(SQL)
    retained = validate()
    assert retained["sql"] == SQL and retained["validation"]["valid"]
    assert retained["validation"]["business_warnings"]
    assert "business_adjustments" not in retained["validation"]
