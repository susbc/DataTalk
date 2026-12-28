"""单层等值内连接中，只有能核实唯一来源的投影才允许自动改写。"""
import pytest

from core.sql.column_binding import validate_column_bindings
from core.sql.generator import SQLGenerator

FIELDS = {
    "lines": ["line_id", "visit_id", "fee"],
    "visit": ["visit_id", "clinic_id", "patient_id"],
    "clinic": ["clinic_id", "title", "manager_id"],
    "patient": ["patient_id", "name", "manager_id"],
}
JOIN = (
    " FROM lines a JOIN visit b ON a.visit_id=b.visit_id"
    " JOIN clinic c ON b.clinic_id=c.clinic_id"
)
REQUEST = "按诊所统计费用合计"


def schema():
    return {"columns": [dict(table_name=t, column_name=c) for t, fields in FIELDS.items() for c in fields]}


def check(sql, question=REQUEST, **options):
    generator = SQLGenerator(None, None, None)
    return generator._validate_generation_result(
        dict(sql=sql, status="success"), "sqlite", list(FIELDS), [],
        schema_info=schema(), user_query=question, **options,
    )


def test_repair_all_occurrences_of_one_unique_output_or_inner_join_key():
    for key, owner in (("title", "c"), ("clinic_id", "b")):
        sql = f"SELECT a.{key}, SUM(a.fee)" + JOIN + f" GROUP BY a.{key} ORDER BY a.{key}"
        assert check(sql, allow_adjustment=False)["status"] == "error"
        result = check(sql)
        assert result["validation"]["valid"] and result["validation"]["business_adjustments"]
        assert f"a.{key}" not in result["sql"] and result["sql"].count(f"{owner}.{key}") >= 3
        unchanged = check(result["sql"])
        assert unchanged["sql"] == result["sql"] and "business_adjustments" not in unchanged["validation"]


@pytest.mark.parametrize("sql", [
    "SELECT a.title" + JOIN.replace("JOIN clinic", "LEFT JOIN clinic"),
    "SELECT a.title" + JOIN.replace("b.clinic_id", "b.unknown"),
    "SELECT a.title" + JOIN + " WHERE a.title='x'",
    "SELECT a.title, a.patient_id" + JOIN,
    "SELECT a.manager_id" + JOIN + " JOIN patient p ON b.patient_id=p.patient_id",
    "SELECT a.title" + JOIN + " JOIN clinic d ON d.clinic_id=b.clinic_id",
    "SELECT a.title" + JOIN + " WHERE a.line_id IN (SELECT line_id FROM lines)",
    "SELECT a.title, SUM(a.fee + b.visit_id)" + JOIN + " GROUP BY a.title",
    "SELECT a.title" + JOIN.replace("b.clinic_id=c.clinic_id", "a.visit_id=b.visit_id"),
    "SELECT a.title" + JOIN + " /* preserve */",
])
def test_uncertain_ownership_and_join_errors_are_not_silently_accepted(sql):
    assert check(sql)["status"] == "error"
    assert check(sql)["sql"] == sql


def test_pass_through_user_sql_and_retain_blocked_table_errors():
    bad = "SELECT a.title" + JOIN
    for question in ("", "请改写已有 SQL", f"解释 {bad}"):
        assert check(bad, question=question)["status"] == "error"


@pytest.mark.parametrize(("statement", "marker"), [
    ("SELECT a.fee FROM lines a JOIN clinic b ON a.visit_id=b.clinic_id", "中间表"),
    ("SELECT a.fee FROM lines a JOIN visit b ON a.line_id=a.visit_id", "交叉匹配"),
])
def test_suspicious_but_well_formed_join_is_flagged_for_review(statement, marker):
    notes = []
    assert not validate_column_bindings(statement, schema(), "sqlite", business_warnings=notes)
    assert any(marker in note for note in notes)


def test_specific_risk_level_is_different_from_an_extreme_or_a_having_predicate():
    catalog = schema()
    catalog["columns"].append(dict(table_name="clinic", column_name="grade", column_comment="风险等级"))

    def warnings(text, sql):
        notes = []
        assert not validate_column_bindings(sql, catalog, "mysql", business_warnings=notes, user_query=text)
        return notes

    assert warnings("查询高风险诊所", "SELECT title FROM clinic")
    assert not warnings("最高风险等级是多少", "SELECT MAX(grade) FROM clinic")
    assert not warnings("查询中风险诊所", "SELECT title FROM clinic WHERE grade=2")
    assert not warnings("同时有高风险和低风险的诊所", "SELECT title FROM clinic GROUP BY title")
    assert not warnings("有低风险记录的诊所", "SELECT title FROM clinic GROUP BY title HAVING MIN(grade)=1")


def test_scalar_comparison_leaves_correlated_where_unchanged():
    suffix = (" WHERE a.fee > (SELECT AVG(x.fee) FROM lines x "
              "JOIN visit y ON x.visit_id=y.visit_id WHERE y.clinic_id=b.clinic_id)")
    original = "SELECT a.title, a.fee" + JOIN + suffix
    result = check(original)
    assert result["status"] == "success" and "SELECT c.title, a.fee" in result["sql"]
    assert "AVG(x.fee)" in result["sql"] and "y.clinic_id = b.clinic_id" in result["sql"]
    assert "y.title" not in result["sql"]
    for other in (
        original.replace("x.fee", "x.title"),
        original.replace("AVG(x.fee)", "x.fee"),
        original.replace("lines x", "lines a").replace("x.", "a."),
        original.replace("=b.clinic_id)", "=b.clinic_id GROUP BY y.clinic_id)"),
        original.replace("a.title", "a.clinic_id"),
    ):
        assert check(other)["sql"] == other
