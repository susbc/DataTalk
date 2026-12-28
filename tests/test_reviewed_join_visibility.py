"""用合成的目录和查询返回值验证 JOIN 发现、确认与撤销后的 SQL 提示。"""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from core.chain.join_paths import candidate_path
from core.chain.schema_prompt import schema_prompt
from core.chain.sql_chain import SQLGenerationChain
from core.metadata.service import MetadataService
from core.sql.generator import SQLGenerator


def _table(name, *keys, database_id=0):
    return {
        "table_name": name, "database_id": database_id, "_uid": name,
        "columns": [dict(column_name=key, column_type="INT") for key in keys],
    }


def _tables():
    return [_table("orders", "buyer", "user_id"), _table("users", "id", "user_id")]


def _edge(left="orders", source="buyer", right="users", target="id", **extra):
    return {
        "from_table": left, "from_column": source, "to_table": right, "to_column": target,
        "_from_uid": left, "_to_uid": right, "source": "manual_review", "join_type": "LEFT JOIN",
        "is_current": True, "schema_retired": False, "weight": 0.5, **extra,
    }


def _read(tables, edges, database_id=0):
    generator = SQLGenerator.__new__(SQLGenerator)
    generator.neo4j_client = Mock(driver=True)
    generator.db_client = None
    generator.neo4j_client.execute_query.side_effect = [tables, edges]
    schema = generator._get_schema_from_neo4j(database_id)
    assert generator.neo4j_client.execute_query.call_count == 2
    return schema


@pytest.mark.parametrize("reverse", [False, True])
def test_reviewed_direction_beats_heavier_parallel_edges_and_competing_same_name_keys(reverse):
    rows = _tables()
    reviewed = _edge(join_sql="SQL_TEXT_SHOULD_NOT_BE_RENDERED")
    old = _edge("users", "user_id", "orders", "user_id", weight=100, extra_condition="x" * 600)
    old["source"] = "historical"
    edges = [old, reviewed]
    if reverse:
        edges.reverse()
    before = deepcopy((rows, edges))
    schema = _read(rows, edges)
    assert [e["source"] for e in schema["relationships"]] == ["manual_review", "historical"]
    assert "_uid" not in str(schema)
    prompt = schema_prompt(**schema, query="users orders")
    assert prompt.has_join_path
    for result in (str(prompt), prompt.bounded(140)):
        assert "人工确认" in result and "LEFT JOIN, ON orders.buyer = users.id" in result
        assert "users.user_id = orders.user_id" not in result
        assert "↔" not in result and "SQL_TEXT_SHOULD_NOT_BE_RENDERED" not in result
    assert before == (rows, edges)


def test_reviewed_bridge_beats_old_direct_shortcut_and_stays_atomic():
    rows = [*_tables(), _table("links", "user_ref", "buyer_ref")]
    shortcut = _edge("users", "user_id", "orders", "user_id", weight=99)
    shortcut["source"] = "historical"
    edges = [shortcut, _edge("links", "user_ref", "users", "id"),
             _edge("orders", "buyer", "links", "buyer_ref")]
    prompt = schema_prompt(**_read(rows, edges), query="orders users")
    first, second = "orders.buyer = links.buyer_ref", "links.user_ref = users.id"
    full = str(prompt)
    assert full.index(first) < full.index(second) < full.index("users.user_id = orders.user_id")
    assert full.count("人工确认") == 2 and "↔" not in full
    for budget in range(len(full)):
        text = prompt.bounded(budget)
        assert (first in text) == (second in text)


def test_generation_reads_confirmation_again_after_revoke_without_a_cached_prompt():
    graph = Mock(driver=True)
    graph.execute_query.side_effect = [[], _tables(), [_edge()], _tables(), []]
    model = Mock()
    model.invoke.return_value.content = "SELECT buyer FROM orders"
    retriever = Mock(history_index=None)
    retriever.retrieve_all.return_value = []
    generator = SQLGenerator(model, retriever, SQLGenerationChain(model), neo4j_client=graph)
    generator._attach_lineage_notes = Mock()
    for confirmed in (True, False):
        result = generator.generate_sql(
            "查询 orders users 的用户", target_database_id=0, target_dialect="mysql", auto_save_history=False,
        )
        assert result["status"] == "success"
        message = model.invoke.call_args.args[0][0].content
        assert ("人工确认" in message) == confirmed
        assert ("LEFT JOIN, ON orders.buyer = users.id" in message) == confirmed
        assert ("↔" in message) != confirmed


@pytest.mark.parametrize("bad", [
    {"is_current": False}, {"schema_retired": True}, {"from_column": None}, {"to_column": ""},
    {"from_column": "not_found"}, {"to_column": "buyer"}, {"_to_uid": "replacement"},
    {"from_database_id": "0"}, {"to_database_id": False}, {"database_id": "0"},
    {"from_column": "", "to_column": ""}, {"from_column": ["buyer"]},
])
def test_partial_stale_or_withdrawn_keys_cannot_appear_as_known_joins(bad):
    schema = _read(_tables(), [_edge(**bad)])
    assert not schema["relationships"]
    result = str(schema_prompt(**schema, query="users orders"))
    assert "人工确认" not in result and " ON " not in result
    assert "未验证" in result and "↔" in result


@pytest.mark.parametrize("bad", [
    {"schema_retired": True}, {"is_current": False}, {"shared": True}, {"schema_owner": "0"},
    {"database_id": "0"}, {"table_name": "other"}, {"column_type": "VARCHAR(45)"},
])
def test_both_current_columns_must_still_belong_to_their_tables_and_be_comparable(bad):
    rows = _tables()
    rows[0]["columns"][0].update(bad)
    assert not _read(rows, [_edge()])["relationships"]


@pytest.mark.parametrize("bad", [
    {"is_current": False}, {"schema_retired": True}, {"database_id": "0"}, {"schema_owner": "0"},
])
def test_inactive_or_misowned_table_does_not_enter_known_or_candidate_paths(bad):
    rows = _tables()
    rows[0].update(bad)
    schema = _read(rows, [_edge()])
    assert [t["table_name"] for t in schema["tables"]] == ["users"]
    assert not schema["relationships"]
    assert "orders" not in str(schema_prompt(**schema, query="orders users"))


def test_unscoped_schema_cannot_join_across_database_id_types_or_choose_an_ambiguous_name():
    rows = _tables()
    rows[1]["database_id"] = "0"
    schema = _read(rows, [_edge()], None)
    assert not schema["relationships"] and len(schema["tables"]) == 2
    assert "↔" not in str(schema_prompt(**schema, query="orders users"))
    schema = _read([*rows, _table("USERS", "id")], [_edge()], None)
    assert [t["table_name"] for t in schema["tables"]] == ["orders"]
    rows = _tables()
    rows[0]["columns"].append(dict(column_name="BUYER", column_type="INT"))
    assert not _read(rows, [_edge()])["relationships"]


def test_table_level_legacy_link_has_no_fabricated_keys_or_review_badge():
    legacy = _edge("orders", None, "users", None)
    legacy.pop("source")
    schema = _read(_tables(), [legacy])
    result = str(schema_prompt(**schema, query="orders users"))
    assert "orders -> users" in result
    assert " ON " not in result and "人工确认" not in result and "↔" not in result


def test_metadata_uses_the_same_direction_unique_scope_and_current_column_checks():
    graph = Mock(driver=True)
    graph.execute_query.return_value = [
        _edge(from_key_type="INT", to_key_type="BIGINT"), _edge(is_current=False), _edge(to_column=None),
        _edge(from_key_type="BIGINT", to_key_type="TEXT"), _edge(from_key_type="INT", to_key_type=None),
    ]
    rows = MetadataService(neo4j_client=graph).get_table_relations("users", database_id=0).data
    assert [(row.from_column, row.to_column) for row in rows] == [("buyer", "id")]
    query, params = graph.execute_query.call_args.args
    assert params == {"table_name": "users", "db": 0}
    for check in ("r.is_current", "r.schema_retired", "r.source", "join_db", "foreign_db",
                  "old.is_current", "duplicate <> old", "BELONGS_TO", "endNode(ownership)",
                  "from_key_type", "to_key_type", "join_db.is_current", "another_db"):
        assert check in query


def test_direct_prompt_never_picks_the_first_column_owner_for_a_mixed_table():
    raw = _read(_tables(), [_edge()])
    for column in raw["columns"]:
        column["database_id"] = 0
    raw["columns"][0]["database_id"] = "0"
    for _ in range(2):
        text = str(schema_prompt(**raw, query="orders users"))
        assert "orders" not in text and "人工确认" not in text and "↔" not in text
        raw["columns"].reverse()


def test_direct_schema_adapter_cannot_reintroduce_a_retired_column_or_withdrawn_review():
    raw = _read(_tables(), [_edge()])
    raw["columns"][0]["is_current"] = False
    raw["columns"][1]["schema_retired"] = True
    text = str(schema_prompt(**raw, query="orders users"))
    assert "buyer" not in text and "人工确认" not in text and "↔" not in text
    raw = _read(_tables(), [_edge()])
    raw["relationships"][0]["is_current"] = False
    text = str(schema_prompt(**raw, query="orders users"))
    assert "人工确认" not in text and " ON " not in text and "未验证" in text


def test_a_bridge_cannot_mix_columns_from_separate_databases():
    def key(name, db):
        return dict(column_name=name, database_id=db, column_type="INT", is_primary_key=True)

    catalog = {
        "books": {"book_id": key("book_id", 0)},
        "loans": {"book_id": key("book_id", 0), "user_id": key("user_id", "0")},
        "users": {"user_id": key("user_id", "0")},
    }
    assert not candidate_path("books", "users", catalog, list(catalog), "books users")
    for fields in catalog.values():
        for column in fields.values():
            column["database_id"] = 0
    assert len(candidate_path("books", "users", catalog, list(catalog), "books users")) == 2
    catalog["loans"]["user_id"]["is_current"] = False
    assert not candidate_path("books", "users", catalog, list(catalog), "books users")
