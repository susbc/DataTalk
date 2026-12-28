"""仅对明确的排名、子查询作用域、互补类别和枚举条件做局部修正。"""
from contextlib import closing
import sqlite3

import pytest

from core.sql.series_repair import repair_series


def catalog(**overrides):
    fields = {
        "badge": ("会员编号", "INT"),
        "campus": ("校区", "TEXT"),
        "gpa_score": ("评估分", "INTEGER"),
        "joined": ("报名时间", "DATETIME"),
        "expires": ("到期时间，NULL表示永久", "DATETIME"),
        "kind": ("类别：7-学生 8-教师 9-职员", "TINYINT"),
        "active": ("有效", "TINYINT"),
    }
    columns = []
    for name, (label, datatype) in fields.items():
        field = dict(table_name="members", column_name=name, column_comment=label,
                     column_type=datatype, is_nullable=name == "expires", is_primary_key=name == "badge")
        field.update(overrides.get(name, {}))
        columns.append(field)
    return {"columns": columns}


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("""
            CREATE TABLE members (
                badge INT PRIMARY KEY, campus TEXT, gpa_score INT, joined DATETIME,
                expires DATETIME, kind INT, active INT
            );
            INSERT INTO members VALUES
              (11,'A',10,'2025-01-02',NULL,7,1),
              (12,'A',10,'2025-01-02','2001-04-01',8,1),
              (13,'A',4,'2025-01-03','2099-04-01',9,1),
              (14,'A',99,'2025-01-01',NULL,7,0),
              (21,'B',9,'2025-01-03',NULL,7,1),
              (22,'B',4,'2025-01-01',NULL,8,1),
              (23,'B',9,'2025-01-02',NULL,7,1),
              (31,'C',8,'2025-01-01','2003-05-01',9,1);
            CREATE TABLE banned (badge INT);
            INSERT INTO banned VALUES (12), (31);
        """)
        yield conn


TOP = "SELECT badge FROM members WHERE active=1 ORDER BY gpa_score DESC, badge LIMIT 1"
TOP_Q = "评估分最高的是谁？返回所有并列人员。"
TIER = "SELECT badge, gpa_score FROM members WHERE active=1 ORDER BY gpa_score DESC LIMIT 1 OFFSET 1"
TIER_Q = "按评估分从高到低，第二个不同的评估分是多少？返回该分数的全部会员。"
FIRST = """
    SELECT m.campus, m.badge FROM members m WHERE m.active = 1
    ORDER BY m.joined ASC, m.badge ASC LIMIT 1
"""
FIRST_Q = "按校区取报名时间最早的一条，同一时刻取会员编号最小的。"
PEAK = """
    SELECT campus, badge, gpa_score FROM members WHERE active = 1
    GROUP BY campus, gpa_score HAVING COUNT(badge) >= 2
    ORDER BY campus, gpa_score DESC
"""
PEAK_Q = "在相同校区中找出并列或独享最高 GPA 分的会员，只要人数至少为 2 的组。"
PER_GROUP = """
    SELECT m.campus, m.badge, m.gpa_score FROM members m
    WHERE m.active=1 AND NOT EXISTS (SELECT 1 FROM banned b WHERE b.badge=m.badge)
    GROUP BY m.campus, m.badge, m.gpa_score ORDER BY m.campus, m.gpa_score DESC
"""
PER_GROUP_Q = "按校区找出评估分最高的会员，并列都保留。"
MEAN = """
    SELECT campus, badge, gpa_score FROM members WHERE active=1 AND gpa_score >
    (SELECT AVG(gpa_score) FROM members WHERE campus=members.campus AND active=1)
"""
MEAN_Q = "找出评估分高于本校区平均值的会员。"
DURATION = """
    SELECT campus, SUM(CASE WHEN expires IS NULL THEN 1 ELSE 0 END) AS forever_count,
    SUM(CASE WHEN expires IS NOT NULL AND expires > DATE(NOW()) THEN 1 ELSE 0 END) AS dated_count
    FROM members WHERE active=1 GROUP BY campus
"""
DURATION_Q = "按校区列出永久会员数和有到期时间的会员数。"
ENUM = "SELECT campus, COUNT(*) FROM members WHERE active=1 GROUP BY campus"
ENUM_Q = "统计各校区的非学生类会员人数。"


@pytest.mark.parametrize("sql,question,expected", [
    (TOP, TOP_Q, [(11,), (12,)]),
    (TIER, TIER_Q, [(21, 9), (23, 9)]),
    (FIRST, FIRST_Q, [("A", 11), ("B", 22), ("C", 31)]),
    (PEAK, PEAK_Q, [("A", 11, 10), ("A", 12, 10), ("B", 21, 9), ("B", 23, 9)]),
    (PER_GROUP, PER_GROUP_Q, [("A", 11, 10), ("B", 21, 9), ("B", 23, 9)]),
    (MEAN, MEAN_Q, [("A", 11, 10), ("A", 12, 10), ("B", 21, 9), ("B", 23, 9)]),
    (DURATION, DURATION_Q, [("A", 1, 2), ("B", 3, 0), ("C", 0, 1)]),
    (ENUM, ENUM_Q, [("A", 2), ("B", 1), ("C", 1)]),
])
def test_metric_repairs_produce_expected_rows_and_are_idempotent(db, sql, question, expected):
    updated, notes = repair_series(sql, "mysql", catalog(), question)
    assert len(notes) == 1
    assert sorted(db.execute(updated).fetchall()) == expected
    assert repair_series(updated, "mysql", catalog(), question) is None


def test_minimum_group_size_counts_members_not_ties(db):
    db.execute("UPDATE members SET gpa_score = 2 WHERE badge IN (11, 21)")
    fixed, _ = repair_series(PEAK, "mysql", catalog(), PEAK_Q)
    assert sorted(db.execute(fixed).fetchall()) == [("A", 12, 10), ("B", 23, 9)]


@pytest.mark.parametrize("sql,question", [
    (TOP, "评估分最高的会员只取一个，列出所有并列人员的示例。"),
    (TOP, "每个校区评估分最高的会员，所有并列都列出。"),
    (TOP, "找出评估分最高的会员。"),
    (TOP.replace("DESC", "ASC"), TOP_Q),
    (TOP.replace("LIMIT 1", "LIMIT 2"), TOP_Q),
    (TOP.replace("active=1", "active=1 OR kind=7"), TOP_Q),
    (TOP.replace("badge FROM", "badge AS id FROM"), TOP_Q),
    (TOP + "; SELECT 1", TOP_Q),
    (TOP + " /* keep */", TOP_Q),
    (TOP, "已有 SQL，" + TOP_Q),
    (TIER, TIER_Q.replace("第二个", "第三个")),
    (TIER, TIER_Q.replace("不同的", "")),
    (TIER, TIER_Q.replace("从高到低", "从低到高")),
    (FIRST, FIRST_Q.replace("最小", "最大")),
    (FIRST, FIRST_Q.replace("按校区", "全体")),
    (FIRST.replace("joined ASC", "joined DESC"), FIRST_Q),
    (PEAK, PEAK_Q.replace("GPA", "ABC")),
    (PEAK, PEAK_Q.replace("2", "3")),
    (PEAK.replace("COUNT(badge)", "COUNT(DISTINCT campus)"), PEAK_Q),
    (PER_GROUP, PER_GROUP_Q.replace("并列都保留", "只取一人")),
    (PER_GROUP.replace("m.badge, m.gpa_score ORDER", "m.gpa_score ORDER"), PER_GROUP_Q),
    (MEAN, "找出评估分高于全部会员平均值的会员。"),
    (MEAN.replace("members.campus", "campus"), MEAN_Q),
    (MEAN.replace("AND active=1)", "AND active=0)"), MEAN_Q),
    (MEAN.replace("AVG(gpa_score)", "AVG(badge)"), MEAN_Q),
    (DURATION, DURATION_Q + "只看未过期的记录。"),
    (DURATION.replace("DATE(NOW())", "'2027-01-01'"), DURATION_Q),
    (DURATION.replace("THEN 1", "THEN 2"), DURATION_Q),
    (ENUM, "按校区统计非学生类和非教师类会员人数。"),
    (ENUM, "按校区统计非学生类除外的会员人数。"),
    (ENUM, "按校区统计非访客类会员人数。"),
    (ENUM.replace("active=1", "kind=7"), ENUM_Q),
])
def test_other_semantics_and_unsupported_shapes_are_untouched(sql, question):
    assert repair_series(sql, "mysql", catalog(), question) is None


@pytest.mark.parametrize("sql,question,overrides", [
    (TOP, TOP_Q, {"gpa_score": {"is_nullable": True}}),
    (PEAK, PEAK_Q, {"badge": {"is_primary_key": False}}),
    (FIRST, FIRST_Q, {"badge": {"is_primary_key": False}}),
    (PER_GROUP, PER_GROUP_Q, {"badge": {"is_primary_key": False}}),
    (DURATION, DURATION_Q, {"expires": {"column_comment": "到期时间"}}),
    (MEAN, MEAN_Q, {"campus": {"column_comment": "区域"}}),
    (ENUM, ENUM_Q, {"kind": {"column_comment": "类别：7-学生 8-学生"}}),
    (ENUM, ENUM_Q, {"kind": {"column_comment": "类别：7-学生 7-教师"}}),
    (ENUM, ENUM_Q, {"kind": {"column_type": "VARCHAR"}}),
    (ENUM, ENUM_Q, {"kind": {"is_nullable": True}}),
    (ENUM, ENUM_Q, {"active": {"column_comment": "类型：1-学生 2-其他"}}),
])
def test_rewrites_require_unambiguous_metadata(sql, question, overrides):
    assert repair_series(sql, "mysql", catalog(**overrides), question) is None


_LATEST = """SELECT m.badge, e.points FROM members m JOIN exams e ON m.badge=e.badge
WHERE e.is_deleted=0 AND m.active=1 AND e.taken=(
    SELECT MAX(s.taken) FROM exams s WHERE s.badge=m.badge AND s.is_deleted=0)
GROUP BY e.points, m.badge ORDER BY e.serial DESC LIMIT 1"""
_REQUEST = "每个会员编号取最近一条未删除成绩，并列取考试编号最大的。只要未删除且有成绩的在籍会员。"


def _exam_catalog():
    schema = catalog()
    for table, name, label, kind in (
        ("members", "is_deleted", "删除：0-未删 1-已删", "INTEGER"),
        ("exams", "serial", "考试编号", "INT"), ("exams", "badge", "会员编号", "INT"),
        ("exams", "points", "分数", "INT"), ("exams", "taken", "考试时间", "DATETIME"),
        ("exams", "is_deleted", "删除标记", "INTEGER"),
    ):
        schema["columns"].append(dict(table_name=table, column_name=name, column_type=kind,
                                      column_comment=label, is_nullable=False, is_primary_key=name == "serial"))
    return schema


def test_latest_per_member_keeps_only_the_maximum_serial_for_tied_dates():
    sql, notes = repair_series(_LATEST, "mysql", _exam_catalog(), _REQUEST)
    assert "is_deleted" in notes[0]
    assert repair_series(sql, "mysql", _exam_catalog(), _REQUEST) is None
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("""
            CREATE TABLE members(badge INT PRIMARY KEY, active INT, is_deleted INT);
            CREATE TABLE exams(serial INT PRIMARY KEY, badge INT, points INT, taken DATETIME, is_deleted INT);
            INSERT INTO members VALUES (1,1,0),(2,1,0),(3,1,1),(4,0,0);
            INSERT INTO exams VALUES (1,1,80,'2026-01-02',0),(2,1,85,'2026-01-02',0),
              (3,1,90,'2026-01-03',1),(4,1,75,'2026-01-01',0),(5,2,88,'2026-01-01',0),
              (6,3,91,'2026-01-01',0),(7,4,92,'2026-01-01',0);
        """)
        assert sorted(conn.execute(sql)) == [(1, 85), (2, 88)]


@pytest.mark.parametrize("old,new", [
    ("s.is_deleted=0", "s.is_deleted=1"), ("m.active=1", "m.is_deleted=1"),
    ("GROUP BY e.points,", "GROUP BY"), ("DESC", "ASC"), ("LIMIT 1", "LIMIT 2"),
    ("s.badge=m.badge", "s.badge=m.active"), ("MAX", "MIN"), ("JOIN", "LEFT JOIN"),
])
def test_latest_per_member_requires_equal_scopes_and_unambiguous_order(old, new):
    assert repair_series(_LATEST.replace(old, new), "mysql", _exam_catalog(), _REQUEST) is None


def test_latest_per_member_requires_a_unique_tiebreaker_and_explicit_request():
    schema = _exam_catalog()
    assert repair_series(_LATEST, "mysql", schema, _REQUEST.replace("考试编号", "分数")) is None
    next(c for c in schema["columns"] if c["column_name"] == "serial")["is_primary_key"] = False
    assert repair_series(_LATEST, "mysql", schema, _REQUEST) is None


_VISIT_MONTHS = """SELECT a.reader_no FROM visits AS a WHERE a.dt LIKE '202502%'
INTERSECT SELECT b.reader_no FROM visits AS b WHERE b.dt LIKE '202509%'"""
_VISIT_QUESTION = "按 dt 查 2025 年 2 月和 9 月两个月都有来访的读者编号"


def _visit_catalog(**date_meta):
    return {"columns": [
        {"table_name": table, "column_name": field, "column_type": kind,
         **(date_meta if field == "dt" else {})}
        for table in ("visits", "loans")
        for field, kind in (("reader_no", "INT"), ("branch_no", "INT"), ("dt", "STRING"))
    ]}


@pytest.mark.parametrize("months", [("202502", "202509"), ("202509", "202502")])
def test_month_intersection_covers_iso_compact_and_mixed_dates(months):
    left, right = _VISIT_MONTHS.split("INTERSECT")
    sql = left.replace("202502", months[0]) + "INTERSECT" + right.replace("202509", months[1])
    result, notes = repair_series(sql, "hive", _visit_catalog(), _VISIT_QUESTION)
    assert notes and repair_series(result, "hive", _visit_catalog(), _VISIT_QUESTION) is None
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("""
            CREATE TABLE visits(reader_no INTEGER, dt TEXT);
            INSERT INTO visits VALUES (1,'2025-02-03'),(1,'2025-09-15'),
              (2,'20250228'),(2,'20250901'),(3,'2025-02-10'),(3,'20250921'),(3,'20250921'),
              (4,'20250215'),(4,'2024-09-18'),(5,'20250921'),(5,NULL),(6,'2025-09-01');
        """)
        assert sorted(conn.execute(result)) == [(1,), (2,), (3,)]


@pytest.mark.parametrize("old,new", [
    ("visits AS b", "loans AS b"), ("b.reader_no", "b.branch_no"),
    ("202509", "202510"), ("202509", "202502"), ("202509", "202409"),
    ("INTERSECT", "UNION"), ("INTERSECT", "EXCEPT"), ("INTERSECT", "INTERSECT ALL"),
    ("202502%", "20250201%"), ("202502%'", "202502%' AND a.branch_no=1"),
])
def test_month_intersection_requires_same_table_output_and_requested_pair(old, new):
    sql = _VISIT_MONTHS.replace(old, new)
    assert repair_series(sql, "hive", _visit_catalog(), _VISIT_QUESTION) is None


@pytest.mark.parametrize("question", [
    _VISIT_QUESTION.replace("两个月都有", "两个月至少有一次"),
    _VISIT_QUESTION.replace("dt", "到访日期"),
    _VISIT_QUESTION.replace("9 月", "13 月"),
    _VISIT_QUESTION + "，只匹配 YYYYMMDD 格式",
])
def test_month_intersection_requires_explicit_shared_months_and_date_field(question):
    assert repair_series(_VISIT_MONTHS, "hive", _visit_catalog(), question) is None


@pytest.mark.parametrize("meta", [
    {"column_type": "DATE"}, {"column_type": None}, {"column_comment": "分区日期 YYYYMMDD"},
])
def test_month_intersection_requires_string_date_without_known_format(meta):
    assert repair_series(_VISIT_MONTHS, "hive", _visit_catalog(**meta), _VISIT_QUESTION) is None
