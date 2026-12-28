"""质量面板补充说明只写空白 comment，在同一事务内重新检查归属和字段定义。"""
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock

import pytest

from core.knowledge import annotations, details, quality
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.neo4j_client import Neo4jClient


@pytest.fixture
def client():
    client = Neo4jClient("bolt://offline", "test", "unused")
    client.driver = Mock()
    client.execute_query = Mock(side_effect=AssertionError("事务外不读取"))
    return client


@pytest.fixture
def data():
    return dict(name="demo", database_id=0, uid="d", tables=[
        dict(name="orders", uid="t", schema="warehouse", detached=False, schema_owner=0,
             columns=[dict(name="sku", uid="c", table_name="orders", data_type="TEXT",
                           comment="  ", description="", inactive=False, links=[])],
             inactive=False, links=[])
    ])


def _finding(data, code="column_comment"):
    return next(f for f in quality.inspect_schema(data).findings if f.code == code)


def _transaction(client, current, *, locked=3, written=1):
    db = current["database_id"]
    rows = [dict(kind="database", db=db, info={k: v for k, v in current.items() if k != "tables"})]
    rows.extend(dict(kind="table", db=db, info=t) for t in current["tables"])
    tx = Mock()
    tx.run.side_effect = [
        Mock(**{"single.return_value": {"locked": locked}}),
        Mock(**{"data.return_value": rows}),
        Mock(**{"single.return_value": {"written": written}}),
    ]
    client.execute_write_transaction = Mock(side_effect=lambda work: work(tx))
    return tx


@pytest.mark.parametrize("code,ids", [("table_comment", ["d", "t"]), ("column_comment", ["d", "t", "c"])])
def test_annotation_binds_one_target_and_passes_text_as_parameter(client, data, code, ids):
    plan = annotations.prepare_annotation(client, data, _finding(data, code))
    tx = _transaction(client, deepcopy(data), locked=len(ids))
    value = " 顾客的 '商品' 编号 "
    annotations.save_annotation(client, plan, value)
    calls = tx.run.call_args_list
    assert [args.args[0] for args in calls] == [annotations._LOCK, details._DETAILS, annotations._UPDATE]
    assert calls[0].args[1] == {"uids": ids} and calls[1].args[1] == {"db": 0}
    assert calls[2].args[1] == {"uid": ids[-1], "text": value.strip()}
    assert "SET n.comment = $text" in calls[2].args[0] and value.strip() not in calls[2].args[0]
    client.execute_query.assert_not_called()
    client.execute_write_transaction.assert_called_once()


@pytest.mark.parametrize("change", [
    "snapshot", "managed_column", "foreign", "detached", "disabled", "wrong_table", "renamed",
    "duplicate", "existing", "filled", "type", "switch", "recreated", "other_id", "new_account",
])
def test_confirmed_annotation_is_revalidated_under_lock(client, data, change):
    target = annotations.prepare_annotation(client, data, _finding(data))
    table = data["tables"][0]
    col = table["columns"][0]
    if change == "snapshot":
        data["snapshot_managed"] = True
    elif change == "managed_column":
        col["snapshot_managed"] = True
    elif change == "foreign":
        col["database_id"] = "0"
    elif change == "detached":
        table["detached"] = True
    elif change == "disabled":
        table["inactive"] = True
    elif change == "wrong_table":
        col["table_name"] = "other"
    elif change == "renamed":
        data["name"] = "new"
    elif change == "duplicate":
        table["columns"].append(dict(col, uid="other"))
    elif change == "existing":
        col["description"] = "source metadata"
    elif change == "filled":
        col["comment"] = "another user's note"
    elif change == "type":
        col["data_type"] = "BIGINT"
    elif change == "switch":
        client.driver = Mock()
    elif change == "recreated":
        data["uid"] = "new-db"
    elif change == "other_id":
        data["database_id"] = "0"
    else:
        client.user = "other"
    tx = _transaction(client, data)
    with pytest.raises(GraphConflict):
        annotations.save_annotation(client, target, "new note")
    assert all(call.args[0] != annotations._UPDATE for call in tx.run.call_args_list)


def test_invalid_input_or_finding_never_reaches_transaction(client, data):
    finding = _finding(data)
    target = annotations.prepare_annotation(client, data, finding)
    for bad in (replace(finding, code="empty_table"), replace(finding, column_uid="unknown"),
                replace(finding, column="other")):
        with pytest.raises(GraphConflict):
            annotations.prepare_annotation(client, data, bad)
    client.execute_write_transaction = Mock()
    for text in ("", "  ", None, "too\x00long", "a" * 501):
        with pytest.raises(GraphConflict):
            annotations.save_annotation(client, target, text)
    client.execute_write_transaction.assert_not_called()


def test_annotation_fails_closed_and_does_not_disclose_driver_errors(client, data):
    target = annotations.prepare_annotation(client, data, _finding(data))
    tx = _transaction(client, data, locked=2)
    with pytest.raises(GraphConflict):
        annotations.save_annotation(client, target, "note")
    assert tx.run.call_count == 1
    _transaction(client, data, written=0)
    with pytest.raises(GraphConflict):
        annotations.save_annotation(client, target, "note")
    client.execute_write_transaction = Mock(side_effect=RuntimeError("private connection"))
    with pytest.raises(annotations.AnnotationError) as caught:
        annotations.save_annotation(client, target, "note")
    assert "private" not in str(caught.value)
