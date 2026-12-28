"""跨实体错接只能在唯一的、相互印证的字段路径上展开。"""

import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest
from sqlglot import parse_one

from core.sql.column_binding import validate_column_bindings
from core.sql.path_repair import repair_path
from core.sql.validator import is_safe_read_query, validate_query_scope

TOTALS = """SELECT c.district_code, p.course_id, COUNT(DISTINCT c.campus_code) AS campuses
    FROM campus_info c JOIN registration r ON c.campus_code = r.student_id
    JOIN course_info p ON r.course_id = p.course_id
    GROUP BY c.district_code, p.course_id HAVING COUNT(DISTINCT c.campus_code) > 0"""
DETAIL = """SELECT c.campus_name, r.registration_id, p.course_name, r.fee
    FROM registration r JOIN campus_info c ON r.student_id = c.student_id
    JOIN course_info p ON r.course_id = p.course_id
    WHERE r.fee >= 20 ORDER BY r.fee DESC, r.registration_id ASC"""
RANKED = """SELECT c.district_code, p.course_id, p.course_name, COUNT(DISTINCT c.student_id) AS n
    FROM campus_info c JOIN registration r
    ON c.campus_code = (SELECT campus_code FROM student_info WHERE student_id=r.student_id LIMIT 1)
    JOIN course_info p ON r.course_id = p.course_id
    WHERE c.district_code IS NOT NULL
    GROUP BY c.district_code, p.course_id, p.course_name
    ORDER BY c.district_code, n DESC, p.course_id ASC LIMIT 1"""
WINNER = """WITH ranked AS (
    SELECT c.campus_name, r.registration_id, c.student_name, r.fee,
    ROW_NUMBER() OVER (PARTITION BY c.campus_name ORDER BY r.fee DESC, r.registration_id ASC) AS pos
    FROM campus_info c JOIN student_info s ON c.campus_code=s.campus_code AND c.ds=s.ds
    JOIN registration r ON s.student_id=r.student_id AND c.ds=r.ds WHERE s.student_id IS NOT NULL)
    SELECT campus_name, registration_id, student_name, fee FROM ranked WHERE pos=1"""
LOCATION = "按学员所在校区"
RANK_QUESTION = "每个辖区报名人数最多的课程，并列时取课程 ID 最小的，按学员所在校区确定辖区。"
WIN_QUESTION = (
    "各校区报名金额第一名的登记，同额取登记 ID 最小的。返回校区名称、登记ID、学员姓名和费用。"
)


@pytest.fixture
def schema():
    tables = {
        "campus_info": ["campus_code", "district_code", "campus_name", "ds"],
        "student_info": ["student_id", "student_name", "campus_code", "ds"],
        "registration": ["registration_id", "student_id", "course_id", "fee", "ds"],
        "course_info": ["course_id", "course_name"],
        "dwd_student": ["student_id", "campus_code"],
        "snapshot_student": ["student_id", "campus_code"],
        "dim_student": ["student_id", "campus_code"],
    }
    labels = {
        "student_id": "学员ID",
        "campus_code": "校区编码",
        "district_code": "辖区编码",
        "campus_name": "校区名称",
        "student_name": "学员姓名",
        "course_id": "课程ID",
        "registration_id": "登记ID",
        "fee": "报名金额",
    }
    return {
        "tables": [{"table_name": name} for name in tables],
        "columns": [
            dict(
                table_name=name,
                column_name=k,
                column_type="TEXT" if k.endswith("name") else "INT",
                column_comment=labels.get(k, ""),
            )
            for name, cols in tables.items()
            for k in cols
        ],
    }


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE campus_info(campus_code INT PRIMARY KEY, district_code INT, campus_name TEXT, ds INT);
            CREATE TABLE student_info(student_id INT PRIMARY KEY, student_name TEXT, campus_code INT, ds INT);
            CREATE TABLE registration(registration_id INT PRIMARY KEY, student_id INT, course_id INT, fee INT, ds INT);
            CREATE TABLE course_info(course_id INT PRIMARY KEY, course_name TEXT);
            INSERT INTO campus_info VALUES (10,1,'A',1), (20,1,'B',2), (30,2,'C',1), (40,2,'D',2);
            INSERT INTO student_info VALUES (1,'X',10,2),(2,'Y',20,1),(3,'Z',30,2);
            INSERT INTO registration VALUES (10,1,5,10,2), (11,1,5,40,3), (12,1,6,40,4),
                (13,2,6,30,4), (14,3,6,18,3), (15,3,5,20,4);
            INSERT INTO course_info VALUES (5,'art'),(6,'music');
        """)
        yield db


@pytest.mark.parametrize("dialect", ["sqlite", "mysql", "hive"])
def test_crossed_keys_preserve_group_and_having(schema, db, dialect):
    question = LOCATION + "统计各辖区每门课程的不同校区数量。"
    original = deepcopy(schema)
    assert db.execute(TOTALS).fetchall() == []
    fixed, notes = repair_path(TOTALS, dialect, schema, question)
    assert schema == original
    assert "student_info" in notes[0] and "campus_code" in notes[0] and "student_id" in notes[0]
    assert sorted(db.execute(fixed)) == [(1, 5, 1), (1, 6, 2), (2, 5, 1), (2, 6, 1)]
    assert not validate_column_bindings(fixed, schema, dialect)
    assert is_safe_read_query(fixed, dialect)
    assert not validate_query_scope(fixed, blocked_tables=["student_info"], dialect=dialect)[
        "valid"
    ]
    assert repair_path(fixed, dialect, schema, question) is None
    before, after = (parse_one(sql, read=dialect) for sql in (TOTALS, fixed))
    for key in ("expressions", "group", "having"):
        assert before.args[key] == after.args[key]


def test_missing_field_keeps_filter_and_order(schema, db):
    assert validate_column_bindings(DETAIL, schema, "sqlite")
    fixed, _ = repair_path(DETAIL, "sqlite", schema, LOCATION + "列出报名金额至少 20 的课程。")
    assert db.execute(fixed).fetchall() == [
        ("A", 11, "art", 40),
        ("A", 12, "music", 40),
        ("B", 13, "music", 30),
        ("C", 15, "art", 20),
    ]


@pytest.mark.parametrize("dialect", ["sqlite", "mysql", "hive"])
def test_ranking_counts_distinct_students_and_breaks_ties_in_each_group(schema, db, dialect):
    fixed, notes = repair_path(RANKED, dialect, schema, RANK_QUESTION)
    assert len(notes) == 2 and "r.student_id" in notes[1]
    assert "LIMIT" not in fixed and "ROW_NUMBER()" in fixed
    assert sorted(db.execute(fixed)) == [(1, 6, "music", 2), (2, 5, "art", 1)]
    assert not validate_column_bindings(fixed, schema, dialect)


@pytest.fixture
def nullable_district(schema, db):
    next(c for c in schema["columns"] if c["column_name"] == "district_code")["is_nullable"] = True
    db.executescript("""
        INSERT INTO campus_info VALUES (50,NULL,'E',1),(60,NULL,'F',1);
        INSERT INTO student_info VALUES (4,'L',50,1),(5,'M',60,1);
        INSERT INTO registration VALUES (16,4,6,30,1),(17,5,5,40,1),(18,4,6,50,1);
    """)
    return schema


@pytest.mark.parametrize("dialect", ["sqlite", "hive", "mysql"])
@pytest.mark.parametrize(
    "question",
    [
        RANK_QUESTION,
        "各辖区学员报名人数最高的课程是哪门？人数相同选课程编号最小的。按校区统计，只列有报名的辖区。",
        "每个辖区不同学员数最多的课程，并列按课程ID升序。按校区统计，展示所有辖区的结果。",
    ],
)
def test_unrequested_filter_preserves_one_null_group_and_ranks_it(
    nullable_district, db, dialect, question
):
    fixed, notes = repair_path(RANKED, dialect, nullable_district, question)
    assert "空值组" in notes[-1] and "c.district_code" in notes[-1]
    assert "IS NULL" not in fixed.upper()
    assert set(db.execute(fixed)) == {(1, 6, "music", 2), (2, 5, "art", 1), (None, 5, "art", 1)}


@pytest.mark.parametrize(
    "extra",
    [
        "只统计非空辖区。",
        "辖区编码不为空。",
        "只列已知辖区。",
        "限制为明确的辖区。",
        "只看有效地域。",
        "辖区编码去空。",
        "不计算缺失的地域。",
        "仅列有辖区编码的学员。",
        "仅计能确定辖区的报名。",
        "过滤未知地域。",
        "辖区编码 IS NOT NULL。",
        "辖区编码不为ＮＵＬＬ。",
        "辖区编码必须填写。",
        "辖区编码必须提供。",
        "只统计填了辖区编码的学员。",
        "只算能查到辖区的记录。",
        "只看辖区编码不缺的记录。",
        "只看辖区信息齐备的记录。",
        "辖区编码有内容的才算。",
        "辖区编码有记录的才算。",
        "辖区编码不等于 ''。",
        "辖区编码 <> ''。",
        "辖区编码 != ''。",
        "辖区编码不为“”。",
    ],
)
def test_explicit_null_exclusion_keeps_group_filter(nullable_district, db, extra):
    fixed, notes = repair_path(RANKED, "sqlite", nullable_district, RANK_QUESTION + extra)
    assert len(notes) == 2
    assert sorted(db.execute(fixed)) == [(1, 6, "music", 2), (2, 5, "art", 1)]


@pytest.mark.parametrize(
    "label,question",
    [
        ("省份", "各省购买人数居首的课程，同分取课程编号较小的。按学员校区统计。"),
        ("省", "按省份统计去重买家数，排名第一的课程，同分优先课程ID最小的。按学员校区统计。"),
        ("地区", "每一地区的不同购买者最多的课程，并列选课程编号较小的。按学员校区统计。"),
        ("城市", "分城市看不重复的买家数最高的课程，人数相同用课程编码升序。按学员校区统计。"),
    ],
)
def test_region_and_top_buyer_synonyms_need_explicit_tiebreak(
    nullable_district, db, label, question
):
    meta = next(c for c in nullable_district["columns"] if c["column_name"] == "district_code")
    meta["column_comment"] = label + "编码"
    fixed, notes = repair_path(RANKED, "sqlite", nullable_district, question)
    assert "空值组" in notes[-1]
    assert set(db.execute(fixed)) == {(1, 6, "music", 2), (2, 5, "art", 1), (None, 5, "art", 1)}


@pytest.mark.parametrize(
    "question",
    [
        "各省购买人数居首的课程，同分取学员编号最小的。",
        "各城市购买人数居首的课程，同分取课程编号最小的。",
        "各省购买人数居首的课程，同分取课程编号最大的。",
        "各省购买人数居首的课程，同分取课程编号最小的，同分全都保留。",
        "各省购买人数居首的课程，同分取课程编号最小的，统计全局。",
        "各省购买人数居首的课程，同分取课程编号最小的，不去重。",
        "各省销售额最高的课程及去重买家数，同分取课程编号最小的。",
        "每个省份下单人数最多的课程，并列不要取课程编号最小的。",
    ],
)
def test_region_synonyms_do_not_override_conflicting_intent(nullable_district, question):
    meta = next(c for c in nullable_district["columns"] if c["column_name"] == "district_code")
    meta["column_comment"] = "省份编码"
    assert repair_path(RANKED, "sqlite", nullable_district, question + "按学员校区统计。") is None


@pytest.mark.parametrize("metadata", [{}, {"is_nullable": False}, {"is_nullable": "true"}])
def test_nullable_must_be_confirmed_by_catalog(schema, metadata):
    next(c for c in schema["columns"] if c["column_name"] == "district_code").update(metadata)
    fixed, notes = repair_path(RANKED, "sqlite", schema, RANK_QUESTION)
    assert len(notes) == 2 and "IS NULL" in fixed.upper()


@pytest.mark.parametrize(
    "predicate",
    [
        "c.district_code IS NOT NULL AND r.fee >= 20",
        "c.district_code IS NOT NULL AND c.district_code <> ''",
        "((c.district_code IS NOT NULL) AND (r.fee > 10 AND r.fee < 30))",
        "NOT (c.district_code IS NULL AND r.fee > 30)",
        "c.district_code != ''",
        "r.fee IS NOT NULL",
        "p.course_id IS NOT NULL",
        "c.district_code IS NULL",
        "c.district_code != 2",
    ],
)
def test_other_predicates_are_never_removed(nullable_district, predicate):
    original = RANKED.replace("c.district_code IS NOT NULL", predicate)
    fixed, notes = repair_path(original, "sqlite", nullable_district, RANK_QUESTION)
    inner = parse_one(fixed, read="sqlite").args["from_"].this.this
    assert len(notes) == 2
    assert inner.args["where"] == parse_one(original, read="sqlite").args["where"]


@pytest.mark.parametrize(
    "predicate",
    [
        "c.district_code IS NOT NULL OR r.fee = 50",
        "NOT ((c.district_code IS NULL) OR r.fee < 30)",
        "c.district_code IS NOT NULL AND r.fee = (SELECT MAX(fee) FROM registration)",
    ],
)
def test_complex_filters_abort_repair(nullable_district, predicate):
    original = RANKED.replace("c.district_code IS NOT NULL", predicate)
    assert repair_path(original, "sqlite", nullable_district, RANK_QUESTION) is None


def test_correct_projection_in_ranked_detail_without_unrequested_same_day_filter(schema, db):
    assert db.execute(WINNER.replace("c.student_name", "s.student_name")).fetchall() == []
    fixed, notes = repair_path(WINNER, "sqlite", schema, WIN_QUESTION)
    assert "s.student_name" in notes[0] and "ds" in notes[1]
    assert sorted(db.execute(fixed)) == [("A", 11, "X", 40), ("B", 13, "Y", 30), ("C", 15, "Z", 20)]


@pytest.mark.parametrize(
    "variant",
    [
        "tenant",
        "role",
        "conflicting_type",
        "unknown_type",
        "conflicting_label",
        "relationship",
        "database",
        "multiple",
        "snapshots_only",
        "polymorphic",
        "has_key",
    ],
)
def test_ambiguous_or_untrusted_paths_are_left_alone(schema, variant):
    cols = schema["columns"]
    student = next(
        c for c in cols if c["table_name"] == "student_info" and c["column_name"] == "student_id"
    )
    if variant in ("tenant", "role", "has_key"):
        key = {"tenant": "tenant_id", "role": "second_student_id", "has_key": "campus_code"}[
            variant
        ]
        cols.append(dict(student, table_name="registration", column_name=key))
    elif variant == "conflicting_type":
        student["column_type"] = "STRING"
    elif variant == "unknown_type":
        del student["column_type"]
    elif variant == "conflicting_label":
        student["column_comment"] = "助教ID"
    elif variant == "relationship":
        schema["relationships"] = [
            dict(from_table="registration", to_table="student_info", extra_condition="s.active=1")
        ]
    elif variant == "database":
        schema["database_name"] = "prod"
        student["database_name"] = "archive"
    elif variant == "multiple":
        schema["tables"].append(dict(table_name="student"))
        cols.extend(
            [dict(c, table_name="student") for c in cols if c["table_name"] == "student_info"]
        )
    elif variant == "snapshots_only":
        schema["tables"].pop(1)
    elif variant == "polymorphic":
        student["type_discriminator"] = "entity_type"
    assert repair_path(TOTALS, "sqlite", schema, LOCATION) is None


@pytest.mark.parametrize(
    "sql,question",
    [
        (TOTALS, "根据校区统计"),
        (TOTALS, LOCATION + "且两编号相等"),
        (TOTALS.replace("JOIN registration", "LEFT JOIN registration"), LOCATION),
        (TOTALS.replace("r.student_id", "r.student_id AND c.ds = r.ds"), LOCATION),
        (TOTALS.replace("campus_info", "archive.campus_info"), LOCATION),
        (TOTALS + "; SELECT 1", LOCATION),
        (RANKED, RANK_QUESTION.replace("每个辖区", "全局")),
        (RANKED, RANK_QUESTION.replace("人数最多", "金额最高")),
        (RANKED, RANK_QUESTION.replace("最小", "最大")),
        (RANKED.replace("p.course_id ASC", "p.course_id DESC"), RANK_QUESTION),
        (
            RANKED.replace("student_id=r.student_id", "student_id=r.student_id AND ds=5"),
            RANK_QUESTION,
        ),
        (WINNER, WIN_QUESTION + "仅考虑同日记录。"),
        (WINNER.replace("c.ds=r.ds", "c.ds=r.ds AND r.fee>0"), WIN_QUESTION),
        (WINNER.replace("c.ds=r.ds", "r.fee>0"), WIN_QUESTION),
        (WINNER.replace("c.student_name", "s.student_name"), WIN_QUESTION),
    ],
)
def test_explicit_constraints_and_unsupported_shapes_never_guess(schema, sql, question):
    assert repair_path(sql, "sqlite", schema, question) is None


@pytest.mark.parametrize("metadata", [dict(column_comment="有效日期"), dict(is_partition_key=True)])
def test_ranked_join_preserves_temporal_relationships(schema, metadata):
    next(c for c in schema["columns"] if c["column_name"] == "ds").update(metadata)
    assert repair_path(WINNER, "sqlite", schema, WIN_QUESTION) is None


TWO_CTES = """WITH tally AS (
    SELECT c.district_code, c.course_id, COUNT(DISTINCT r.student_id) AS buyers
    FROM campus_info c JOIN registration r ON c.campus_code = r.student_id
    WHERE c.district_code IS NOT NULL
    GROUP BY c.district_code, c.course_id),
    positions AS (SELECT *, ROW_NUMBER() OVER (
        PARTITION BY district_code ORDER BY buyers DESC, course_id ASC) AS pos FROM tally)
    SELECT x.district_code, x.course_id, p.course_name, x.buyers
    FROM positions x JOIN course_info p ON x.course_id = p.course_id WHERE x.pos = 1"""
CTE_QUESTION = "按校区划分地区，各地区去重买家数量最大的课程，若同分选课程编号较小的。给出地区编码、课程名称和购买人数。"


@pytest.fixture
def buyer_schema(nullable_district):
    for col in nullable_district["columns"]:
        label = {
            "district_code": "地区编码",
            "student_id": "用户ID",
            "course_name": "课程名称",
        }.get(col["column_name"])
        if label:
            col["column_comment"] = label
    return nullable_district


@pytest.mark.parametrize("dialect", ["hive", "sqlite", "mysql"])
def test_ranked_ctes_only_change_inner_broken_path_and_group_owner(buyer_schema, db, dialect):
    assert validate_column_bindings(TWO_CTES, buyer_schema, dialect)
    before = parse_one(TWO_CTES, read=dialect)
    fixed, notes = repair_path(TWO_CTES, dialect, buyer_schema, CTE_QUESTION)
    after = parse_one(fixed, read=dialect)
    assert "student_info" in notes[0] and "r.course_id" in notes[1] and "空值组" in notes[2]
    assert not validate_column_bindings(fixed, buyer_schema, dialect)
    for name in ("from_", "expressions", "joins", "where"):
        assert before.args[name] == after.args[name]
    assert before.ctes[1] == after.ctes[1]
    assert after.ctes[0].this.selects[1].table == "r"
    assert after.ctes[0].this.args["group"].expressions == after.ctes[0].this.selects[:2]
    assert set(db.execute(fixed)) == {(1, 6, "music", 2), (2, 5, "art", 1), (None, 5, "art", 1)}
    assert repair_path(fixed, dialect, buyer_schema, CTE_QUESTION) is None


@pytest.mark.parametrize("extra", ["地区编码必须填写。", ""])
def test_ranked_ctes_keep_any_other_condition(buyer_schema, db, extra):
    sql = TWO_CTES if extra else TWO_CTES.replace("IS NOT NULL", "IS NOT NULL AND r.fee >= 20")
    fixed, notes = repair_path(sql, "sqlite", buyer_schema, CTE_QUESTION + extra)
    assert len(notes) == 2
    assert parse_one(fixed).ctes[0].this.args["where"] == parse_one(sql).ctes[0].this.args["where"]
    assert all(row[0] is not None for row in db.execute(fixed))


@pytest.mark.parametrize(
    "old,new",
    [
        ("JOIN registration", "LEFT JOIN registration"),
        ("JOIN course_info", "LEFT JOIN course_info"),
        ("= r.student_id", "= r.student_id AND c.ds = r.ds"),
        ("buyers DESC", "buyers ASC"),
        ("course_id ASC", "course_id DESC"),
        ("PARTITION BY district_code", "PARTITION BY course_id"),
        ("SELECT *, ROW_NUMBER()", "SELECT course_id, ROW_NUMBER()"),
        ("FROM tally)", "FROM tally WHERE buyers>1)"),
        ("COUNT(DISTINCT r.student_id)", "COUNT(r.student_id)"),
        ("r.student_id) AS buyers", "r.registration_id) AS buyers"),
        ("p.course_name", "p.course_id"),
        ("x.pos = 1", "x.pos = 2"),
        ("x.course_id = p.course_id", "x.district_code = p.course_id"),
        ("c.district_code, c.course_id", "c.district_code, r.course_id"),
    ],
)
def test_ranked_ctes_abort_when_role_or_grain_unproved(buyer_schema, old, new):
    assert old in TWO_CTES
    assert repair_path(TWO_CTES.replace(old, new), "sqlite", buyer_schema, CTE_QUESTION) is None


@pytest.mark.parametrize("extra", ["tenant_id", "second_student_id", "course_id"])
def test_ranked_ctes_must_not_infer_from_competing_or_scoped_keys(buyer_schema, extra):
    buyer_schema["columns"].append(
        dict(table_name="student_info", column_name=extra, column_type="INT")
    )
    assert repair_path(TWO_CTES, "sqlite", buyer_schema, CTE_QUESTION) is None


@pytest.mark.parametrize(
    "change",
    [
        ("地区", "城市"),
        ("买家数量最大", "金额最高"),
        ("较小", "较大"),
        ("校区", "区域"),
    ],
)
def test_ranked_ctes_must_follow_declared_question(buyer_schema, change):
    assert repair_path(TWO_CTES, "sqlite", buyer_schema, CTE_QUESTION.replace(*change)) is None
