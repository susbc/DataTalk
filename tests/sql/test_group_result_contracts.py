"""明细极值、日期输出和不可执行稿的检查都限定在明确的语义范围内。"""
import pytest
from sqlglot import parse_one

from core.chain.query_plan import QueryPlan
from core.sql.candidate_selection import authorized_draft, disposable_drafts
from core.sql.plan_constraints import grain_evidence, plan_conflicts
from core.sql.semantic_coverage import audit

_RANK = "每个部门中评分最高的项目有哪些？并列都保留。返回部门、编号和评分。"
_DAY = "按创建日期统计记录数，忽略时分秒。返回日期和记录数。"
_ORDER = "SELECT dept, code, points FROM items ORDER BY dept, points DESC"
_RANKED = (
    "SELECT dept, code, points FROM (SELECT dept,code,points,"
    "DENSE_RANK() OVER(PARTITION BY dept ORDER BY points DESC) AS pos FROM items) r WHERE r.pos=1"
)


def _evidence(sql, question=_RANK, dialect="mysql"):
    return dict(grain_evidence(QueryPlan.from_question(question), parse_one(sql, read=dialect)))


@pytest.mark.parametrize("dialect", ["mysql", "sqlite", "hive"])
def test_single_global_limit_and_winner_only_do_not_preserve_tied_rows(dialect):
    losing = _RANKED.replace("DENSE_RANK", "ROW_NUMBER")
    for sql in (_ORDER, _ORDER + " LIMIT 1", losing, _RANKED.replace("PARTITION BY dept ", "")):
        assert _evidence(sql, dialect=dialect)["keep_ties"] is False
        assert plan_conflicts(_RANK, sql, dialect)
    for sql in (_RANKED, _RANKED.replace("DENSE_RANK", "RANK")):
        assert _evidence(sql, dialect=dialect) == {"keep_ties": True}
        assert not plan_conflicts(_RANK, sql, dialect)


@pytest.mark.parametrize("question,sql", [
    ("每个部门中评分最高的项目，若并列只取编号最小的一条", _ORDER + " LIMIT 1"),
    ("最高分项目有哪些？", _ORDER),
    (_RANK, _RANKED.replace("r.pos=1", "r.code=1")),
    (_RANK, _RANKED.replace("r.pos=1", "r.pos=1 OR r.points=3")),
    (_RANK, _RANKED.replace("r.pos=1", "other.pos=1")),
    (_RANK, "SELECT dept, max(points) FROM items GROUP BY dept"),
    (_RANK, "SELECT * FROM items a WHERE points=(SELECT max(points) FROM items WHERE dept=a.dept)"),
])
def test_no_verdict_for_uncertain_or_different_rank_requirements(question, sql):
    assert "keep_ties" not in _evidence(sql, question)


@pytest.mark.parametrize("day", ["DATE(i.created)", "CAST(i.created AS DATE)"])
@pytest.mark.parametrize("dialect", ["mysql", "sqlite"])
def test_calendar_day_must_not_output_an_arbitrary_timestamp(day, dialect):
    select = f"SELECT i.created AS day_key, COUNT(*) FROM items i GROUP BY {day}"
    assert _evidence(select, _DAY, dialect)["day_output"] is False
    assert _evidence(select.replace("i.created AS day_key", day + " AS day_key"), _DAY, dialect)["day_output"]
    assert "day_output" not in _evidence(select + ", i.created", _DAY, dialect)
    assert "day_output" not in _evidence(select.replace("i.created AS day_key", "MIN(i.created)"), _DAY, dialect)


def test_incorrect_grain_enters_feedback_without_using_business_rows():
    schema = dict(tables=[dict(table_name="items")], columns=[
        dict(table_name="items", column_name=c, column_type="INT") for c in ["dept", "code", "points"]
    ])

    def check(sql):
        return audit(QueryPlan.from_question(_RANK), dict(sql=sql, validation={"valid": True}), schema,
                     "mysql", ["items"], [], [], 2000)
    before = check(_ORDER + " LIMIT 1")
    assert "keep_ties" in before.missing
    assert any("并列" in s for s in before.guidance())
    assert "keep_ties" in check(_RANKED).covered


_BAD = "SELECT t.team,COUNT(*) FROM teams t GROUP BY t.team HAVING COUNT(*) > 1\nGROUP BY t.team"


def test_duplicate_trailing_group_is_discarded_only_and_never_authorized():
    for independent in (False, True):
        assert not authorized_draft(_BAD, "mysql", ["teams"], [], [], 2000, independent=independent)
    assert disposable_drafts(_BAD, "mysql", ["teams"], [], [], 2000)
    assert not disposable_drafts(_BAD, "mysql", ["other"], [], [], 2000)
    assert not disposable_drafts(_BAD, "mysql", ["teams"], [], ["teams"], 2000)
    assert not disposable_drafts(_BAD, "mysql", ["teams"], [], [], 12)


@pytest.mark.parametrize("draft", [
    _BAD.replace(" FROM teams", " FROM hidden"),
    _BAD.replace("HAVING", "HAVING EXISTS (SELECT 1 FROM other) AND"),
    _BAD.replace("HAVING COUNT(*) > 1", ""),
    _BAD.replace("t.team HAVING", "t.id HAVING"),
    _BAD.replace(" FROM", " /* test */ FROM"),
    _BAD.replace(" FROM", " INTO dumpfile 'test' FROM"),
    _BAD + ", t.id", _BAD + "; DELETE FROM teams", _BAD + " FOR UPDATE", _BAD + " UNION SELECT 1,2",
])
def test_invalid_or_unknown_scope_prevents_reconstruction(draft):
    assert not disposable_drafts(draft, "mysql", ["teams"], [], [], 2000)
