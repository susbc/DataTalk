"""图谱写入只有一个提交点。"""
from unittest.mock import MagicMock, Mock

import pytest

from core.knowledge.neo4j_client import Neo4jClient


def _client():
    client = Neo4jClient("bolt://unused", "test", "test")
    client.driver = MagicMock()
    session = client.driver.session.return_value.__enter__.return_value
    committed = []

    def transaction(work):
        pending = []
        tx = Mock()

        def run(query, params):
            if query == "FAIL":
                raise RuntimeError("failed")
            pending.append(query)
            return Mock()

        tx.run.side_effect = run
        work(tx)
        committed.extend(pending)

    session.execute_write.side_effect = transaction
    return client, session, committed


def test_failure_after_previous_chunk_boundary_leaves_no_commit():
    client, session, committed = _client()
    with pytest.raises(RuntimeError, match="failed"):
        with client.atomic_writes():
            for _ in range(2000):
                client._execute_write("WRITE")
            client._execute_write("FAIL")
    assert not committed
    session.execute_write.assert_called_once()


def test_overwrite_runs_target_check_before_deleting_anything():
    client, _, committed = _client()
    client._verify_import_targets = Mock(side_effect=ValueError("conflict"))
    payload = {"nodes": [{"label": "Database", "properties": {"database_id": 1, "name": "demo"}}], "edges": []}
    result = client.import_knowledge_graph(payload, overwrite=True)
    assert "error" in result and not committed
    client._verify_import_targets.assert_called_once()
    tx, doc = client._verify_import_targets.call_args.args
    assert doc == payload
    tx.run.assert_not_called()


@pytest.mark.parametrize("failed_read", [0, 1])
def test_failed_export_read_cannot_become_an_empty_backup(failed_read):
    client, _, _ = _client()
    def read(query, parameters=None, *, raise_on_error=False):
        # 节点和关系通过同一条只读查询取得，也要覆盖已经读到部分节点后失败的情况。
        if failed_read:
            yield {"node_id": "a", "labels": ["Database"], "properties": {"name": "example"}, "outgoing": []}
        if raise_on_error:
            raise RuntimeError("offline")

    client.execute_query = read
    assert client.export_knowledge_graph() == {}


def test_preview_failure_never_offers_a_direct_import(monkeypatch):
    from app.pages import knowledge_management as page

    client, session, _ = _client()
    session.run.side_effect = RuntimeError("private driver details")
    ui = MagicMock()
    ui.session_state.app_context.neo4j_client = client
    ui.columns.return_value = [MagicMock() for _ in range(3)]
    ui.button.return_value = False
    ui.file_uploader.return_value.size = None
    ui.file_uploader.return_value.getvalue.return_value = b'{"databases":[{"database_id":0,"name":"sales"}]}'
    monkeypatch.setattr(page, "st", ui)
    monkeypatch.setattr(page, "NEO4J_ENABLED", True)
    monkeypatch.setattr(page, "render_page_header", Mock())
    monkeypatch.setattr(page, "_t", lambda text: text)
    page.show_knowledge_management()
    ui.error.assert_called_once()
    assert "暂停导入" in ui.error.call_args.args[0]
    assert [call.args[0] for call in ui.button.call_args_list] == ["导出"]


def test_overwrite_confirmation_is_bound_to_upload_and_target():
    from app.pages.knowledge_management import _import_key

    client, _, _ = _client()
    target = [{"database_id": 0, "name": "sales"}]
    original = _import_key(client, "first", target)
    assert original == _import_key(client, "first", target)
    assert original != _import_key(client, "second", target)
    assert original != _import_key(client, "first", [{"database_id": 1, "name": "sales"}])
    client.database = "another"
    assert original != _import_key(client, "first", target)
