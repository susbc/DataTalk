"""先逐个主体核对不同对象的门槛，再按主体属性统计达标人数。"""

from contextlib import closing
import sqlite3

import pytest

from core.sql.metric_repair import repair_metric

SQL = """SELECT m.district_code, COUNT(DISTINCT m.member_id) AS member_count
    FROM memberships m INNER JOIN loans l ON m.member_id = l.member_id
    GROUP BY m.district_code HAVING COUNT(DISTINCT l.book_id) >= 2"""
QUESTION = "筛出借过至少两种不同书籍的会员，再按会员档案中的地区编码统计这些会员的人数。只返回有符合条件会员的地区编码和人数。"


@pytest.fixture
def schema():
    labels = {
        "district_code": "地区编码",
        "member_id": "会员ID",
        "book_id": "书籍ID",
        "loan_id": "借阅ID",
    }
    fields = {
        "memberships": ["member_id", "district_code"],
        "loans": ["loan_id", "member_id", "book_id"],
    }
    return {
        "tables": [{"table_name": t} for t in fields],
        "columns": [
            dict(
                table_name=t,
                column_name=k,
                column_comment=labels[k],
                column_type="STRING" if k == "district_code" else "INT",
                is_primary_key=k == keys[0],
            )
            for t, keys in fields.items()
            for k in keys
        ],
    }


@pytest.mark.parametrize("dialect", ["sqlite", "hive", "mysql"])
@pytest.mark.parametrize(
    "minimum,numeral,expected",
    [
        (2, "两", [("B", 1), ("C", 2)]),
        (3, "3", [("C", 1)]),
        (4, "四", []),
    ],
)
def test_counts_only_individually_qualified_members(schema, dialect, minimum, numeral, expected):
    question = QUESTION.replace("两种", numeral + "种")
    sql = SQL.replace(">= 2", f">= {minimum}")
    candidate, notes = repair_metric(sql, dialect, schema, question)
    assert notes and repair_metric(candidate, dialect, schema, question) is None
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE memberships(member_id INT PRIMARY KEY,district_code TEXT);
            CREATE TABLE loans(loan_id INT PRIMARY KEY,member_id INT,book_id INT);
            INSERT INTO memberships VALUES (1,'A'),(2,'A'),(3,'B'),(4,'B'),(5,'C'),(6,'C'),(7,'D');
            -- A 区两人各借一种，两人合并才有两种。重复借阅与 NULL 不算新书。
            INSERT INTO loans VALUES (1,1,10),(2,1,10),(3,2,11),(4,2,NULL),
                (5,3,12),(6,3,13),(7,4,14),
                (8,5,21),(9,5,22),(10,5,23),(11,6,21),(12,6,22),(13,6,22);
        """)
        if minimum == 2:
            assert sorted(db.execute(sql)) == [("A", 2), ("B", 2), ("C", 2)]
        result = db.execute(candidate)
        assert [x[0] for x in result.description] == ["district_code", "member_count"]
        assert sorted(result) == expected


@pytest.mark.parametrize(
    "question",
    [
        "按地区编码统计这些会员的人数，只列整个地区至少有两种不同书籍被借出的地区。",
        "筛出借过至少两种不同书籍的会员，返回会员编号和书籍数。",
        "不要" + QUESTION,
        QUESTION.replace("至少", "至多"),
        QUESTION.replace("至少两种", "至少三种"),
        QUESTION.replace("不同书籍", "不同作者"),
        QUESTION.replace("不同书籍", "相同书籍"),
        QUESTION.replace("这些会员的人数", "这些会员的借阅记录数"),
        QUESTION.replace("地区编码", "等级编码"),
    ],
)
def test_no_repair_when_requested_grain_or_metric_differs(schema, question):
    assert repair_metric(SQL, "sqlite", schema, question) is None


@pytest.mark.parametrize(
    "sql",
    [
        SQL.replace("INNER JOIN", "LEFT JOIN"),
        SQL.replace("m.member_id = l.member_id", "m.member_id = l.loan_id"),
        SQL.replace("GROUP BY", "WHERE l.book_id>0 GROUP BY"),
        SQL.replace("DISTINCT m.member_id", "m.member_id"),
        SQL.replace("DISTINCT l.book_id", "l.book_id"),
        SQL.replace(">= 2", "<= 2"),
        SQL.replace("GROUP BY m.district_code", "GROUP BY m.district_code,m.member_id"),
        SQL + " ORDER BY m.district_code",
        SQL + " AND m.district_code = 'B'",
        SQL + "; SELECT 1",
    ],
)
def test_other_shapes_do_not_move_the_threshold(schema, sql):
    assert repair_metric(sql, "sqlite", schema, QUESTION) is None


@pytest.mark.parametrize(
    "variant",
    [
        "nonunique",
        "composite",
        "unlabeled_object",
        "unlabeled_subject",
        "duplicate",
        "wrong_type",
        "wrong_role",
        "tenant",
        "cross_db",
        "polymorphic",
    ],
)
def test_metadata_must_confirm_subject_and_object(schema, variant):
    subject, dimension, _, member_fk, obj = schema["columns"]
    if variant == "nonunique":
        subject["is_primary_key"] = False
    elif variant == "composite":
        dimension["is_primary_key"] = True
    elif variant == "unlabeled_object":
        obj.pop("column_comment")
    elif variant == "unlabeled_subject":
        subject.pop("column_comment")
    elif variant == "duplicate":
        schema["columns"].append(dict(obj))
    elif variant == "wrong_type":
        member_fk["column_type"] = "TEXT"
    elif variant == "wrong_role":
        member_fk["column_comment"] = "推荐人ID"
    elif variant == "tenant":
        schema["columns"].append(dict(member_fk, column_name="tenant_id"))
    elif variant == "cross_db":
        subject["database_name"] = "primary"
        member_fk["database_name"] = "archive"
    elif variant == "polymorphic":
        member_fk["type_discriminator"] = "subject_type"
    assert repair_metric(SQL, "sqlite", schema, QUESTION) is None
