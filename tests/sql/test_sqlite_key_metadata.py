"""应用库快照与直连 SQLite 反射必须给出一致的单列唯一性证据。"""
from contextlib import closing
import sqlite3

import pytest

from core.history.sqlite_client import SQLiteClient
from core.live_db import DatabaseConfigStore, LiveDbManager


@pytest.fixture(scope="module", params=["history", "live"])
def columns(request, tmp_path_factory):
    directory = tmp_path_factory.mktemp("sqlite_keys")
    path = directory / "catalog.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE accounts (
                id INTEGER PRIMARY KEY, account_no TEXT UNIQUE, email TEXT, name TEXT,
                active INTEGER, external_id TEXT, external_type INTEGER
            );
            CREATE UNIQUE INDEX by_email ON accounts(email);
            CREATE INDEX by_name ON accounts(name);
            CREATE UNIQUE INDEX by_folded_name ON accounts(lower(name));
            CREATE UNIQUE INDEX active_external ON accounts(external_id) WHERE active = 1;
            CREATE UNIQUE INDEX active_pair ON accounts(external_id, external_type) WHERE active = 1;

            CREATE TABLE memberships (
                user_id TEXT, team_id TEXT, region TEXT, code TEXT,
                PRIMARY KEY(user_id, team_id), UNIQUE(region, code)
            ) WITHOUT ROWID;
            CREATE TABLE targets (
                code TEXT PRIMARY KEY, target_id TEXT, target_type INTEGER,
                object_id TEXT, object_type INTEGER, tenant INTEGER,
                UNIQUE(target_type, target_id), UNIQUE(object_id, object_type, tenant)
            );
            CREATE TABLE owners (
                owner_id TEXT, owner_type INTEGER, PRIMARY KEY(owner_id, owner_type)
            );
            CREATE UNIQUE INDEX active_owner ON owners(owner_id) WHERE owner_type = 1;

            CREATE TABLE standalone (target_id TEXT, target_type INTEGER);
            CREATE UNIQUE INDEX by_id ON standalone(target_id);
            CREATE UNIQUE INDEX by_pair ON standalone(target_id, target_type);
            CREATE TABLE also_standalone (target_id TEXT, target_type INTEGER);
            CREATE UNIQUE INDEX other_pair ON also_standalone(target_type, target_id);
            CREATE UNIQUE INDEX other_id ON also_standalone(target_id);
        """)

    if request.param == "history":
        client = SQLiteClient(str(path))
        assert client.connect()
        try:
            schema = client.get_schema_snapshot()
        finally:
            client.close()
    else:
        store = DatabaseConfigStore(directory / "connections.json")
        record = store.save(
            {"name": "keys", "dialect": "sqlite", "database": str(path)}, tested=True,
        )
        manager = LiveDbManager(environ={}, connection_store=store)
        try:
            schema = manager.get_target_schema(f"live:sqlite:{record['id']}")
        finally:
            manager.dispose()
    return {(c["table_name"], c["column_name"]): c for c in schema["columns"]}


def test_single_primary_keys_and_unconditional_unique_columns(columns):
    for table, key in [("accounts", "id"), ("targets", "code")]:
        assert columns[table, key]["is_primary_key"]
        assert columns[table, key]["is_unique"] is True
    for key in ("account_no", "email"):
        assert not columns["accounts", key]["is_primary_key"]
        assert columns["accounts", key]["is_unique"] is True


def test_composite_keys_never_imply_uniqueness_of_each_member(columns):
    for key in ("user_id", "team_id", "region", "code"):
        column = columns["memberships", key]
        assert bool(column["is_primary_key"]) == (key in {"user_id", "team_id"})
        assert not column.get("is_unique")
        assert not column.get("type_discriminator")


def test_ordinary_expression_and_partial_indexes_do_not_establish_unique_keys(columns):
    for key in ("name", "external_id", "external_type"):
        column = columns["accounts", key]
        assert not column.get("is_unique")
        assert not column.get("type_discriminator")


def test_typed_key_needs_exactly_the_id_and_its_type(columns):
    for table, prefix in [("targets", "target"), ("owners", "owner")]:
        identifier = columns[table, prefix + "_id"]
        discriminator = columns[table, prefix + "_type"]
        assert identifier["type_discriminator"] == prefix + "_type"
        assert not identifier.get("is_unique")
        assert not discriminator.get("is_unique")
        assert not discriminator.get("type_discriminator")
    assert not columns["targets", "object_id"].get("type_discriminator")
    assert not columns["targets", "object_id"].get("is_unique")


def test_single_unique_index_wins_regardless_of_index_order(columns):
    for table in ("standalone", "also_standalone"):
        identifier = columns[table, "target_id"]
        assert identifier["is_unique"] is True
        assert not identifier.get("type_discriminator")
        assert not columns[table, "target_type"].get("is_unique")
