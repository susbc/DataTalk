"""仅在当前查询块检查粒度、可空连接与对象限定，不重写 SQL。"""

import json

import pytest

from core.sql.column_binding import validate_column_bindings
from eval.business_v1 import HERE, dialect, load_cases
from eval.business_v1.fixtures import fixture


def check(sql, question="", *, composite=False, unique_detail=False):
    fields = {
        "members": ["id", "name", "balance", "region"],
        "purchases": ["id", "member_id", "order_amount", "status", "region"],
        "flags": ["object_id", "object_type", "is_deleted"],
    }
    columns = [
        {
            "table_name": table,
            "column_name": field,
            "is_primary_key": field == "id" or (composite and field == "region"),
            "is_unique": unique_detail and field == "member_id",
            "type_discriminator": "object_type" if field == "object_id" else None,
        }
        for table, names in fields.items()
        for field in names
    ]
    warnings = []
    errors = validate_column_bindings(
        sql,
        {"columns": columns},
        "mysql",
        business_warnings=warnings,
        user_query=question,
    )
    assert not errors, errors
    return warnings


JOIN = " FROM members m LEFT JOIN purchases p ON m.id=p.member_id"


def test_unaggregated_amount_in_a_grouped_total_needs_review():
    projection = "SELECT m.name, p.order_amount AS money"
    question = "按姓名列出订单总金额"
    assert "p.order_amount" in check(projection + JOIN + " GROUP BY m.name", question)[0]
    for keys in ("m.name, p.order_amount", "m.name, money", "1,2", "m.name,p.id"):
        assert not check(projection + JOIN + " GROUP BY " + keys, question)
    assert not check("SELECT m.name, SUM(p.order_amount)" + JOIN + " GROUP BY m.name", question)


def test_repeated_parent_count_and_sum_require_cardinality_evidence():
    sql = "SELECT COUNT(m.id), SUM(m.balance)" + JOIN
    [warning] = check(sql)
    assert "COUNT" in warning and "SUM" in warning and "重复" in warning
    assert not check(sql, unique_detail=True)
    assert not check(sql, composite=True)
    assert check(sql + " AND m.region=p.region", composite=True)
    assert not check(sql + " WHERE p.id IS NULL")
    assert not check("SELECT COUNT(DISTINCT m.id), SUM(p.order_amount)" + JOIN)
    assert not check("SELECT SUM(m.balance) OVER (PARTITION BY m.id)" + JOIN)
    assert not check(
        "SELECT COUNT(m.id) FROM members m LEFT JOIN "
        "(SELECT member_id, SUM(order_amount) amount FROM purchases GROUP BY member_id) p "
        "ON m.id=p.member_id"
    )


def test_identical_aggregates_only_flagged_for_an_explicit_subset():
    sql = "SELECT COUNT(DISTINCT m.id) AS everyone, COUNT(DISTINCT m.id) AS some_members" + JOIN
    assert not check(sql)
    question = "会员总数和其中下过单的会员数"
    assert "相同" in check(sql, question)[0]
    assert not check(sql.replace("m.id) AS some_members", "p.member_id) AS some_members"), question)
    assert "重复" in check("SELECT COUNT(*), COUNT(p.member_id)" + JOIN, question)[0]
    assert not check(
        "SELECT COUNT(DISTINCT m.id), COUNT(*)" + JOIN.replace("LEFT JOIN", "JOIN"),
        "购买会员数和订单笔数",
    )


@pytest.mark.parametrize(
    "test", ["p.status > 1", "p.status IN (1,2)", "p.id IS NOT NULL", "1 <> p.status"]
)
def test_where_eliminating_null_extended_rows(test):
    assert "LEFT JOIN" in check("SELECT m.id" + JOIN + " WHERE " + test)[0]
    assert not check("SELECT m.id" + JOIN + " AND " + test)
    assert not check("SELECT m.id" + JOIN + " WHERE p.id IS NULL OR " + test)
    assert not check("SELECT m.id" + JOIN + " WHERE COALESCE(p.status, 0) = 0")


def test_nested_membership_and_deletion_are_scope_local():
    base = "SELECT m.id FROM members m WHERE m.id NOT IN (SELECT f.object_id FROM flags f"
    warnings = check(base + ")", "排除已删除记录")
    assert any("f.object_type" in w for w in warnings)
    assert any("f.is_deleted" in w for w in warnings)
    assert not check(
        base + " WHERE f.object_id > 0 AND ((f.object_type = 1 AND NOT f.is_deleted)))",
        "不算已删除记录",
    )
    assert not check(
        "SELECT id FROM members m WHERE NOT EXISTS (SELECT 1 FROM flags f WHERE "
        "f.object_id=m.id AND ((f.is_deleted=0 AND (f.object_type=1))))",
        "排除已删除记录",
    )


def test_reference_queries_are_not_rejected_by_business_checks():
    with fixture("mysql", 0) as (client, _):
        schemas = {
            "mysql": client.get_schema_snapshot(),
            "hive": json.loads((HERE / "warehouse_schema.json").read_text()),
        }
    for case in load_cases():
        db = dialect(case["id"])
        warnings = []
        errors = validate_column_bindings(
            case["reference"],
            schemas[db],
            db,
            business_warnings=warnings,
            user_query=case["question"],
        )
        assert not errors, (case["id"], errors)
        assert not warnings, (case["id"], warnings)


def test_conditional_count_subset_may_need_the_population_filter():
    sql = (
        "SELECT COUNT(DISTINCT CASE WHEN balance>0 THEN id END), "
        "COUNT(DISTINCT CASE WHEN region=3 THEN id END) FROM members"
    )
    question = "统计余额为正的会员人数和其中区域为3的人数"
    assert "独立筛选" in check(sql, question)[0]
    assert not check(sql + " WHERE balance>0", question)
    assert not check(sql.replace("WHEN region=3", "WHEN region=3 AND balance>0"), question)
    assert not check(sql, "分列余额为正的人数与区域为3的人数")
