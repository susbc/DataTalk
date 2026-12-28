"""字段检查只依赖请求的 Schema 和当前 SELECT 可见的来源。"""

import pytest

from core.sql.column_binding import validate_column_bindings


@pytest.fixture
def schema():
    fields = {
        "users": ["id", "name", "profile"],
        "orders": ["id", "user_id", "amount"],
        "details": [],  # 只有可见表名，未读到列元数据
    }
    return {
        "tables": [{"table_name": name} for name in fields],
        "columns": [
            {"table_name": table, "column_name": column}
            for table, columns in fields.items()
            for column in columns
        ],
    }


@pytest.mark.parametrize(
    ("sql", "fragment"),
    [
        ("SELECT discount FROM orders", "discount"),
        ("SELECT id FROM users WHERE deleted = 0", "deleted"),
        ("SELECT id FROM users ORDER BY created_at", "created_at"),
        ("SELECT id FROM users GROUP BY id HAVING SUM(points) > 0", "points"),
        ("SELECT u.* FROM users AS x", "u.*"),
        ("SELECT t.id", "t.id"),
        ("SELECT users.name FROM users AS u", "users.name"),
        ("SELECT * FROM users u JOIN orders u ON u.id=u.user_id", "别名重复"),
        ("SELECT id FROM users u JOIN orders o ON o.user_id=u.id", "歧义"),
        ("SELECT id FROM users a JOIN users b ON a.id=b.id", "歧义"),
        ("SELECT id FROM users a JOIN orders b USING (id) JOIN users c ON b.user_id=c.id", "歧义"),
        ("SELECT * FROM users a JOIN orders b USING (name)", "b.name"),
        ("SELECT * FROM users a JOIN orders b USING (user_id)", "左侧"),
        ("SELECT amount AS revenue FROM orders WHERE revenue > 0", "revenue"),
        ("SELECT u.name AS n, ROW_NUMBER() OVER (ORDER BY n) FROM users u", "n"),
        ("SELECT n.id FROM (SELECT name FROM users) n", "n.id"),
        (
            "SELECT x.amount FROM (SELECT u.* FROM users u JOIN orders o ON u.id=o.user_id) x",
            "x.amount",
        ),
        ("WITH x AS (SELECT id AS uid FROM users) SELECT x.id FROM x", "x.id"),
        (
            "WITH x AS (SELECT id FROM users UNION ALL SELECT user_id FROM orders) SELECT x.user_id FROM x",
            "x.user_id",
        ),
        (
            "SELECT u.name FROM users u WHERE EXISTS (SELECT 1 FROM orders u WHERE u.name='a')",
            "u.name",
        ),
        (
            "SELECT u.name FROM users u WHERE EXISTS (SELECT 1 FROM orders o WHERE o.user_id=t.id)",
            "t.id",
        ),
        (
            "SELECT * FROM users u WHERE u.id IN (SELECT user_id FROM orders o) AND o.amount>0",
            "o.amount",
        ),
    ],
)
def test_invalid_bindings(schema, sql, fragment):
    errors = validate_column_bindings(sql, schema, "mysql")
    assert any(fragment in error for error in errors), errors


def test_wrong_owner_reports_visible_match_once_avoids_tautological_join_hint(schema):
    sql = (
        "SELECT u.amount, COUNT(*) FROM users u JOIN orders o ON u.id=o.user_id "
        "GROUP BY u.amount ORDER BY u.amount"
    )
    errors = validate_column_bindings(sql, schema, "mysql")
    assert len(errors) == 1 and "u.amount" in errors[0] and "o.amount" in errors[0]
    errors = validate_column_bindings(
        "SELECT * FROM users u JOIN orders o ON u.user_id=o.user_id", schema, "mysql"
    )
    assert "u.user_id" in errors[0] and "o.user_id" not in errors[0]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM orders",
        "SELECT U.*, o.amount FROM sales.users u JOIN orders o ON u.id=o.user_id",
        "SELECT id, amount FROM users u JOIN orders o USING(id)",
        "SELECT id FROM users NATURAL JOIN orders",
        "SELECT u.id, COUNT(*) AS n FROM users u JOIN orders o ON o.user_id=u.id "
        "GROUP BY u.id HAVING n>1 ORDER BY n",
        "SELECT LEFT(name,1) AS initial, COUNT(*) AS n FROM users GROUP BY initial ORDER BY n",
        "WITH u(uid) AS (SELECT id FROM users) SELECT uid FROM u",
        "WITH u AS (SELECT id AS uid FROM users) SELECT x.uid FROM (SELECT * FROM u) x",
        "WITH x AS (SELECT id FROM users UNION ALL SELECT user_id FROM orders) SELECT x.id FROM x",
        "SELECT u.name, (SELECT SUM(o.amount) FROM orders o WHERE o.user_id=u.id) FROM users u",
        "SELECT id FROM users WHERE EXISTS (SELECT 1 FROM orders WHERE user_id=users.id AND name='x')",
        "SELECT id FROM users WHERE EXISTS (SELECT 1 FROM orders WHERE id>0)",
        "SELECT * FROM (SELECT *, ROW_NUMBER() OVER (ORDER BY id) AS rn FROM users) x WHERE x.rn=1",
        "SELECT * FROM users WHERE name='abc.x' /* t.bad_name */",
        "SELECT 1",
    ],
)
def test_visible_and_projected_names(schema, sql):
    assert validate_column_bindings(sql, schema, "mysql") == []


@pytest.mark.parametrize(
    ("dialect", "sql"),
    [
        ("oceanbase", "SELECT u.`name` FROM users u"),
        ("opengauss", 'SELECT "u"."name", u.ctid FROM users "u"'),
        ("oracle", "SELECT ROWNUM, name FROM users"),
        ("hive", "SELECT profile.address FROM users"),
        ("sparksql", "SELECT amount AS subtotal, subtotal*2 FROM orders"),
        ("sqlite", "SELECT ROWID, amount AS subtotal FROM orders WHERE subtotal>1"),
        ("sqlite", "WITH users AS (SELECT amount FROM orders) SELECT amount FROM USERS"),
        (
            "sqlite",
            "WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<3) "
            "SELECT n FROM seq",
        ),
    ],
)
def test_dialect_features(schema, dialect, sql):
    assert validate_column_bindings(sql, schema, dialect) == []


def test_unknown_metadata_never_suppresses_provable_local_errors(schema):
    sql = "SELECT o.missing, d.sku, quantity FROM orders o JOIN details d ON d.order_id=o.id"
    assert validate_column_bindings(sql, {}, "mysql") == []
    assert validate_column_bindings(sql, {"tables": schema["tables"]}, "mysql") == []
    errors = validate_column_bindings(sql, schema, "mysql")
    assert len(errors) == 1 and "o.missing" in errors[0]
    assert validate_column_bindings("SELECT missing FROM external_table", schema, "mysql") == []


def test_metadata_is_request_local(schema):
    sql = "SELECT bonus FROM users"
    another = {"columns": [{"table_name": "users", "column_name": "bonus"}]}
    assert validate_column_bindings(sql, schema, "mysql")
    assert not validate_column_bindings(sql, another, "mysql")
    assert validate_column_bindings(sql, schema, "mysql")


@pytest.mark.parametrize(
    "sql",
    [
        "WITH a AS (SELECT amount FROM users), users AS (SELECT amount FROM orders) "
        "SELECT amount FROM a",
        "WITH users(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM users WHERE n<10) SELECT n FROM users",
        "SELECT id AS uid FROM users WHERE EXISTS (SELECT 1 FROM orders WHERE user_id=uid)",
        "SELECT u.id AS id FROM users u JOIN orders o ON u.id=o.user_id ORDER BY id",
    ],
)
def test_sqlite_alias_visibility_matches_engine(schema, sql):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE users (id INT, name TEXT, profile TEXT)")
        db.execute("CREATE TABLE orders (id INT, user_id INT, amount INT)")
        db.execute(sql).fetchall()
    assert not validate_column_bindings(sql, schema, "sqlite")


def test_sqlite_implicit_projection_name_does_not_resolve_ambiguous_sort(schema):
    sql = "SELECT u.id FROM users u JOIN orders o ON u.id=o.user_id ORDER BY id"
    assert "歧义" in validate_column_bindings(sql, schema, "sqlite")[0]


def test_missing_from_not_confused_with_constant_or_correlated_query(schema):
    assert validate_column_bindings("SELECT created_at", schema, "mysql")
    assert not validate_column_bindings("SELECT (SELECT name) FROM users", schema, "sqlite")
    assert not validate_column_bindings("SELECT 1, CURRENT_TIMESTAMP", schema, "sqlite")
    assert not validate_column_bindings("SELECT user, id FROM users", schema, "oracle")
