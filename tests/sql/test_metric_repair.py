"""聚合对象与子集修正只使用当前问题及已绑定的字段，保留原有别名。"""
from contextlib import closing
import sqlite3

import pytest

from core.sql.metric_repair import repair_metric


GROUPED = """
    SELECT s.seller_id, COUNT(DISTINCT s.item_id) AS brand_count
    FROM sales s INNER JOIN items i ON s.item_id = i.item_id
    GROUP BY s.seller_id HAVING COUNT(DISTINCT i.brand_id) >= 2
"""
GROUP_QUESTION = "至少两个不同品牌有销量的商家，给出商家编号和品牌数。"
GROUP_SCHEMA = {"columns": [
    {"table_name": "sales", "column_name": "seller_id", "column_comment": "商家ID"},
    {"table_name": "sales", "column_name": "item_id", "column_comment": "物品ID"},
    {"table_name": "items", "column_name": "item_id", "column_comment": "物品ID"},
    {"table_name": "items", "column_name": "brand_id", "column_comment": "品牌编号"},
]}
SUBSET = """
    SELECT COUNT(DISTINCT CASE WHEN p.visits > 0 THEN p.uid END) AS visitors,
           COUNT(DISTINCT CASE WHEN p.is_active = 1 THEN p.uid END) AS active_visitors
    FROM profiles p
"""
SUBSET_QUESTION = "给出两个数字，分别是来访过的人数和其中已激活的人数。"
SUBSET_SCHEMA = {"columns": [
    {"table_name": "profiles", "column_name": "uid", "column_type": "BIGINT", "is_primary_key": True},
    {"table_name": "profiles", "column_name": "visits", "column_type": "INTEGER"},
    {"table_name": "profiles", "column_name": "is_active", "column_type": "TINYINT"},
]}


@pytest.mark.parametrize("dialect", ["hive", "mysql", "sqlite"])
def test_projection_tracks_requested_distinct_object_not_the_join_key(dialect):
    sql, notes = repair_metric(GROUPED, dialect, GROUP_SCHEMA, GROUP_QUESTION)
    assert len(notes) == 1 and "品牌" in notes[0] and "i.brand_id" in notes[0]
    assert repair_metric(sql, dialect, GROUP_SCHEMA, GROUP_QUESTION) is None
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE sales (seller_id INTEGER, item_id INTEGER);
            CREATE TABLE items (item_id INTEGER, brand_id INTEGER);
            INSERT INTO sales VALUES (1, 11), (1, 12), (1, 13), (2, 11), (2, 12);
            INSERT INTO items VALUES (11, 5), (12, 5), (13, 6);
        """)
        assert db.execute(GROUPED).fetchall() == [(1, 3)]
        fixed = db.execute(sql)
        assert [c[0] for c in fixed.description] == ["seller_id", "brand_count"]
        assert fixed.fetchall() == [(1, 2)]


@pytest.mark.parametrize("question", [
    "至少两个不同品牌有销量的商家，给出商家编号和物品数。",
    "至少两个不同品牌有销量的商家，给出商家编号、物品数和品牌数。",
    "至少两个不同品牌有销量的商家，返回物品件次而非品牌数。",
    "至少两个不同品牌有销量的商家，给出未售出的品牌数。",
    "至少三个不同品牌有销量的商家，给出商家编号和品牌数。",
    "至少两个不同物品有销量的商家，给出商家编号和品牌数。",
    "给出商家编号和品牌数。",
    "不要改动已有 SQL，" + GROUP_QUESTION,
])
def test_no_projection_rewrite_without_matching_threshold_and_output(question):
    assert repair_metric(GROUPED, "hive", GROUP_SCHEMA, question) is None


@pytest.mark.parametrize("sql", [
    GROUPED.replace("brand_count", "item_count"),
    GROUPED.replace("COUNT(DISTINCT s.item_id)", "COUNT(s.item_id)"),
    GROUPED.replace("COUNT(DISTINCT i.brand_id)", "COUNT(i.brand_id)"),
    GROUPED.replace("INNER JOIN", "LEFT JOIN"),
    GROUPED.replace("s.seller_id, COUNT", "s.seller_id, SUM(s.item_id), COUNT"),
    GROUPED.replace(">= 2", ">= 2 AND s.seller_id > 1"),
    GROUPED + " UNION ALL " + GROUPED,
    GROUPED + "; SELECT 1",
    GROUPED + " LIMIT 5",
])
def test_other_count_shapes_are_left_to_the_original_validator(sql):
    assert repair_metric(sql, "hive", GROUP_SCHEMA, GROUP_QUESTION) is None


def test_missing_or_ambiguous_metadata_cannot_confirm_the_entity():
    columns = GROUP_SCHEMA["columns"]
    for extra in ([], [dict(columns[-1], column_comment=None)], [columns[-1], columns[-1]]):
        schema = {"columns": columns[:-1] + extra}
        assert repair_metric(GROUPED, "hive", schema, GROUP_QUESTION) is None


def test_only_the_second_count_gains_the_first_predicate():
    sql, notes = repair_metric(SUBSET, "mysql", SUBSET_SCHEMA, SUBSET_QUESTION)
    assert len(notes) == 1 and "其中" in notes[0] and "visits" in notes[0]
    assert repair_metric(sql, "mysql", SUBSET_SCHEMA, SUBSET_QUESTION) is None
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE profiles (uid INTEGER PRIMARY KEY, visits INTEGER, is_active INTEGER);
            INSERT INTO profiles VALUES (1, 2, 1), (2, 1, 0), (3, 0, 1), (4, NULL, 1);
        """)
        assert db.execute(SUBSET).fetchone() == (2, 3)
        assert db.execute(sql).fetchone() == (2, 1)


@pytest.mark.parametrize("question", [
    "分别是来访过的人数和已激活的人数。",
    "分别是已激活的人数和其中来访过的人数。",
    "分别是来访过的人数和其中未激活的人数。",
    "分别是来访过的会员数和其中已激活的账号数。",
    "分别是来访过的人数和其中已激活的人数，结果按相反顺序返回。",
])
def test_subset_requires_a_confirmed_predicate_order(question):
    assert repair_metric(SUBSET, "mysql", SUBSET_SCHEMA, question) is None


@pytest.mark.parametrize("sql", [
    SUBSET.replace("visits > 0", "visits > 2"),
    SUBSET.replace("p.visits > 0", "p.visits > 0 OR p.uid = 8"),
    SUBSET.replace("p.is_active = 1", "p.is_active = 0"),
    SUBSET.replace("p.is_active = 1", "p.visits > 0 AND p.is_active = 1"),
    SUBSET.replace("p.uid END) AS active_visitors", "p.visits END) AS active_visitors"),
    SUBSET.replace("p.uid END", "p.uid ELSE 0 END"),
    SUBSET.replace("COUNT(DISTINCT", "COUNT("),
    SUBSET.replace("profiles p", "profiles p JOIN sales s ON p.uid = s.seller_id"),
    SUBSET + " WHERE p.visits > 0",
    SUBSET + " GROUP BY p.uid",
])
def test_no_implicit_intersection_for_other_sql_shapes(sql):
    assert repair_metric(sql, "mysql", SUBSET_SCHEMA, SUBSET_QUESTION) is None


def test_single_column_uniqueness_required_for_same_row_intersection():
    key, visits, flag = SUBSET_SCHEMA["columns"]
    for fields in (
        [dict(key, is_primary_key=False), visits, flag],
        [key, dict(visits, is_primary_key=True), flag],
        [key, visits, dict(flag, column_type="VARCHAR")],
    ):
        assert repair_metric(SUBSET, "mysql", {"columns": fields}, SUBSET_QUESTION) is None
    fields = [dict(key, is_unique=True, is_primary_key=False), visits, flag]
    assert repair_metric(SUBSET, "mysql", {"columns": fields}, SUBSET_QUESTION)
