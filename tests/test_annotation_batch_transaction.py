"""批量说明写入的离线事务边界。模拟写入只发生在事务副本，失败即丢弃。"""

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.knowledge import annotations, details, quality
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.neo4j_client import Neo4jClient


def _schema(columns=2):
    return dict(name="sales", uid="db-node", database_id=0, tables=[
        dict(uid=uid, name=uid, columns=[
            dict(uid=f"{uid}-col-{i}", name=f"col_{i}", data_type="INT", links=[])
            for i in range(columns)
        ], links=[], detached=False, inactive=False)
        for uid in ("table-b", "table-a")
    ])


def _client():
    client = Neo4jClient("bolt://unused", "user", "unused")
    client.driver = Mock()
    client.execute_query = Mock(side_effect=AssertionError("不可在事务外读取"))
    client.execute_write_transaction = Mock(side_effect=AssertionError("不应开启事务"))
    return client


def _updates(client, data):
    scope = annotations.AnnotationScope(client, data)
    return [(scope.prepare(f), f"  说明 {i} '参数'\n第二行  ")
            for i, f in enumerate(quality.inspect_schema(data).findings)]


def _offline_transaction(client, current, *, failure=None):
    state = SimpleNamespace(calls=[], rollbacks=0, commits=0, staged=0)

    def work(callback):
        draft = deepcopy(current)

        def run(statement, params):
            state.calls.append((statement, params))
            if statement == annotations._LOCK:
                locked = len(params["uids"]) - int(failure == "missing_lock")
                return Mock(**{"single.return_value": {"locked": locked}})
            if statement == details._DETAILS:
                db = params["db"]
                rows = [dict(kind="database", db=db, info={k: v for k, v in draft.items() if k != "tables"})]
                rows.extend(dict(kind="table", db=db, info=t) for t in draft["tables"])
                return Mock(**{"data.return_value": rows})
            assert statement == annotations._UPDATE_BATCH
            objects = {o["uid"]: o for t in draft["tables"] for o in (t, *t["columns"])}
            for row in params["rows"]:
                objects[row["uid"]]["comment"] = row["text"]
                state.staged += 1
                if failure == "partial":
                    break
                if failure == "driver":
                    raise RuntimeError("private driver details")
            return Mock(**{"single.return_value": {"written": state.staged}})

        try:
            result = callback(SimpleNamespace(run=run))
        except Exception:
            state.rollbacks += 1
            raise
        state.commits += 1
        current.update(draft)
        return result

    client.execute_write_transaction = Mock(side_effect=work)
    return state


def test_one_hundred_rows_lock_once_revalidate_once_and_bulk_write_once():
    client, data = _client(), _schema(49)
    updates = _updates(client, data)[::-1]
    assert len(updates) == annotations.MAX_ANNOTATIONS == 100
    state = _offline_transaction(client, data)
    assert annotations.save_annotations(client, updates) == 100
    client.execute_write_transaction.assert_called_once()
    client.execute_query.assert_not_called()
    assert state.commits == 1 and state.rollbacks == 0
    assert [q for q, _ in state.calls] == [annotations._LOCK, details._DETAILS, annotations._UPDATE_BATCH]
    assert "ORDER BY elementId(n)" in annotations._LOCK
    assert state.calls[0][1]["uids"] == ["db-node", "table-a", "table-b"] + sorted(
        c["uid"] for t in data["tables"] for c in t["columns"])
    assert state.calls[1][1] == {"db": 0}
    query, params = state.calls[2]
    assert "UNWIND $rows" in query and "SET n.comment = row.text" in query and "参数" not in query
    assert "n.description" in query and "n.snapshot_managed" in query and "n.schema_retired" in query
    saved = {o["uid"]: o["comment"] for t in data["tables"] for o in (t, *t["columns"])}
    assert saved == {(a.finding.column_uid or a.finding.table_uid): v.strip() for a, v in updates}
    assert len(params["rows"]) == len(saved)


def test_duplicate_foreign_malformed_or_oversized_batches_never_start_transaction():
    client, data = _client(), _schema()
    one, two, *_ = _updates(client, data)
    bad = [[], [one] * 101, [one, one], [one, (one[0], "different")], [(None, "invalid")]]
    for changes in ({"database_id": "0"}, {"database_id": False}, {"database_id": 0.0},
                    {"database_uid": "other"}, {"database_uid": "  "}):
        bad.append([one, (replace(two[0], **changes), two[1])])
    bad.extend([one, (two[0], value)] for value in ("", " \n", "x\0", None, "长" * 501, " " + "a" * 500))
    for updates in bad:
        with pytest.raises(annotations.AnnotationError):
            annotations.save_annotations(client, updates)
    client.execute_write_transaction.assert_not_called()


@pytest.mark.parametrize("change", [
    "retired", "existing_comment", "description", "snapshot", "managed", "semantic",
    "foreign", "wrong_table", "duplicate", "shared", "stale", "fingerprint", "account",
])
def test_last_invalid_item_aborts_before_any_comment_write(change):
    client, data = _client(), _schema()
    updates = _updates(client, data)
    table = data["tables"][-1]
    last = table["columns"][-1]
    if change == "retired":
        last["schema_retired"] = True
    elif change == "existing_comment":
        last["comment"] = "other user"
    elif change == "description":
        last["description"] = "source text"
    elif change == "snapshot":
        data["snapshot_id"] = "snapshot"
    elif change == "managed":
        last["snapshot_managed"] = True
    elif change == "semantic":
        data["source"] = "git_semantic_model"
    elif change == "foreign":
        last["database_id"] = "0"
    elif change == "wrong_table":
        last["table_name"] = "table-b"
    elif change == "duplicate":
        table["columns"].append(dict(last, uid="another"))
    elif change == "shared":
        data["tables"][0]["columns"].append(dict(last, name="shared"))
    elif change == "stale":
        last["data_type"] = "DECIMAL"
    elif change == "fingerprint":
        updates[-1] = (replace(updates[-1][0], fingerprint="wrong"), "note")
    else:
        client.user = "other"
    before = deepcopy(data)
    state = _offline_transaction(client, data)
    with pytest.raises(GraphConflict):
        annotations.save_annotations(client, updates)
    assert state.rollbacks == 1 and state.commits == state.staged == 0
    assert data == before and len(state.calls) == 2


@pytest.mark.parametrize("failure", ["missing_lock", "partial", "driver"])
def test_missing_locks_short_writes_and_driver_errors_rollback_whole_batch(failure):
    client, data = _client(), _schema()
    updates, before = _updates(client, data), deepcopy(data)
    state = _offline_transaction(client, data, failure=failure)
    with pytest.raises(annotations.AnnotationError) as error:
        annotations.save_annotations(client, updates)
    assert "private" not in str(error.value)
    assert state.staged == (0 if failure == "missing_lock" else 1)
    assert data == before and state.rollbacks == 1 and state.commits == 0


def test_csv_fingerprint_survives_a_new_driver_but_remains_scoped_to_schema_and_account():
    first, second, data = _client(), _client(), _schema()
    target = _updates(first, data)[1][0]
    data["tables"].reverse()
    data["tables"][-1]["columns"].reverse()
    fresh = annotations.prepare_annotation(second, data, target.finding)
    assert fresh.revision != target.revision and fresh.fingerprint == target.fingerprint
    assert len(target.fingerprint) == 64 and "table-" not in target.fingerprint
    for key in ("uri", "user", "database"):
        client = _client()
        setattr(client, key, "other")
        assert annotations.prepare_annotation(client, data, target.finding).fingerprint != target.fingerprint
    for change in ("uid", "database_id", "column"):
        other = deepcopy(data)
        if change == "column":
            other["tables"][-1]["columns"][-1]["data_type"] = "VARCHAR"
        else:
            other[change] = "0" if change == "database_id" else "recreated"
        assert annotations.prepare_annotation(second, other, target.finding).fingerprint != target.fingerprint
