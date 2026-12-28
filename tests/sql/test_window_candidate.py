"""用合成成绩验证窗口计算前后各条件、排序和分页的位置。"""

from contextlib import closing
import sqlite3

import pytest
from sqlglot import exp, parse_one

from core.sql.validator import is_safe_read_query
from core.sql.window_candidate import lift_window


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE scores(id INTEGER, team TEXT, points INTEGER, active INTEGER);
            INSERT INTO scores VALUES
                (1, 'red', 30, 1), (2, 'red', 40, 1), (3, 'red', 40, 1),
                (4, 'red', 80, 0), (5, 'blue', 20, 1), (6, 'blue', 50, 1);
        """)
        yield db


def _run(db, sql, columns):
    result = lift_window(sql, "sqlite")
    assert result and result.reason and result.stages and result.columns == len(columns)
    assert is_safe_read_query(result.sql, "sqlite")
    assert lift_window(result.sql, "sqlite") is None
    cursor = db.execute(result.sql)
    assert [c[0] for c in cursor.description] == columns
    return cursor.fetchall()


def test_direct_window_keeps_hidden_sort_keys_out_of_output_and_pages_last(db):
    sql = """
        SELECT s.id AS _window_key, s.team AS "组别" FROM scores s WHERE s.active = 1
        QUALIFY ROW_NUMBER() OVER (PARTITION BY s.team ORDER BY s.points DESC, s.id) <= 2
        ORDER BY s.points DESC, s.id ASC LIMIT 2 OFFSET 1
    """
    assert _run(db, sql, ["_window_key", "组别"]) == [(2, "red"), (3, "red")]


@pytest.mark.parametrize("clause", ["QUALIFY", "HAVING", "WHERE"])
def test_window_alias_preserves_names_and_group_fields(db, clause):
    sql = f"""
        SELECT team, id, DENSE_RANK() OVER (PARTITION BY team ORDER BY points DESC) AS "名次"
        FROM scores {clause} 1 = "名次" ORDER BY 1, id DESC
    """
    assert _run(db, sql, ["team", "id", "名次"]) == [("blue", 6, 1), ("red", 4, 1)]


def test_keep_nested_ordinary_terms_in_where_before_ranking(db):
    sql = """
        SELECT id, DENSE_RANK() OVER (PARTITION BY team ORDER BY points DESC) AS position_no
        FROM scores WHERE (active = 1 AND ((id < 5 OR id > 5) AND position_no BETWEEN 1 AND 1))
        ORDER BY id
    """
    assert _run(db, sql, ["id", "position_no"]) == [(2, 1), (3, 1), (6, 1)]


def test_grouped_having_stays_before_window(db):
    sql = """
        WITH eligible AS (SELECT team, points FROM scores WHERE active = 1)
        SELECT team, SUM(points) AS total, RANK() OVER (ORDER BY SUM(points) DESC) AS place
        FROM eligible GROUP BY team HAVING SUM(points) < 100 AND place = 1
        ORDER BY SUM(points) DESC
    """
    assert _run(db, sql, ["team", "total", "place"]) == [("blue", 70, 1)]


def test_running_sum_alias_is_filtered_after_calculation(db):
    sql = """
        SELECT id, SUM(points) OVER (PARTITION BY team ORDER BY id) AS subtotal
        FROM scores WHERE active = 1 AND subtotal >= 70 ORDER BY id
    """
    assert _run(db, sql, ["id", "subtotal"]) == [(2, 70), (3, 110), (6, 70)]


def test_qualify_plain_condition_is_applied_after_ranking(db):
    sql = """
        SELECT id FROM scores
        QUALIFY ROW_NUMBER() OVER (PARTITION BY team ORDER BY points DESC, id) = 1 AND active = 1
        ORDER BY id
    """
    assert _run(db, sql, ["id"]) == [(6,)]


def test_repeated_window_expression_uses_only_one_value(db):
    sql = """
        SELECT id, ROW_NUMBER() OVER (ORDER BY points DESC, id) AS n FROM scores
        WHERE ROW_NUMBER() OVER (ORDER BY points DESC, id) <= 2 ORDER BY n
    """
    assert _run(db, sql, ["id", "n"]) == [(4, 1), (6, 2)]
    assert lift_window(sql, "sqlite").sql.count("ROW_NUMBER") == 1


@pytest.mark.parametrize("dialect", ["sqlite", "hive", "mysql", "postgres", "spark"])
def test_reparses_with_order_limit_offset_on_outer_select(dialect):
    result = lift_window(
        "SELECT team, id FROM scores QUALIFY DENSE_RANK() OVER (ORDER BY points DESC) < 3 "
        "ORDER BY id LIMIT 1 OFFSET 2",
        dialect,
    )
    assert result and result.columns == 2
    query = parse_one(result.sql, read=dialect)
    assert query.find(exp.Qualify) is None
    inner = query.args["from_"].this.this
    assert isinstance(inner, exp.Select) and inner.find(exp.DenseRank)
    for clause in ("where", "order", "limit", "offset"):
        assert query.args.get(clause) and not inner.args.get(clause)


_RANKED = "SELECT id, ROW_NUMBER() OVER (ORDER BY points DESC) AS rn FROM scores"


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "SELECT ROW_NUMBER() OVER (",
        _RANKED,
        _RANKED + " WHERE active = 1 ORDER BY rn LIMIT 1",
        _RANKED + " QUALIFY active = 1",
        _RANKED + " WHERE rn = 1 OR active = 1",
        _RANKED + " HAVING rn < SUM(points)",
        _RANKED + " WHERE scores.rn = 1",
        _RANKED + " WHERE rn = 1 GROUP BY rn",
        _RANKED + " WHERE rn = 1 ORDER BY rn + 1",
        _RANKED + " WHERE rn = 1 LIMIT id",
        _RANKED + " WHERE rn = 1 LIMIT ?",
        _RANKED + " WHERE rn = 1 UNION ALL SELECT id, 1 FROM scores",
        _RANKED + " WHERE rn = 1; DELETE FROM scores",
        _RANKED + " WHERE rn = 1; SELECT 1",
        _RANKED + " WHERE rn = 1 FOR UPDATE",
        _RANKED + " WHERE rn = 1 AND SLEEP(1) = 0",
        _RANKED.replace("SELECT id", "SELECT DISTINCT id") + " WHERE rn = 1",
        _RANKED.replace("SELECT id", "SELECT *") + " WHERE rn = 1",
        _RANKED.replace("SELECT id", "SELECT id AS RN") + " WHERE rn = 1",
        _RANKED.replace("SELECT id", "SELECT id + 1") + " WHERE rn = 1",
        _RANKED.replace("ORDER BY points", "ORDER BY rn") + " WHERE rn = 1",
        _RANKED.replace("ORDER BY points DESC", "") + " WHERE rn = 1",
        _RANKED.replace("points DESC", "SUM(points) OVER ()") + " WHERE rn = 1",
        "WITH scores AS (SELECT id, points, rn FROM other) " + _RANKED + " WHERE rn = 1",
        "SELECT id FROM scores QUALIFY ROW_NUMBER() OVER () = 1",
        "SELECT FROM scores QUALIFY ROW_NUMBER() OVER (ORDER BY id) = 1",
        "SELECT team, SUM(points) AS total FROM scores GROUP BY team "
        "QUALIFY ROW_NUMBER() OVER (ORDER BY total DESC) = 1",
        "SELECT id FROM scores WHERE id IN (" + _RANKED + " WHERE rn = 1)",
        "SELECT id FROM (" + _RANKED + ") s WHERE rn = 1",
        "INSERT INTO results " + _RANKED + " WHERE rn = 1",
    ],
)
def test_refuse_unsafe_ambiguous_and_already_valid_queries(sql):
    assert lift_window(sql, "sqlite") is None


def test_native_qualify_dialect_is_untouched():
    assert lift_window(_RANKED + " QUALIFY rn = 1", "duckdb") is None


def test_do_not_fold_case_sensitive_names():
    sql = _RANKED.replace("AS rn", 'AS "RN"') + " WHERE rn = 1"
    assert lift_window(sql, "postgresql") is None
