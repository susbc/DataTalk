"""存量指标合计、行为筛选与唯一来源的对照。"""

from contextlib import closing
import sqlite3

import pytest

from core.chain.schema_prompt import schema_prompt
from core.chain.stored_counts import stored_totals
from core.sql.generator import SQLGenerator
from core.sql.semantic_repair import repair_generation


QUESTION = "在最近7天有过访问且提交过投诉的会员中，按等级分组，求近7天访问总次数和投诉总数。"
BASE = "SELECT tier, COUNT(visits_7d) AS v, SUM(complaints) AS n FROM members GROUP BY tier"


@pytest.fixture
def catalog():
    return {
        "tables": [{"table_name": "members"}],
        "columns": [
            dict(table_name="members", column_name=name, column_type="INT", column_comment=comment)
            for name, comment in (
                ("tier", "会员等级"),
                ("visits_7d", "近7天访问次数"),
                ("complaints", ""),
            )
        ],
    }


def repair(catalog, sql=BASE, question=QUESTION):
    return repair_generation(sql, "mysql", catalog, question, binding_errors=[], allow_bridge=True)


def test_count_of_counter_is_not_total(catalog):
    sql, notes = repair(catalog)
    assert len(notes) == 3
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE members(tier, visits_7d, complaints);
            INSERT INTO members VALUES (1,8,3),(1,8,3),(1,0,7),(1,10,0),(2,9,NULL),(3,1,5);
        """)
        assert sorted(db.execute(sql)) == [(1, 16, 6), (3, 1, 5)]
    assert not repair(catalog, sql)


def test_alias_is_bound_to_only_declared_source_and_revalidated(catalog):
    query = "SELECT m.tier, SUM(m.visits_7d), SUM(m.complaints) FROM members GROUP BY m.tier"
    gen = SQLGenerator(None, None, None)

    def check(tables):
        return gen._validate_generation_result(
            dict(sql=query, status="success"),
            "mysql",
            tables,
            [],
            schema_info=catalog,
            user_query=QUESTION,
        )

    assert not check(["elsewhere"])["validation"]["valid"]
    result = check(["members"])
    assert result["validation"]["valid"] and "members.tier" in result["sql"]
    assert len(result["validation"]["business_adjustments"]) == 3


def test_schema_highlights_both_quantities_without_moving_comments_to_system(catalog):
    rendered = schema_prompt(**catalog, query=QUESTION)
    assert rendered.grouped_counts
    assert str(rendered).count("先筛选此列") == 2
    assert not schema_prompt(**catalog, query="查询会员的访问记录").grouped_counts


@pytest.mark.parametrize(
    "change",
    [
        ("7天", "14天"),
        ("7天", "7天和近14天"),
        ("按等级分组", "按天分组"),
        ("求", "不要统计"),
        ("求", "按明细求"),
        ("求", "去重后求"),
        ("求", "按快照求"),
        ("求", "人均"),
        ("求", "已有 SQL：SELECT 1"),
    ],
)
def test_ambiguous_or_incompatible_question(catalog, change):
    assert repair(catalog, question=QUESTION.replace(*change)) is None


@pytest.mark.parametrize(
    "change",
    [
        ("visits_7d", "unknown"),
        ("tier,", "m.tier,"),
        ("COUNT(", "COUNT(DISTINCT "),
        ("members", "members JOIN deps d ON d.k=members.tier"),
        ("GROUP BY", "WHERE tier=1 OR complaints=0 GROUP BY"),
        ("GROUP BY tier", "GROUP BY tier HAVING MAX(complaints)>0"),
        ("FROM members", "FROM (SELECT * FROM members) s"),
        ("FROM members", "FROM private.members"),
        ("SELECT", "SELECT /* x */"),
        ("GROUP BY tier", "GROUP BY tier; SELECT 1"),
        ("GROUP BY tier", ""),
    ],
)
def test_unknown_shape_or_qualifier(catalog, change):
    assert repair(catalog, BASE.replace(*change)) is None


@pytest.mark.parametrize("replacement", ["或", "且没有", "且未", "且不限是否"])
def test_no_new_positive_filters_for_disjunction_and_negation(catalog, replacement):
    q = QUESTION.replace("且", replacement)
    assert not any(m.positive for m in stored_totals(q, catalog["columns"]).values())


@pytest.mark.parametrize(
    "metadata",
    [
        {"column_type": "VARCHAR"},
        {"column_comment": "近14天访问次数"},
        {"is_primary_key": True},
        {"column_comment": "访问人数"},
        {"column_comment": "去重后的访问次数"},
        {"column_comment": "访问金额"},
    ],
)
def test_counter_metadata_must_match(catalog, metadata):
    catalog["columns"][1].update(metadata)
    assert not repair(catalog)


def test_duplicate_measure_owners_are_ambiguous(catalog):
    catalog["columns"].append(dict(catalog["columns"][1], table_name="members_yesterday"))
    assert not repair(catalog)


def test_existing_threshold_and_scope_are_not_replaced(catalog):
    sql, _ = repair(
        catalog, BASE.replace("GROUP BY", "WHERE tier > 1 AND complaints >= 5 GROUP BY")
    )
    assert "tier > 1" in sql and "complaints >= 5" in sql and "complaints > 0" not in sql


@pytest.mark.parametrize("suffix", [" ORDER BY COUNT(visits_7d)", " ORDER BY SUM(visits_7d)"])
def test_aggregate_sort_is_not_left_behind(catalog, suffix):
    assert not repair(catalog, BASE + suffix)


def test_output_alias_sort_stays_bound(catalog):
    sql, _ = repair(catalog, BASE + " ORDER BY v DESC")
    assert "SUM(visits_7d) AS v" in sql and "ORDER BY v DESC" in sql


def test_existing_zero_filter_conflicts_with_cohort(catalog):
    assert not repair(catalog, BASE.replace("GROUP BY", "WHERE complaints = 0 GROUP BY"))


@pytest.mark.parametrize(
    "question",
    [
        "按等级汇总，近7天访问总次数和近30日投诉总数。",
        "按等级分组，近7天访问总次数和过去一个月投诉总数。",
        "按等级分组，近7天访问总次数和近7天投诉总数。",
        "按等级汇总近7天访问总次数为零的账户数量。",
        "按等级汇总近7天访问总次数的平均值。",
        "按等级分组，近7天访问总次数无须列出，只计访问次数有值的行。",
    ],
)
def test_incompatible_time_windows_or_non_output_measures(catalog, question):
    assert not repair(catalog, question=question)
