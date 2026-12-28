"""Only isolated SQLite files and a scripted MySQL connection are used here."""
from contextlib import closing
from dataclasses import astuple
from pathlib import Path
import sqlite3
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from core.live_db import join_profile as jp
from core.live_db.join_profile import JoinProfile, JoinProfileError, profile_join


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "test %?#.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE orders (
                customer_id INT, code TEXT COLLATE NOCASE, raw_code TEXT,
                derived INTEGER GENERATED ALWAYS AS (customer_id + 1)
            );
            INSERT INTO orders VALUES (1, 'A', 'A'), (1, 'a', 'a'), (2, 'b', 'b'),
                                      (3, 'c', 'c'), (3, 'C', 'C'), (NULL, NULL, NULL);
            CREATE TABLE customers (id INTEGER, code VARCHAR(8) COLLATE NOCASE);
            INSERT INTO customers VALUES (1, 'a'), (1, 'A'), (1, 'a'), (2, 'b'), (NULL, NULL);
            CREATE TABLE empty (id INTEGER PRIMARY KEY);
            CREATE TABLE "select" ("键" INTEGER);
            INSERT INTO "select" VALUES (1), (2);
            CREATE TABLE chat_messages (id INTEGER);
            CREATE VIEW aliases AS SELECT id FROM customers;
        """)
    return {"name": "test", "dialect": "sqlite", "database": str(path)}


def check(config, **options):
    return profile_join(config, "orders", "customer_id", "customers", "id", **options)


def test_sqlite_counts_non_null_unmatched_rows_and_excess_duplicates(config):
    path = Path(config["database"])
    before = path.read_bytes()
    stats = check(config, from_type="INTEGER", to_type="INT",
                  from_columns=["customer_id", "raw_code", "code", "derived"],
                  to_columns=("code", "id"))
    assert stats == JoinProfile(6, 5, 3, 5, 4, 2, 2)
    assert stats.matched_rows == 3
    assert stats.source_nulls == stats.target_nulls == 1
    assert stats.target_duplicates == 2
    assert all(type(n) is int for n in astuple(stats))
    assert path.read_bytes() == before


def test_empty_nulls_quoted_names_and_collation(config):
    assert profile_join(config, "orders", "code", "customers", "code",
                        from_type="TEXT", to_type="VARCHAR(8)") == JoinProfile(6, 5, 3, 5, 4, 2, 2)
    assert profile_join(config, "empty", "id", "customers", "id") == JoinProfile(0, 0, 0, 5, 4, 2, 0)
    assert profile_join(config, "orders", "customer_id", "empty", "id").unmatched_rows == 5
    assert profile_join(config, "orders", "customer_id", "select", "键").unmatched_rows == 2
    with closing(sqlite3.connect(config["database"])) as db:
        db.executescript("UPDATE customers SET id = NULL;")
    assert check(config) == JoinProfile(6, 5, 3, 5, 0, 0, 5)


@pytest.mark.parametrize("names", [
    ("Orders", "customer_id", "customers", "id"),
    ("orders", "customer_id", "customers", "ID"),
    ("orders", "customer_id", "customers", "missing"),
    ("orders", "customer_id", "missing", "id"),
    ("orders", "customer_id", "aliases", "id"),
    ("orders", "derived", "customers", "id"),
    ("orders", "customer_id", "orders", "customer_id"),
    ("orders", "customer_id", "chat_messages", "id"),
    ("orders", "customer_id", "sqlite_master", "id"),
    ("orders", "customer_id", "other.customers", "id"),
    ("orders", "customer_id", "customers", 'id"; SELECT 1 --'),
    ("orders", "raw_code", "customers", "code"),
    ("orders", "code", "customers", "id"),
])
def test_reject_missing_unsafe_nonphysical_or_incompatible(config, names):
    with pytest.raises(JoinProfileError):
        profile_join(config, *names)


@pytest.mark.parametrize("options", [
    {"from_columns": ["customer_id", "code", "raw_code"]},
    {"to_columns": ["code", "code", "id"]},
    {"to_columns": ["code", "ID"]},
    {"from_type": "BIGINT"},
    {"to_type": "TEXT"},
])
def test_schema_drift(config, options):
    with pytest.raises(JoinProfileError, match="同步"):
        check(config, **options)


def test_no_missing_file_created_or_path_leaked(tmp_path):
    path = tmp_path / "private.sqlite"
    with pytest.raises(JoinProfileError) as err:
        check({"name": "test", "dialect": "sqlite", "database": str(path)})
    assert not path.exists()
    assert "private" not in str(err.value)


def test_virtual_and_shadow_tables_rejected(config):
    with closing(sqlite3.connect(config["database"])) as db:
        if not db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]:
            pytest.skip("No FTS5")
        db.execute("CREATE VIRTUAL TABLE docs USING fts5(code)")
    for table, column in (("docs", "code"), ("docs_data", "id")):
        with pytest.raises(JoinProfileError, match="物理"):
            profile_join(config, "orders", "raw_code", table, column)


def watch_sqlite(monkeypatch, callback):
    create = jp.create_connection_engine

    def engine(*args, **kwargs):
        assert kwargs["sqlite_read_only"] is True
        db = create(*args, **kwargs)
        event.listen(db, "before_cursor_execute", callback)
        return db

    monkeypatch.setattr(jp, "create_connection_engine", engine)


def test_sqlite_single_read_only_snapshot(config, monkeypatch):
    with closing(sqlite3.connect(config["database"])) as db:
        db.execute("PRAGMA journal_mode=WAL")
    observed = []

    def before(conn, cursor, sql, *_):
        if "COUNT(DISTINCT" in sql:
            raw = conn.connection.driver_connection
            assert raw.in_transaction
            assert raw.execute("PRAGMA query_only").fetchone() == (1,)
            assert raw.execute("PRAGMA trusted_schema").fetchone() == (0,)
            observed.append(sql)
            if len(observed) == 2:
                with closing(sqlite3.connect(config["database"])) as writer:
                    writer.executescript("INSERT INTO customers VALUES (3, 'c');")

    watch_sqlite(monkeypatch, before)
    assert check(config).unmatched_rows == 2
    assert len(observed) == 2
    assert check(config).unmatched_rows == 0


def test_sqlite_interrupts_scan_after_deadline(config, monkeypatch):
    with closing(sqlite3.connect(config["database"])) as db:
        db.executescript("""
            WITH RECURSIVE seq(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM seq WHERE i < 10000)
            INSERT INTO orders(customer_id) SELECT i FROM seq;
        """)
    now = [0]
    monkeypatch.setattr(jp, "monotonic", lambda: now[0])

    def before(conn, cursor, sql, *_):
        if "COUNT(CASE" in sql:
            now[0] = 20

    watch_sqlite(monkeypatch, before)
    with pytest.raises(JoinProfileError, match="超时"):
        check(config)


@pytest.fixture
def mysql(monkeypatch):
    config = dict(name="test", host="example.invalid", user="test", password="private",
                  dialect="mysql", database="warehouse")
    factory = Mock()
    monkeypatch.setattr(jp, "create_connection_engine", factory)
    engine = factory.return_value
    conn = Mock()
    engine.connect.return_value.__enter__ = Mock(return_value=conn)
    engine.connect.return_value.__exit__ = Mock(return_value=False)
    sql_log = []
    collation = "utf8mb4_unicode_ci"
    meta = {
        "database": "warehouse",
        "tables": [("warehouse", t, "BASE TABLE", "InnoDB") for t in ("customers", "orders")],
        "columns": [
            ("orders", "customer_id", "varchar(32)", "utf8mb4", collation, ""),
            ("customers", "id", "varchar(32)", "utf8mb4", collation, ""),
            ("customers", "name", "text", "utf8mb4", collation, ""),
        ],
    }

    def execute(statement, params):
        sql = " ".join(str(statement).split())
        sql_log.append(sql)
        result = Mock()
        if sql == "SELECT @@SESSION.max_execution_time, @@SESSION.lock_wait_timeout":
            result.one.return_value = (5000, 4)
        elif "max_execution_time" in sql:
            assert sql == "SET SESSION max_execution_time = :ms"
            assert type(params["ms"]) is int and 0 < params["ms"] <= 5000
        elif "lock_wait_timeout" in sql:
            assert sql == "SET SESSION lock_wait_timeout = :seconds"
            assert type(params["seconds"]) is int and 0 < params["seconds"] <= 4
        elif sql == "SELECT DATABASE()":
            result.scalar_one.return_value = meta["database"]
        elif "information_schema.TABLES" in sql:
            assert params == {"db": meta["database"], "src": "orders", "dst": "customers"}
            result.all.return_value = meta["tables"]
        elif "information_schema.COLUMNS" in sql:
            result.all.return_value = meta["columns"]
        elif "COUNT(CASE" in sql:
            result.one.return_value = (6, 5, 3, 2)
        elif "COUNT(DISTINCT" in sql:
            result.one.return_value = (5, 4, 2)
        elif not sql.startswith(("SET TRANSACTION", "START TRANSACTION", "SELECT COUNT(*)")):
            raise AssertionError(sql)
        return result

    conn.execute.side_effect = execute
    return config, factory, conn, sql_log, meta


def test_mysql_hyphenated_database_remains_quoted(mysql):
    config, _, _, sql, meta = mysql
    config["database"] = meta["database"] = "warehouse-test"
    meta["tables"] = [(config["database"], *t[1:]) for t in meta["tables"]]
    check(config)
    assert "`warehouse-test`.`orders`" in sql[-1]


def test_mysql_verifies_snapshot_timeouts_columns_and_qualified_names(mysql):
    config, factory, conn, sql, _ = mysql
    key = 'VARCHAR(32) COLLATE "utf8mb4_unicode_ci"'
    assert check(config, from_type=key, to_type=key, from_columns=["customer_id"],
                 to_columns=["name", "id"]) == JoinProfile(6, 5, 3, 5, 4, 2, 2)
    assert 0 < factory.call_args.kwargs["probe_timeout"] <= 10
    assert sql[1].startswith("SET SESSION max_execution_time")
    assert sql[2].startswith("SET SESSION lock_wait_timeout")
    assert sql[3:5] == ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ",
                        "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY"]
    assert "NOT IN" in sql[-1] and "JOIN" not in sql[-1]
    assert all(f"`warehouse`.`{t}`" in sql[-1] for t in ("orders", "customers"))
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    factory.return_value.dispose.assert_called_once()


@pytest.mark.parametrize("change", ["schema", "view", "engine", "case", "collation", "generated"])
def test_mysql_refuses_untrusted_or_ambiguous_metadata_before_scan(mysql, change):
    config, factory, conn, sql, meta = mysql
    if change == "schema":
        meta["database"] = "other"
    elif change == "case":
        meta["tables"].append(("warehouse", "Orders", "BASE TABLE", "InnoDB"))
    elif change in ("view", "engine"):
        meta["tables"][0] = ("warehouse", "customers", "VIEW" if change == "view" else "BASE TABLE",
                             "MyISAM" if change == "engine" else "InnoDB")
    else:
        col = list(meta["columns"][0])
        if change == "collation":
            col[4] = "utf8mb4_bin"
        else:
            col[5] = "STORED GENERATED"
        meta["columns"][0] = tuple(col)
    with pytest.raises(JoinProfileError):
        check(config)
    assert not any("COUNT(DISTINCT" in query for query in sql)
    conn.rollback.assert_called_once()
    factory.return_value.dispose.assert_called_once()


@pytest.mark.parametrize("updates", [
    {"database": "sys"}, {"schema": "other"}, {"database": "db.other"}, {"dialect": "postgresql"},
])
def test_wrong_schema_or_backend_never_connects(mysql, updates):
    config, factory, *_ = mysql
    with pytest.raises(JoinProfileError):
        check({**config, **updates})
    factory.assert_not_called()


@pytest.mark.parametrize("timeout", [None, 0, True, -1, 30_001])
def test_reject_unbounded_timeout(mysql, timeout):
    config, factory, *_ = mysql
    with pytest.raises(JoinProfileError):
        check(config, timeout_ms=timeout)
    factory.assert_not_called()


@pytest.mark.parametrize(("code", "message"), [(3024, "超时"), (9999, "无法完成")])
def test_mysql_redacts_driver_errors_and_disposes(mysql, code, message):
    config, factory, conn, *_ = mysql
    conn.execute.side_effect = RuntimeError(code, "private SELECT FROM private")
    with pytest.raises(JoinProfileError, match=message) as err:
        check(config)
    assert "private" not in str(err.value)
    conn.rollback.assert_called_once()
    factory.return_value.dispose.assert_called_once()
