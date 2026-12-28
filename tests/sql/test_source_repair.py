"""只有明确的资料取源要求和唯一明细链，才允许将宽表换成规范化来源。"""

import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest
from sqlglot import parse_one

from core.sql.source_repair import repair_source
from core.sql.validator import is_safe_read_query, validate_query_scope

QUESTION = "按会员注册网点看报名情况，类别名称取课程资料中的“手工”。只列有报名的网点，展示网点编码、网点名、不同会员数和收费总额。"
SQL = """SELECT b.branch_code, b.title, COUNT(DISTINCT w.member_id) AS members, SUM(w.fee) AS fees
    FROM branch_info b INNER JOIN signup_wide w ON b.branch_code=w.branch_code
    WHERE w.kind='手工'
    GROUP BY b.branch_code, b.title
    HAVING COUNT(DISTINCT w.member_id)>0
    ORDER BY b.branch_code DESC"""


@pytest.fixture
def schema():
    columns = {
        "branch_info": ["branch_code", "title"],
        "member_info": ["member_id", "branch_code"],
        "signup": ["signup_id", "member_id", "lesson_id", "fee"],
        "lesson_info": ["lesson_id", "kind"],
        "signup_wide": ["signup_id", "member_id", "branch_code", "lesson_id", "kind", "fee"],
        "dim_lesson": ["lesson_id", "kind"],
        "snapshot_member": ["member_id", "branch_code"],
        "ads_signup": ["signup_id", "member_id", "lesson_id", "fee"],
    }
    labels = {
        "branch_code": "网点编码",
        "title": "网点名称",
        "member_id": "会员ID",
        "signup_id": "报名ID",
        "lesson_id": "课程ID",
        "kind": "类别名称",
        "fee": "收费金额",
    }
    return {
        "tables": [
            dict(
                table_name=n,
                table_id=f"table:local:example:{'dwd' if n.endswith('_wide') else 'ods'}.{n}",
            )
            for n in columns
        ],
        "columns": [
            dict(
                table_name=n,
                column_name=c,
                column_type="DECIMAL(10, 2)" if c == "fee" else "STRING",
                column_comment=labels[c],
            )
            for n, cols in columns.items()
            for c in cols
        ],
    }


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE branch_info(branch_code TEXT PRIMARY KEY, title TEXT);
            CREATE TABLE member_info(member_id TEXT PRIMARY KEY, branch_code TEXT);
            CREATE TABLE signup(signup_id TEXT PRIMARY KEY, member_id TEXT, lesson_id TEXT, fee REAL);
            CREATE TABLE lesson_info(lesson_id TEXT PRIMARY KEY, kind TEXT);
            CREATE TABLE signup_wide(signup_id TEXT PRIMARY KEY, member_id TEXT, branch_code TEXT, lesson_id TEXT,kind TEXT,fee REAL);
            INSERT INTO branch_info VALUES ('A','同名'),('B','同名'),('C','没有报名');
            INSERT INTO member_info VALUES ('x','A'),('y','B'),('z','A');
            INSERT INTO signup VALUES ('1','x','s1',10),('2','x','s2',15),('3','y','s1',20),('4','z','s3',9);
            INSERT INTO lesson_info VALUES ('s1','手工'),('s2','手工'),('s3','摄影');
            INSERT INTO signup_wide VALUES ('1','x','A','s1','手工',10),('2','x','A','s2','手工',15),
                ('3','y','B','s1','手工',20),('4','z','A','s3','摄影',9);
        """)
        yield db


@pytest.mark.parametrize("dialect", ["sqlite", "hive", "mysql"])
@pytest.mark.parametrize("reverse", [False, True])
def test_current_attribute_and_member_profile_outweigh_stale_wide_table(
    schema, db, dialect, reverse
):
    sql = SQL
    if reverse:
        sql = sql.replace(
            "branch_info b INNER JOIN signup_wide w", "signup_wide w JOIN branch_info b"
        )
    original = deepcopy(schema)
    fixed, notes = repair_source(sql, dialect, schema, QUESTION)
    assert schema == original
    assert "member_info" in notes[0] and "lesson_info" in notes[0]
    assert "signup_wide" not in fixed and is_safe_read_query(fixed, dialect)
    assert repair_source(fixed, dialect, schema, QUESTION) is None
    left, right = (parse_one(x, read=dialect) for x in (sql, fixed))
    for clause in ("expressions", "group", "having", "order"):
        assert left.args[clause] == right.args[clause]
    assert left.args["where"].this.expression == right.args["where"].this.expression
    assert not validate_query_scope(fixed, dialect=dialect, blocked_tables=["lesson_info"])["valid"]
    before = [("B", "同名", 1, 20), ("A", "同名", 1, 25)]
    assert db.execute(sql).fetchall() == db.execute(fixed).fetchall() == before
    # 课程资料已变更，旧明细快照仍停留在原分类。
    db.execute("UPDATE lesson_info SET kind='摄影' WHERE lesson_id='s2'")
    assert db.execute(sql).fetchall() == before
    assert db.execute(fixed).fetchall() == [("B", "同名", 1, 20), ("A", "同名", 1, 10)]
    # 用户迁移至新网点后，老宽表中的注册归属也应以当前档案为准。
    db.execute("UPDATE member_info SET branch_code='B' WHERE member_id='x'")
    assert db.execute(fixed).fetchall() == [("B", "同名", 2, 30)]


def test_preserves_actual_filter_literal_and_unrelated_threshold(schema, db):
    question = QUESTION.replace("会员注册网点", "会员档案中的网点").replace(
        "类别名称取课程资料中的“手工”", "课程信息中的类别名称为“摄影”"
    )
    sql = SQL.replace("手工", "摄影").replace("COUNT(DISTINCT w.member_id)>0", "SUM(w.fee)>=9")
    fixed, _ = repair_source(sql, "sqlite", schema, question)
    assert db.execute(fixed).fetchall() == [("A", "同名", 1, 9)]


@pytest.mark.parametrize(
    "before,after",
    [
        ("会员注册网点", "交易网点"),
        ("课程资料", "明细"),
        ("类别名称取课程资料", "类别名称不取课程资料"),
        ("类别名称取课程资料", "忽略课程资料"),
        ("类别名称取课程资料", "类别名称优先看课程资料"),
        ("手工", "摄影"),
        ("不同会员数", "报名次数"),
        ("收费总额", "退款额"),
        ("按会员", "以宽表为准，按会员"),
        ("按会员", "指定使用 signup_wide，按会员"),
        ("按会员", "不使用课程资料，按会员"),
        ("按会员", "以报名当天的资料为准，按会员"),
        ("按会员", "用历史快照，按会员"),
        ("按会员", "以拉链表为准，按会员"),
        ("按会员", "忽略会员档案，按会员"),
        ("按会员", "无订单的也保留，按会员"),
        ("按会员", "按租户统计，按会员"),
    ],
)
def test_no_repair_if_source_is_not_explicit_or_other_purpose(schema, before, after):
    assert repair_source(SQL, "sqlite", schema, QUESTION.replace(before, after)) is None


@pytest.mark.parametrize(
    "before,after",
    [
        ("INNER JOIN", "LEFT JOIN"),
        ("=w.branch_code", "=w.branch_code AND b.title='同名'"),
        ("w.kind='手工'", "w.kind='手工' AND w.fee>10"),
        ("w.kind='手工'", "w.kind='手工' OR w.kind='摄影'"),
        ("COUNT(DISTINCT w.member_id)", "COUNT(w.member_id)"),
        ("SUM(w.fee)", "AVG(w.fee)"),
        ("SUM(w.fee)", "SUM(DISTINCT w.fee)"),
        ("branch_info b", "other.branch_info b"),
        ("ORDER BY b.branch_code DESC", "ORDER BY w.kind DESC"),
        ("ORDER BY b.branch_code DESC", "LIMIT 1"),
        ("ORDER BY b.branch_code DESC", "; SELECT 1"),
    ],
)
def test_unsupported_query_never_loses_conditions(schema, before, after):
    assert repair_source(SQL.replace(before, after), "sqlite", schema, QUESTION) is None


@pytest.mark.parametrize(
    "issue",
    [
        "duplicate_profile",
        "duplicate_item",
        "duplicate_fact",
        "only_snapshot",
        "cross_namespace",
        "cross_db",
        "wrong_role",
        "extra_role",
        "wrong_type",
        "snapshot",
        "tenant",
        "deleted",
        "weak_field",
        "relation",
        "relation_from_wide",
        "missing_fact_grain",
        "missing_dimension",
    ],
)
def test_requires_unique_unrestricted_metadata_path(schema, issue):
    columns = schema["columns"]
    tables = schema["tables"]

    def field(t, k):
        return next(c for c in columns if c["table_name"] == t and c["column_name"] == k)

    if issue.startswith("duplicate"):
        t = {
            "duplicate_profile": "member_info",
            "duplicate_item": "lesson_info",
            "duplicate_fact": "signup",
        }[issue]
        name = "backup_" + t.removesuffix("_info")
        tables.append({"table_name": name})
        columns.extend([dict(c, table_name=name) for c in columns if c["table_name"] == t])
    elif issue == "only_snapshot":
        tables.remove(next(t for t in tables if t["table_name"] == "member_info"))
    elif issue == "cross_namespace":
        tables[4]["table_id"] = "table:local:foreign:dwd.signup_wide"
    elif issue == "cross_db":
        schema["database_name"] = "main"
        field("signup", "fee")["database_name"] = "other"
    elif issue == "wrong_role":
        field("lesson_info", "kind")["column_comment"] = "上级类别名称"
    elif issue == "extra_role":
        columns.append(dict(field("signup", "member_id"), column_name="billing_member_id"))
    elif issue == "wrong_type":
        field("signup", "lesson_id")["column_type"] = "BIGINT"
    elif issue == "snapshot":
        tables[3]["table_comment"] = "昨日快照"
    elif issue in {"tenant", "deleted"}:
        columns.append(
            dict(
                table_name="member_info",
                column_name="tenant_id" if issue == "tenant" else "is_deleted",
            )
        )
    elif issue == "weak_field":
        del field("signup", "fee")["column_comment"]
    elif issue in {"relation", "relation_from_wide"}:
        schema["relationships"] = [
            dict(
                from_table="signup" if issue == "relation" else "signup_wide",
                to_table="other",
                extra_condition="visible=1",
            )
        ]
    elif issue == "missing_fact_grain":
        columns.remove(field("signup_wide", "signup_id"))
    elif issue == "missing_dimension":
        tables.remove(next(t for t in tables if t["table_name"] == "lesson_info"))
    assert repair_source(SQL, "sqlite", schema, QUESTION) is None
