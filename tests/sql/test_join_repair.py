"""修复仅限双端交叉错列、有独立业务键和唯一桥表的平坦内连接。"""

import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest
from sqlglot import exp, parse_one

from core.sql.column_binding import validate_column_bindings
from core.sql.join_repair import repair_join
from core.sql.validator import is_safe_read_query, validate_query_scope


QUESTION = "按患者统计样本数量、就诊次数和累计费用，返回患者编号和姓名。"
SQL = """SELECT s.patient_id, p.full_name, COUNT(s.sample_id) AS samples,
         COUNT(DISTINCT s.visit_id) AS visits, SUM(s.fee) AS total
         FROM sample s INNER JOIN patient_info p ON s.visit_id = p.visit_id
         WHERE s.fee > 0 GROUP BY s.patient_id, p.full_name"""


@pytest.fixture
def schema():
    tables = {
        "sample": ["sample_id", "visit_id", "fee"],
        "patient_info": ["patient_id", "full_name"],
        "lab_visit": ["visit_id", "patient_id"],
        "dwd_lab_detail": ["sample_id", "visit_id", "patient_id"],
        "dws_lab_totals": ["visit_id", "patient_id"],
    }
    return {
        "tables": [{"table_name": name} for name in tables],
        "columns": [
            {"table_name": table, "column_name": col, "column_type": "INT"}
            for table, columns in tables.items()
            for col in columns
        ],
    }


@pytest.mark.parametrize("dialect", ["sqlite", "mysql", "hive", "sparksql"])
@pytest.mark.parametrize("reversed_order", [False, True])
def test_corrects_both_unknown_qualifiers_without_changing_filters_or_aggregation(
    schema, dialect, reversed_order
):
    sql = SQL
    if reversed_order:
        sql = sql.replace("sample s INNER JOIN patient_info p", "patient_info p JOIN sample s")
        sql = sql.replace("s.visit_id = p.visit_id", "p.visit_id = s.visit_id")
    original = deepcopy(schema)
    assert validate_column_bindings(sql, schema, dialect)
    candidate, notes = repair_join(sql, dialect, schema, QUESTION)
    assert schema == original
    assert not validate_column_bindings(candidate, schema, dialect)
    assert is_safe_read_query(candidate, dialect)
    allowed = ["sample", "lab_visit", "patient_info"]
    assert validate_query_scope(candidate, allowed_tables=allowed, dialect=dialect)["valid"]
    assert not validate_query_scope(
        candidate, allowed_tables=allowed, dialect=dialect, blocked_tables=["lab_visit"]
    )["valid"]
    assert "lab_visit" in notes[0] and "唯一" in notes[0]
    assert "零值" in notes[1] and "负值" in notes[1]
    assert repair_join(candidate, dialect, schema, QUESTION) is None
    parser = "spark" if dialect == "sparksql" else dialect
    before = parse_one(sql, read=parser)
    after = parse_one(candidate, read=parser)
    assert after.args["where"] == before.args["where"]
    assert list(after.find_all(exp.AggFunc)) == list(before.find_all(exp.AggFunc))
    assert after.selects[0].table == after.args["group"].expressions[0].table == "p"
    assert len(after.args["joins"]) == 2
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE patient_info (patient_id INT PRIMARY KEY, full_name TEXT);
            CREATE TABLE lab_visit (visit_id INT PRIMARY KEY, patient_id INT);
            CREATE TABLE sample (sample_id INT PRIMARY KEY, visit_id INT, fee INT);
            INSERT INTO patient_info VALUES (1, 'Liu'), (2, 'Liu');
            INSERT INTO lab_visit VALUES (12, 1), (13, 1), (21, 2);
            INSERT INTO sample VALUES (101,12,8),(102,12,5),(103,13,3),(104,21,-1),(105,21,0);
        """)
        assert db.execute(candidate).fetchall() == [(1, "Liu", 3, 2, 16)]


def test_uses_only_owning_tables_within_the_visible_catalog(schema):
    del schema["tables"][2]
    assert repair_join(SQL, "sqlite", schema, QUESTION) is None


def test_known_single_column_keys_can_confirm_an_opaque_entity_name(schema):
    schema["tables"][2]["table_name"] = "encounters"
    for column in schema["columns"]:
        if column["table_name"] == "lab_visit":
            column["table_name"] = "encounters"
    assert repair_join(SQL, "sqlite", schema, QUESTION) is None
    next(
        c
        for c in schema["columns"]
        if c["table_name"] == "encounters" and c["column_name"] == "visit_id"
    )["is_primary_key"] = True
    candidate, _ = repair_join(SQL, "sqlite", schema, QUESTION)
    assert "encounters" in candidate


@pytest.mark.parametrize(
    "table,field",
    [
        ("lab_visit", "tenant_id"),
        ("sample", "workspace_no"),
        ("patient_info", "org_code"),
        ("lab_visit", "second_patient_id"),
        ("sample", "previous_visit_id"),
        ("lab_visit", "patient_type"),
        ("sample", "patient_id"),
        ("patient_info", "visit_id"),
    ],
)
def test_scope_role_polymorphic_or_already_present_key_prevents_guess(schema, table, field):
    schema["columns"].append(dict(table_name=table, column_name=field, column_type="INT"))
    assert repair_join(SQL, "sqlite", schema, QUESTION) is None


@pytest.mark.parametrize(
    "reason",
    [
        "conflicting_type",
        "conflicting_comment",
        "ambiguous",
        "duplicate_catalog",
        "conflicting_relation",
        "cross_db",
        "graph_namespace",
        "composite_key",
        "time_range",
    ],
)
def test_independent_evidence_is_required_on_both_legs(schema, reason):
    bridge = [c for c in schema["columns"] if c["table_name"] == "lab_visit"]
    if reason == "conflicting_type":
        bridge[1]["column_type"] = "TEXT"
    elif reason == "conflicting_comment":
        bridge[0]["column_comment"] = "复诊编号"
        schema["columns"][1]["column_comment"] = "初诊编号"
    elif reason == "ambiguous":
        schema["tables"].append(dict(table_name="other_visit"))
        schema["columns"].extend(dict(c, table_name="other_visit") for c in bridge)
    elif reason == "duplicate_catalog":
        schema["tables"].append(dict(table_name="LAB_VISIT"))
    elif reason == "conflicting_relation":
        schema["relationships"] = [
            dict(from_table="sample", to_table="lab_visit", extra_condition="lab_visit.enabled=1")
        ]
    elif reason == "cross_db":
        schema["database_id"] = 0
        schema["tables"][2]["database_id"] = "other"
    elif reason == "graph_namespace":
        schema["tables"][0]["table_id"] = "table:local:main.sample"
        schema["tables"][2]["table_id"] = "table:archive:main.lab_visit"
    elif reason == "composite_key":
        for field in bridge:
            field["is_primary_key"] = True
    elif reason == "time_range":
        schema["columns"].extend(dict(bridge[0], column_name=f) for f in ("start_date", "end_date"))
    assert repair_join(SQL, "sqlite", schema, QUESTION) is None


@pytest.mark.parametrize(
    "sql",
    [
        SQL.replace("INNER JOIN", "LEFT JOIN"),
        SQL.replace("INNER JOIN", "CROSS JOIN"),
        SQL.replace("sample s", "other.sample s"),
        SQL.replace("sample s", "(SELECT * FROM sample) s"),
        SQL.replace("p.visit_id", "p.patient_id"),
        SQL.replace("s.visit_id = p.visit_id", "s.visit_id = p.visit_id AND s.fee > 0"),
        SQL.replace("s.patient_id", "p.patient_id"),
        SQL.replace("s.patient_id", "q.patient_id"),
        SQL.replace("p.full_name", "p.missing"),
        SQL.replace("s.fee > 0", "s.patient_id > 1"),
        SQL.replace("s.fee > 0", "s.fee > 0 OR p.patient_id = 1"),
        SQL.replace("s.fee > 0", "s.fee > (SELECT 1)"),
        SQL.replace("SELECT ", "SELECT *, "),
        SQL + "; SELECT 1",
        SQL + " /* hint */",
    ],
)
def test_unrelated_ambiguity_or_unhandled_syntax_is_not_rewritten(schema, sql):
    assert repair_join(sql, "sqlite", schema, QUESTION) is None


@pytest.mark.parametrize("query", ["", "修改已有 SQL", "按租户汇总", "跨库", "对手方明细"])
def test_requests_outside_new_single_scope_queries_are_ignored(schema, query):
    assert repair_join(SQL, "sqlite", schema, query) is None


def test_record_count_includes_zero_amount_only_with_explicit_event_semantics(schema):
    for column in schema["columns"]:
        if column["table_name"] == "sample":
            column["column_comment"] = {"sample_id": "采样单ID", "fee": "采样金额"}.get(column["column_name"])
    question = "统计有采样的患者，列出采样记录数、就诊次数和累计采样金额。"
    sql, notes = repair_join(SQL, "sqlite", schema, question)
    assert "WHERE" not in sql and "零金额" in notes[-1]
    assert "WHERE" not in repair_join(SQL, "sqlite", schema, question.replace("采样金额", "采样额"))[0]
    for wording in ["且仅保留正金额", "排除零金额", "只统计金额大于 0 的记录", "费用超过五元"]:
        assert "WHERE" in repair_join(SQL, "sqlite", schema, question + wording)[0]
    for condition in ("s.fee >= 0", "s.fee > 0 AND s.visit_id > 0"):
        changed = SQL.replace("s.fee > 0", condition)
        assert "WHERE" in repair_join(changed, "sqlite", schema, question)[0]
