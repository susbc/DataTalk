"""SQL 提示词中所有血缘查询都应继承已选知识库。"""
from unittest.mock import Mock

import pytest

from core.lineage.context import LineageContextBuilder
from core.lineage.queries import LineageQueryRepository


class _ScopedRepo:
    def __init__(self, database_id, count=1):
        self.database_id = database_id
        self.count = count
        self.calls = []

    def search_tables(self, terms, limit=8, database_id=None):
        self.calls.append(("search", None, database_id))
        return [{"id": f"table:{i}", "name": f"orders_{i}"} for i in range(self.count)]

    def table_columns(self, table_id, database_id=None):
        self.calls.append(("columns", table_id, database_id))
        if database_id == self.database_id and table_id == "table:other":
            return []
        key = "order_id" if database_id == self.database_id else "foreign_key"
        return [{"name": key, "is_primary_key": True}]

    def table_join_keys(self, table_id, database_id=None):
        self.calls.append(("join", table_id, database_id))
        key = "local_join" if database_id == self.database_id else "foreign_join"
        return [{"name": key, "usage_count": 1}]

    def column_lineage_for_table(self, table_id, limit=20, database_id=None):
        self.calls.append(("rules", table_id, database_id))
        expression = "local_rule" if database_id == self.database_id else "foreign_rule"
        return [{"expression": expression, "target_name": "amount", "relation_type": "DIRECT",
                 "confidence": 1.0, "verification_status": "PENDING"}]


@pytest.mark.parametrize("target", ["kb:warehouse", 0])
def test_candidate_and_extra_table_facts_use_the_same_scope(target):
    builder = LineageContextBuilder(None)
    repo = builder.repo = _ScopedRepo(target)
    notes = builder.build_notes(
        "orders", extra_table_ids=["table:other", "table:0", "table:db.details"], database_id=target,
    )
    assert "foreign" not in notes and "other" not in notes
    assert "orders_0" in notes and "details" in notes
    assert notes.count("local_rule") == notes.count("local_join") == notes.count("order_id") == 2
    assert all(db == target for _, _, db in repo.calls)
    assert [action for action, tid, _ in repo.calls if tid == "table:other"] == ["columns"]
    assert repo.calls.count(("columns", "table:db.details", target)) == 1


@pytest.mark.parametrize("count", [4, 5])
def test_extra_queries_stop_when_five_tables_have_been_selected(count):
    builder = LineageContextBuilder(None)
    repo = builder.repo = _ScopedRepo("kb", count=count)
    notes = builder.build_notes("orders", ["table:extra", "table:unused"], database_id="kb")
    assert notes.count("### 表") == 5
    assert len([call for call in repo.calls if call[0] == "columns"]) == 5
    assert all(tid != "table:unused" for _, tid, _ in repo.calls)


def _query(method, target):
    client = Mock()
    getattr(LineageQueryRepository(client), method)("table:orders", database_id=target)
    query, params = client.execute_query.call_args.args
    assert params["db"] == target and params["id"] == "table:orders"
    return " ".join(query.split())


@pytest.mark.parametrize("method", ["table_columns", "table_join_keys", "column_lineage_for_table"])
def test_repository_checks_database_membership_of_requested_table(method):
    query = _query(method, "kb")
    assert "$db IS NULL OR EXISTS" in query
    assert "(d:Database)-[:CONTAINS|HAS_TABLE]->(t)" in query
    assert "coalesce(d.database_id, d.id) = $db" in query
    assert "[:CONTAINS|HAS_COLUMN]" in query


def test_join_count_only_includes_peers_in_the_selected_database():
    query = _query("table_join_keys", "kb")
    assert "(d)-[:CONTAINS|HAS_TABLE]->(peer)" in query
    assert "count(DISTINCT r) AS usage_count" in query


def test_multi_source_rule_requires_every_input_before_applying_the_limit():
    query = _query("column_lineage_for_table", "kb")
    assert "(d:Database)-[:CONTAINS|HAS_TABLE]->(:Table)-[:CONTAINS|HAS_COLUMN]->(s)" in query
    assert "r.lineage_group_id" in query
    assert "WHEN r.lineage_group_id IS NULL THEN r.expression" in query
    assert query.index("all(edge IN inputs WHERE edge.in_scope)") < query.index("LIMIT $limit")
