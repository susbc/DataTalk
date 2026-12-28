"""主体资格与逐条明细使用不同记录。"""

import sqlite3

import pytest

from core.sql.intersection_repair import repair_intersection

PREFIX = """
    SELECT d.parcel_no, c.city FROM parcels d INNER JOIN clients c
    ON d.client_id=c.client_id
    WHERE d.ready=1 AND c.active=1 AND d.freight
"""
POSITIVE = PREFIX.rstrip() + ">0"
FREE = PREFIX.rstrip() + "=0"
SQL = POSITIVE + " INTERSECT " + FREE
QUESTION = "在有过正运费的客户中，逐条返回零运费包裹的包裹编号与城市。"


@pytest.fixture
def schema():
    model = {
        "clients": {"client_id": "客户编号", "active": "启用", "city": "城市"},
        "parcels": {
            "client_id": "客户编号",
            "ready": "已发出",
            "parcel_no": "包裹编号",
            "freight": "运费金额",
        },
    }
    return {
        "tables": [{"table_name": table} for table in model],
        "columns": [
            {
                "table_name": table,
                "column_name": name,
                "column_comment": label,
                "column_type": "INT",
                "is_primary_key": (table, name)
                in {("clients", "client_id"), ("parcels", "parcel_no")},
            }
            for table, cols in model.items()
            for name, label in cols.items()
        ],
    }


@pytest.mark.parametrize(
    "sql", [SQL, FREE + " INTERSECT " + POSITIVE], ids=["positive-first", "zero-first"]
)
def test_subject_qualifies_once_and_every_eligible_detail_is_returned(schema, sql):
    result, notes = repair_intersection(sql, "mysql", schema, QUESTION)
    assert notes and repair_intersection(result, "mysql", schema, QUESTION) is None
    db = sqlite3.connect(":memory:")
    try:
        db.executescript("""
            CREATE TABLE clients(client_id,active,city);
            CREATE TABLE parcels(client_id,ready,parcel_no,freight);
            INSERT INTO clients VALUES (1,1,'A'),(2,1,'A'),(3,0,'B'),(4,1,'C');
            INSERT INTO parcels VALUES
              (1,1,11,0),(1,1,12,0),(1,1,13,5),(1,1,14,9),(1,0,15,0),
              (2,1,21,0),(2,0,22,8),(3,1,31,0),(3,1,32,4),(4,1,41,0),(4,1,42,NULL);
        """)
        assert list(db.execute(sql)) == []
        assert sorted(db.execute(result)) == [(11, "A"), (12, "A")]
    finally:
        db.close()


@pytest.mark.parametrize(
    "before,after",
    [
        ("INTERSECT", "INTERSECT ALL"),
        ("INTERSECT", "UNION"),
        ("INNER JOIN", "LEFT JOIN"),
        ("d.parcel_no", "d.client_id"),
        ("d.freight>0", "d.ready>0"),
        ("d.freight>0", "d.freight>1"),
        ("d.freight=0", "d.freight<0"),
        ("d.ready=1 AND", "d.ready=1 OR"),
        ("d.client_id=c.client_id", "d.client_id=c.client_id AND d.ready=1"),
        ("d.freight=0", "d.freight=0 AND d.parcel_no=11"),
        ("d.freight=0", "d.freight=0 LIMIT 1"),
        ("d.freight=0", "d.freight=0; SELECT 1"),
    ],
)
def test_no_rewrite_for_incompatible_arms(schema, before, after):
    assert repair_intersection(SQL.replace(before, after), "mysql", schema, QUESTION) is None


@pytest.mark.parametrize(
    "before,after",
    [
        ("有过", "从未有过"),
        ("有过", "没有"),
        ("有过", "没收过"),
        ("有过", "未收过"),
        ("客户中", "城市中"),
        ("零运费", "正运费"),
        ("逐条返回", "统计"),
        ("包裹编号", "包裹总数"),
        ("正运费", "正保价费"),
    ],
)
def test_question_must_distinguish_qualification_from_output(schema, before, after):
    assert repair_intersection(SQL, "mysql", schema, QUESTION.replace(before, after)) is None


def test_negation_cannot_cross_sentence_boundary(schema):
    question = "包裹有没有收费？正运费作为资格条件。" + QUESTION
    assert repair_intersection(SQL, "mysql", schema, question)


def test_non_amount_integer_is_not_a_monetary_measure(schema):
    field = next(c for c in schema["columns"] if c["column_name"] == "freight")
    field["column_comment"] = "积分"
    question = QUESTION.replace("运费", "积分")
    assert repair_intersection(SQL, "mysql", schema, question) is None


@pytest.mark.parametrize(
    "risk", ["subject", "detail", "tenant", "conflicting-label", "text-metric"]
)
def test_ambiguous_or_unsupported_metadata(schema, risk):
    columns = {(f["table_name"], f["column_name"]): f for f in schema["columns"]}
    if risk == "subject":
        columns["clients", "client_id"]["is_primary_key"] = False
    if risk == "detail":
        columns["parcels", "parcel_no"]["is_primary_key"] = False
    if risk == "tenant":
        schema["columns"].append({"table_name": "clients", "column_name": "tenant_id"})
    if risk == "conflicting-label":
        columns["clients", "client_id"]["column_comment"] = "其他编号"
    if risk == "text-metric":
        columns["parcels", "freight"]["column_type"] = "TEXT"
    assert repair_intersection(SQL, "mysql", schema, QUESTION) is None
