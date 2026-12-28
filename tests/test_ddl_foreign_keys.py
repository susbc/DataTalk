"""DDL 约束优先于命名推断，未验证的条件不得拆成独立 JOIN。"""
import sqlite3

import pytest

from core.graph_builder import GraphBuilderPipeline
from core.graph_builder.extractors import LiveDBExtractor


def _edges(ddl, dialect="mysql"):
    result = GraphBuilderPipeline(dialect=dialect).preview_ddl(ddl, "sales").require_valid()
    return [(r.from_table, r.from_column, r.to_table, r.to_column, r.source) for r in result.relationships]


@pytest.mark.parametrize("source", [
    "CREATE TABLE orders (user_id INT REFERENCES customers(account));",
    "CREATE TABLE orders (user_id INT, CONSTRAINT fk FOREIGN KEY(user_id) REFERENCES customers(account));",
    "CREATE TABLE orders (user_id INT, FOREIGN KEY(user_id) REFERENCES customers);",
    "CREATE TABLE orders (id INT); ALTER TABLE orders ADD COLUMN user_id INT REFERENCES customers(account);",
    "CREATE TABLE orders (user_id INT); ALTER TABLE orders ADD FOREIGN KEY (user_id) REFERENCES customers(account);",
    """CREATE TABLE orders (user_id INT);
       ALTER TABLE orders ADD CONSTRAINT fk FOREIGN KEY (user_id) REFERENCES sales.customers(ACCOUNT);""",
])
def test_explicit_reference_takes_precedence_even_if_declared_later(source):
    assert _edges(source + """
        CREATE TABLE users (id INT PRIMARY KEY);
        CREATE TABLE customers (account INT);
        ALTER TABLE customers ADD PRIMARY KEY (account);
    """) == [("orders", "user_id", "customers", "account", "ddl_foreign_key")]


def test_quoted_postgres_reference_and_current_database_after_use():
    assert _edges('''
        CREATE TABLE shop."Facts" ("User Key" BIGINT REFERENCES "Members" ("Member ID"));
        CREATE TABLE shop."Members" ("Member ID" BIGINT PRIMARY KEY);
        CREATE TABLE archive."Members" (unrelated TEXT);
        USE archive;
    ''', "postgresql") == [("Facts", "User Key", "Members", "Member ID", "ddl_foreign_key")]


@pytest.mark.parametrize("fk", [
    "FOREIGN KEY(user_id) REFERENCES archive.users(id)",
    "FOREIGN KEY(user_id) REFERENCES missing(id)",
    "FOREIGN KEY(user_id) REFERENCES orders(id)",
    "FOREIGN KEY(user_id, org) REFERENCES ledger(uid, org)",
])
def test_nonlocal_self_and_composite_fk_never_fall_back_to_named_foreign_key(fk):
    preview = GraphBuilderPipeline().preview_ddl(f"""
        CREATE TABLE users (id INT PRIMARY KEY);
        CREATE TABLE ledger (uid INT, org INT, PRIMARY KEY(uid, org));
        CREATE TABLE orders(id INT, user_id INT, org INT, {fk});
    """)
    assert not preview.require_valid().relationships
    assert "JOIN" in preview.diagnostics[-1].detail


@pytest.mark.parametrize("source,target", [("missing", "id"), ("user_id", "missing"), ("user_id", "id,id")])
def test_unknown_key_stops_publication_at_statement_line(source, target):
    preview = GraphBuilderPipeline().preview_ddl(f"""CREATE TABLE users (id INT PRIMARY KEY);
CREATE TABLE orders (user_id INT);
ALTER TABLE orders ADD FOREIGN KEY ({source}) REFERENCES users({target});""")
    issue, = preview.errors
    assert issue.line == 3 and "外键" in issue.detail
    with pytest.raises(ValueError):
        preview.require_valid()


@pytest.mark.parametrize("target", [
    "superusers (id INT PRIMARY KEY)", "users (id INT)", "users (id VARCHAR(64) PRIMARY KEY)",
    "users (id INT, org INT, PRIMARY KEY (id,org))", "user_archive (id INT PRIMARY KEY)",
])
def test_no_automatic_substring_or_unverified_primary_key(target):
    assert not _edges(f"CREATE TABLE orders(user_id INT); CREATE TABLE {target};")


def test_sqlite_composite_foreign_key_is_not_two_independent_edges(tmp_path):
    db = tmp_path / "joins.db"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE users (id INTEGER PRIMARY KEY);
            CREATE TABLE ledger (uid INTEGER, org INTEGER, PRIMARY KEY(uid, org));
            CREATE TABLE orders(user_id INTEGER, org INTEGER,
              FOREIGN KEY(user_id, org) REFERENCES ledger(uid, org));
        """)
    extractor = LiveDBExtractor(db_uri=f"sqlite:///{db}")
    try:
        assert not extractor.extract().relationships
    finally:
        extractor.close()
