"""风险等级限定条件人数时，必须保留总人数口径，且两项使用相同身份。"""

import pytest

from core.sql.column_binding import validate_column_bindings


QUESTION = "按渠道给出持有人总数、其中使用过中高风险账户的人数，按用户去重。"
COUNTS = "COUNT(DISTINCT a.uid), COUNT(DISTINCT CASE WHEN a.lvl IN (8, 4) THEN a.uid END)"


def _risk_warnings(counts=COUNTS, question=QUESTION, codes="4-中 8-高 2-低", suffix=""):
    schema = {
        "columns": [
            dict(
                table_name="owners",
                column_name=name,
                column_type="INT",
                column_comment="风险等级：" + codes if name == "lvl" else "",
            )
            for name in ["uid", "cid", "lvl"]
        ]
    }
    warnings = []
    errors = validate_column_bindings(
        f"SELECT {counts} FROM owners a {suffix}",
        schema,
        "mysql",
        business_warnings=warnings,
        user_query=question,
    )
    assert not errors
    return [w for w in warnings if "风险等级条件" in w]


def test_distinct_subset_and_total_compare_bound_columns_and_declared_enums():
    assert not _risk_warnings()
    assert not _risk_warnings(
        COUNTS.replace("a.uid),", "uid) AS total,").replace("8, 4", "4, 8"),
        QUESTION + "风险等级编码为8或4。",
    )


@pytest.mark.parametrize(
    "counts",
    [
        COUNTS.replace("8, 4", "8"),
        COUNTS.replace("8, 4", "2, 4, 8"),
        COUNTS.replace("a.lvl IN", "a.cid IN"),
        COUNTS.replace(" IN", " NOT IN"),
        COUNTS.replace(" THEN", " OR a.cid = 1 THEN"),
        COUNTS.replace(" THEN", " AND a.cid = 1 THEN"),
        COUNTS.replace("a.uid END", "a.uid ELSE 0 END"),
        COUNTS.replace("a.uid END", "a.cid END"),
        COUNTS.replace("DISTINCT CASE", "CASE"),
        COUNTS.replace("DISTINCT a.uid", "a.uid"),
        COUNTS.replace("COUNT(DISTINCT a.uid), ", ""),
        "COUNT(DISTINCT a.uid), (SELECT COUNT(DISTINCT CASE WHEN a.lvl IN (8,4) THEN a.uid END) FROM owners a)",
    ],
)
def test_partial_conditions_or_unrelated_total_still_warn(counts):
    assert _risk_warnings(counts)


def test_risk_and_count_must_refer_to_the_same_account():
    warnings = _risk_warnings(
        COUNTS.replace("a.lvl", "b.lvl"), suffix="JOIN owners b ON a.uid = b.uid"
    )
    assert any("a.lvl" in w for w in warnings)
    assert any("b.lvl" in w for w in warnings)


@pytest.mark.parametrize(
    "question",
    [
        "只统计中高风险账户的持有人总数。",
        "按渠道统计持有人总数，其中没有用过中高风险账户的人数。",
        QUESTION + "风险等级编码为8或2。",
        QUESTION.replace("中高风险", "高风险"),
    ],
)
def test_overall_or_negated_risk_request_is_not_a_positive_subset(question):
    assert _risk_warnings(question=question)


def test_ambiguous_enum_does_not_suppress_warning():
    assert _risk_warnings(codes="8-中 4-高 2-高")


BOTH = "SUM(CASE WHEN a.lvl=2 THEN 1 ELSE 0 END), SUM(CASE WHEN a.lvl<>2 THEN 1 ELSE 0 END)"
BOTH_QUESTION = (
    "按币种分别统计低风险和非低风险账户，给出风险等级为2的账户数和风险等级不为2的账户数。"
)


def test_complementary_counts_place_risk_inside_each_measure():
    assert not _risk_warnings(BOTH, BOTH_QUESTION)
    assert _risk_warnings(BOTH, BOTH_QUESTION.replace("为2", "为4"))
    assert _risk_warnings(BOTH, BOTH_QUESTION.replace("分别统计", "只算"))
    assert _risk_warnings(BOTH, BOTH_QUESTION, codes="2-低 8-低 4-高")


@pytest.mark.parametrize(
    "bad",
    [
        BOTH.split(",")[0],
        BOTH.replace("<>", "="),
        BOTH.replace("<>2", "<>4"),
        BOTH.replace("a.lvl<>2", "a.cid<>2"),
        BOTH.replace("ELSE 0", "ELSE 1"),
        BOTH.replace("THEN 1", "THEN a.uid"),
        BOTH.replace("a.lvl=2", "a.lvl=2 OR a.uid=1"),
    ],
)
def test_unproven_risk_complements_still_warn(bad):
    assert _risk_warnings(bad, BOTH_QUESTION)
