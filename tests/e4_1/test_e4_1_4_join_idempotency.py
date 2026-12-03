"""E4.1.4 JOIN 来源 SQL 身份、事务幂等与回滚测试。"""
from __future__ import annotations

import copy

import pytest

from core.graph_builder.loader.weight_initializer import (
    JOIN_LEARNING_VERSION, build_join_learning_event, rebalance_with_history,
)
from core.knowledge.neo4j_client import _GRAPH_IDENTITY_CONSTRAINTS


def joins():
    return [{
        "left_table": "orders", "right_table": "users", "from_column": "user_id",
        "to_column": "id", "join_type": "LEFT JOIN", "join_condition": "orders.user_id = users.id",
    }]


def test_event_identity_is_stable_and_scoped_by_source_sql_and_algorithm_version():
    unordered = joins() + [{**joins()[0], "right_table": "customers"}]
    first = build_join_learning_event(unordered, source_sql_id="history-1", sql_sha256="a" * 64)
    reordered = list(reversed(unordered))
    same = build_join_learning_event(reordered, source_sql_id="history-1", sql_sha256="a" * 64)
    assert first["event_id"] == same["event_id"]
    assert first["join_learning_version"] == JOIN_LEARNING_VERSION
    assert first["identity_basis"] == "source_sql_id+sql_sha256+algorithm_version"
    different_sql = build_join_learning_event(joins(), source_sql_id="history-1", sql_sha256="b" * 64)
    different_source = build_join_learning_event(joins(), source_sql_id="history-2", sql_sha256="a" * 64)
    assert len({first["event_id"], different_sql["event_id"], different_source["event_id"]}) == 3


def test_join_content_alone_cannot_create_automatic_history_identity():
    with pytest.raises(ValueError, match="source_sql_id.*sql_sha256"):
        build_join_learning_event(joins())
    with pytest.raises(ValueError, match="source_sql_id.*sql_sha256"):
        build_join_learning_event(copy.deepcopy(joins()), source_sql_id="history-1")
    with pytest.raises(ValueError, match="source_sql_id.*sql_sha256"):
        build_join_learning_event(joins(), sql_sha256="a" * 64)


def test_explicit_event_id_is_supported_with_caller_owned_deduplication_boundary():
    event = build_join_learning_event(joins(), event_id="d" * 64)
    assert event["event_id"] == "d" * 64
    assert event["identity_basis"] == "explicit_event_id"
    assert event["source_sql_id"].startswith("explicit_event:")
    assert "SELECT" not in str(event)


def test_invalid_identity_and_learning_rate_fail_closed():
    with pytest.raises(ValueError, match="sql_sha256"):
        build_join_learning_event(joins(), source_sql_id="history-1", sql_sha256="not-a-hash")
    with pytest.raises(ValueError, match="event_id"):
        build_join_learning_event(joins(), event_id="invalid")
    with pytest.raises(ValueError, match="eta"):
        rebalance_with_history(joins(), object(), eta=1.1)


class Record:
    def __init__(self, data):
        self._data = data

    def data(self):
        return self._data


class Result:
    def __init__(self, records=()):
        self.records = list(records)

    def __iter__(self):
        return iter(self.records)

    def consume(self):
        return None


class JoinTx:
    def __init__(self, state):
        self.state = state

    def run(self, query, params):
        if "MATCH (b:JoinLearningBatch" in query and "RETURN b.event_id" in query:
            exists = params["event_id"] in self.state["batches"]
            return Result([Record({"event_id": params["event_id"]})] if exists else [])
        if "CREATE (b:JoinLearningBatch)" in query:
            if params["event_id"] in self.state["batches"]:
                raise RuntimeError("unique event constraint")
            self.state["batches"][params["event_id"]] = dict(params)
            self.state.update(params)
            return Result()
        if "RETURN from.database_id as database_id" in query:
            return Result([Record({"database_id": "db-a"})])
        if "RETURN to.database_id as database_id" in query:
            return Result([Record({"database_id": "db-b"})])
        if "RETURN r.weight as weight" in query:
            return Result([Record({
                "weight": self.state["weight"], "occurrence_count": self.state["occurrence_count"],
                "join_type": "LEFT JOIN",
            })])
        if "SET r.weight = $new_weight" in query:
            if self.state["fail_update"]:
                raise RuntimeError("injected weight failure")
            self.state["weight"] = params["new_weight"]
            self.state["occurrence_count"] = params["new_count"]
            return Result()
        if "SET b.batch_state='completed'" in query:
            self.state["batch_state"] = "completed"
            self.state["batches"][params["event_id"]]["batch_state"] = "completed"
            return Result()
        raise AssertionError(f"未预期的查询：{query}")


class FakeJoinClient:
    def __init__(self):
        self.state = {
            "event_id": None, "weight": 0.5, "occurrence_count": 3,
            "fail_update": False, "batch_state": None, "batches": {},
        }
        self.commits = 0
        self.rollbacks = 0

    def execute_write_transaction(self, work):
        before = copy.deepcopy(self.state)
        try:
            result = work(JoinTx(self.state))
            self.commits += 1
            return result
        except Exception:
            self.state = before
            self.rollbacks += 1
            raise


def test_existing_join_increments_once_and_duplicate_does_not_recalculate():
    client = FakeJoinClient()
    kwargs = {"source_sql_id": "history-1", "sql_sha256": "a" * 64}
    first = rebalance_with_history(joins(), client, eta=0.1, **kwargs)
    assert first["updated"] == 1 and first["duplicate"] == 0
    assert client.state["occurrence_count"] == 4
    assert client.state["weight"] == pytest.approx(0.55)
    second = rebalance_with_history(joins(), client, eta=0.9, **kwargs)
    assert second == {
        "updated": 0, "created": 0, "unchanged": 0, "duplicate": 1,
        "event_id": first["event_id"],
    }
    assert client.state["occurrence_count"] == 4
    assert client.state["weight"] == pytest.approx(0.55)
    assert client.commits == 2


def test_different_sql_with_identical_join_is_learned_separately():
    client = FakeJoinClient()
    first = rebalance_with_history(
        joins(), client, source_sql_id="history-1", sql_sha256="a" * 64,
    )
    second = rebalance_with_history(
        copy.deepcopy(joins()), client, source_sql_id="history-2", sql_sha256="b" * 64,
    )
    assert first["event_id"] != second["event_id"]
    assert first["updated"] == second["updated"] == 1
    assert client.state["occurrence_count"] == 5
    assert len(client.state["batches"]) == 2
    repeated = rebalance_with_history(
        joins(), client, source_sql_id="history-2", sql_sha256="b" * 64,
    )
    assert repeated["duplicate"] == 1
    assert client.state["occurrence_count"] == 5


def test_failed_weight_update_rolls_back_marker_and_weight():
    client = FakeJoinClient()
    client.state["fail_update"] = True
    with pytest.raises(RuntimeError, match="injected weight failure"):
        rebalance_with_history(joins(), client, source_sql_id="history-1", sql_sha256="a" * 64)
    assert client.rollbacks == 1
    assert client.state["event_id"] is None
    assert client.state["occurrence_count"] == 3
    assert client.state["weight"] == 0.5
    assert client.state["batches"] == {}


def test_join_batch_unique_constraint_is_installed_with_existing_constraints():
    assert any(
        "JoinLearningBatch" in statement and "event_id IS UNIQUE" in statement
        for statement in _GRAPH_IDENTITY_CONSTRAINTS
    )
