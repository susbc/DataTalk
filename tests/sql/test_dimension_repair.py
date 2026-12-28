"""维度编码和名称须有同表、同实体的一对一元数据证据。"""

import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest
from sqlglot import parse_one

from core.sql.dimension_repair import repair_dimension

SQL = """SELECT a.area_name, v.kind, COUNT(DISTINCT v.visitor_id) AS visits
    FROM office a JOIN visit v ON a.office_id=v.office_id AND a.active=1
    WHERE v.visitor_id IS NOT NULL AND a.area_name != '其他'
    GROUP BY a.area_name, v.kind HAVING COUNT(DISTINCT v.visitor_id)>0
    ORDER BY visits DESC"""
QUESTION = "按地区和类别统计不同的访客数，返回地区编码、类别和访客数，人数降序。"


@pytest.fixture
def schema():
    data = {
        "office": {
            "office_id": "网点编号",
            "area_name": "地区名称",
            "area_code": "地区编码",
            "active": "可用",
        },
        "visit": {"office_id": "网点编号", "visitor_id": "访客编号", "kind": "类别"},
    }
    return {
        "tables": [{"table_name": t} for t in data],
        "columns": [
            dict(table_name=t, column_name=k, column_comment=label, column_type="STRING")
            for t, fields in data.items()
            for k, label in fields.items()
        ],
    }


def office_field(schema, name):
    return next(
        c for c in schema["columns"] if c["table_name"] == "office" and c["column_name"] == name
    )


@pytest.mark.parametrize("dialect", ["sqlite", "mysql", "hive"])
@pytest.mark.parametrize("region", ["地区", "区域", "省份", "城市", "区县"])
def test_output_and_group_share_code_without_losing_filters_or_merging_names(
    schema, dialect, region
):
    office_field(schema, "area_name")["column_comment"] = region + "名称"
    office_field(schema, "area_code")["column_comment"] = region + "编码"
    question = QUESTION.replace("地区", region)
    original = deepcopy(schema)
    fixed, notes = repair_dimension(SQL, dialect, schema, question)
    assert original == schema
    assert "a.area_code" in notes[0] and "a.area_name" in notes[0]
    before = parse_one(SQL, read=dialect)
    after = parse_one(fixed, read=dialect)
    for key in ("joins", "where", "having", "order"):
        assert before.args[key] == after.args[key]
    assert before.selects[1:] == after.selects[1:]
    assert after.selects[0] == after.args["group"].expressions[0]
    assert after.selects[0].name == "area_code"
    assert repair_dimension(fixed, dialect, schema, question) is None
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE office(office_id INTEGER,area_name TEXT,area_code TEXT,active INTEGER);
            CREATE TABLE visit(office_id INTEGER,kind TEXT,visitor_id INTEGER);
            INSERT INTO office VALUES(1,'相同','A',1),(2,'相同','B',1),(3,'其他','C',1),(4,'不同','D',0);
            INSERT INTO visit VALUES(1,'X',1),(1,'X',2),(2,'X',2),(3,'X',3),(4,'X',4);
        """)
        assert db.execute(SQL).fetchall() == [("相同", "X", 2)]
        assert db.execute(fixed).fetchall() == [("A", "X", 2), ("B", "X", 1)]


@pytest.mark.parametrize(
    "question",
    [
        "给出类别、地区的代码和人次。",
        "请按地区代号汇总访客数量。",
        "列出地区编码、各类别的访客人数。",
    ],
)
def test_single_source_unqualified_fields(schema, question):
    sql = "SELECT area_name, COUNT(*) AS n FROM office GROUP BY area_name"
    fixed, _ = repair_dimension(sql, "sqlite", schema, question)
    assert fixed == "SELECT area_code, COUNT(*) AS n FROM office GROUP BY area_code"


@pytest.mark.parametrize(
    "question",
    [
        "请返回地区编码及地区名、访问人数。",
        "返回地区的编码和名称。",
        "按名称而不按地区代码分组。",
        "按地区名统计并返回地区编码和人数。",
        "返回地区编码，按名称排序。",
        "展示地区编码、访客数，地区名称升序。",
        "不希望返回地区编码。",
        "请返回地区编码以外的字段。",
        "地区编码不显示，按访客数降序。",
        "按地区汇总，返回人数，按地区编码升序。",
        "返回地区编码为 A 的类别和人数。",
        "列出地区编码、城市代码和人数。",
        "返回区域编码、类别和人数。",
        "按地区统计访客数。",
        "已有 SQL 需要输出地区编码。",
    ],
)
def test_name_or_code_ambiguous_or_not_a_requested_output(schema, question):
    assert repair_dimension(SQL, "sqlite", schema, question) is None


@pytest.mark.parametrize(
    "variant",
    [
        "no_code",
        "different_table",
        "two_codes",
        "two_titles",
        "different_entity",
        "mismatched_stem",
        "different_namespace",
        "type_discriminator",
        "extra_projected_code",
    ],
)
def test_no_guess_when_identity_or_source_is_uncertain(schema, variant):
    sql = SQL
    code = office_field(schema, "area_code")
    if variant == "no_code":
        schema["columns"].remove(code)
    elif variant == "different_table":
        code["table_name"] = "visit"
    elif variant == "two_codes":
        schema["columns"].append(dict(code, column_name="legacy_code", column_comment="地区代号"))
    elif variant == "two_titles":
        schema["columns"].append(dict(code, column_name="other_name", column_comment="地区名称"))
    elif variant == "different_entity":
        code["column_comment"] = "城市编码"
    elif variant == "mismatched_stem":
        code["column_name"] = "another_code"
    elif variant == "different_namespace":
        schema["database_name"] = "one"
        code["database_name"] = "two"
    elif variant == "type_discriminator":
        code["type_discriminator"] = "role_type"
    elif variant == "extra_projected_code":
        schema["columns"].append(dict(code, table_name="visit", column_name="district_number"))
        sql = SQL.replace("v.kind", "v.district_number")
    assert repair_dimension(sql, "sqlite", schema, QUESTION) is None


@pytest.mark.parametrize(
    "sql",
    [
        SQL.replace("v.kind", "a.area_code"),
        SQL.replace("area_name", "area_code"),
        SQL.replace("a.area_name,", "a.area_name AS region,", 1),
        SQL.replace("GROUP BY a.area_name", "GROUP BY a.area_code"),
        SQL.replace("ORDER BY visits", "ORDER BY a.area_name"),
        SQL.replace("ORDER BY visits", "ORDER BY 1"),
        SQL.replace("HAVING COUNT(DISTINCT v.visitor_id)>0", "HAVING a.area_name!='其他'"),
        SQL.replace("JOIN visit", "LEFT JOIN visit"),
        SQL.replace("a.active=1", "a.active IN (SELECT active FROM office)"),
        SQL.replace("office a", "other.office a"),
        SQL.replace("ORDER BY visits DESC", "ORDER BY visits DESC LIMIT 3"),
        SQL + "; SELECT 1",
    ],
)
def test_group_and_projection_must_be_flat_and_unambiguous(schema, sql):
    assert repair_dimension(sql, "sqlite", schema, QUESTION) is None
