"""命名连接的图谱目标预览与写事务必须指向同一知识库。"""

import sqlite3
from unittest.mock import MagicMock, Mock

import pytest

from core.knowledge.neo4j_client import Neo4jClient
from core.live_db.manager import LiveDbError
from core.live_db.metadata_builder import build_three_layer_graph, plan_live_build


@pytest.fixture
def connection(tmp_path):
    path = tmp_path / "orders.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE orders(id INTEGER)")
    return {"name": "订单", "id": "orders", "dialect": "sqlite", "database": str(path)}


def _graph(rows):
    """使用真实批处理代码，把驱动提交替换为仅记录调用的事务。"""
    client = Neo4jClient("bolt://unused", "tester", "unused")
    client.driver = MagicMock()
    client.execute_query = Mock(return_value=rows)
    session = client.driver.session.return_value.__enter__.return_value
    tx = Mock()
    session.execute_write.side_effect = lambda work: work(tx)

    def run(query, params):
        if "ORDER BY uid" in query:
            return Mock(data=lambda: rows)
        if "AS conflicts" in query:
            return Mock(data=lambda: [{"databases": 1, "tables": 1, "columns": 1, "conflicts": 0}])
        return Mock()

    tx.run.side_effect = run
    return client, tx


@pytest.mark.parametrize("owner", ["livedb:orders", "livedb:orders:other", 0])
def test_other_owner_is_kept_and_rebuild_uses_the_same_versioned_name(connection, owner):
    rows = [{"database_id": owner, "name": "订单"}]
    client, tx = _graph(rows)
    target = plan_live_build(client, connection)
    assert target.preserved_id == owner
    assert target.conflict and not target.existing and target.name.startswith("订单 [")
    assert target.database_id.startswith("livedb:orders:")
    assert target == plan_live_build(client, connection)
    assert client.execute_query.call_args.args[2] is True
    assert "SET " not in client.execute_query.call_args.args[0]
    assert str(connection["database"]) not in repr(client.execute_query.call_args)

    build_three_layer_graph(connection, client, expected_target=target)
    calls = [call.args for call in tx.run.call_args_list]
    assert "SET d.name = d.name" in calls[0][0]
    assert "CREATE (d:Database" in calls[1][0]
    assert calls[1][1] == {"database_id": target.database_id, "name": target.name}
    assert calls[2][1]["databases"][0]["name"] == target.name
    assert calls[2][1]["databases"][0]["database_id"] == target.database_id
    assert all("DELETE" not in query for query, _ in calls)

    rows.append({"database_id": target.database_id, "name": target.name})
    again = plan_live_build(client, connection)
    assert again.existing and again.conflict and again.name == target.name
    tx.run.reset_mock()
    build_three_layer_graph(connection, client, expected_target=again)
    assert all("CREATE (d:Database" not in call.args[0] for call in tx.run.call_args_list)


def test_preview_conversations_distinguishes_typed_and_unverified_ids(tmp_path):
    from core.conversation.store import ConversationStore

    store = ConversationStore(str(tmp_path / "conversations.db"))
    try:
        for key in [0, "0", "0", "livedb:orders", None]:
            store.create_conversation(database_id=key)
        with store._connect() as conn:
            conn.execute("UPDATE conversations SET database_id='0' WHERE database_id IS NULL")
        assert store.count_graph_conversations(0) == 1
        assert store.count_graph_conversations("0") == 2
        assert store.count_graph_conversations("livedb:orders") == 1
        assert store.count_graph_conversations("livedb:orders:other") == 0
    finally:
        store.close()


def test_alternate_name_is_never_reassigned(connection):
    rows = [{"database_id": "previous", "name": "订单"}]
    client, _ = _graph(rows)
    alternate = plan_live_build(client, connection).name
    rows.append({"database_id": "another", "name": alternate})
    with pytest.raises(LiveDbError, match="已占用"):
        plan_live_build(client, connection)


@pytest.mark.parametrize("change", ["managed", "duplicate", "alias", "dialect", "ambiguous_name"])
def test_unverifiable_or_managed_target_is_rejected(connection, change):
    rows = []
    client, _ = _graph(rows)
    target = plan_live_build(client, connection)
    assert not target.existing and not target.conflict and target.name == connection["name"]
    row = {"database_id": target.database_id, "name": target.name}
    rows.append(row)
    if change == "managed":
        row["snapshot_managed"] = True
    elif change == "duplicate":
        rows.append(dict(row, name="同 ID"))
    elif change == "alias":
        row["node_id"] = row.pop("database_id")
    elif change == "dialect":
        row["db_type"] = "mysql"
    else:
        rows.append(dict(row, database_id="other"))
    with pytest.raises(LiveDbError):
        plan_live_build(client, connection)


@pytest.mark.parametrize("change", ["new_owner", "replaced", "managed", "revision", "graph"])
def test_transaction_rechecks_approved_target_before_upserts(connection, change):
    rows = []
    client, tx = _graph(rows)
    initial = plan_live_build(client, connection)
    row = {"database_id": initial.database_id, "uid": "first", "name": "订单"}
    if change != "new_owner":
        rows.append(row)
    approved = plan_live_build(client, connection)
    if change == "new_owner":
        rows.append(row)
    elif change == "replaced":
        row["uid"] = "new"
    elif change == "managed":
        row["snapshot_managed"] = True
    elif change == "revision":
        row["updated_at"] = "new"
    else:
        client.database = "another"
    with pytest.raises(LiveDbError):
        build_three_layer_graph(connection, client, expected_target=approved)
    tx.run.assert_called_once()
    assert "ORDER BY uid" in tx.run.call_args.args[0]


def test_failed_preview_aborts_even_for_a_direct_build(connection):
    client, tx = _graph([])
    client.execute_query.side_effect = ConnectionError()
    with pytest.raises(ConnectionError):
        build_three_layer_graph(connection, client)
    tx.run.assert_not_called()
