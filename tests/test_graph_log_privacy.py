"""图谱日志仅记录操作、异常类型和用来定位失败的错误编号。"""
from unittest.mock import MagicMock, Mock

import pytest
from loguru import logger
from neo4j.exceptions import AuthError, ServiceUnavailable

from core.knowledge.neo4j_client import Neo4jClient
from core.lineage.context import LineageContextBuilder
from core.lineage.sql_parser import HiveSqlLineageParser


@pytest.fixture
def graph_logs():
    messages = []
    sink_id = logger.add(messages.append, format="{message}")
    try:
        yield messages
    finally:
        logger.remove(sink_id)
    assert messages
    assert all(m.record["exception"] is None for m in messages)
    assert "private_" not in "".join(messages)


def _client():
    return Neo4jClient("bolt://private_host:7687", "private_reader", "private_password")


@pytest.mark.parametrize("failure", [None, AuthError, ServiceUnavailable, RuntimeError])
def test_connection_does_not_log_uri_or_driver_message(graph_logs, monkeypatch, failure):
    client = _client()
    driver = Mock()
    if failure:
        driver.verify_connectivity.side_effect = failure("private_details")
    monkeypatch.setattr("core.knowledge.neo4j_client.GraphDatabase.driver", Mock(return_value=driver))
    monkeypatch.setattr(client, "_ensure_graph_identity_constraints", Mock())
    assert client.connect() is (failure is None)
    if failure:
        assert failure.__name__ in "".join(graph_logs)


def test_query_and_graph_operations_keep_errors_out_of_logs(graph_logs):
    client = _client()
    client.driver = MagicMock()
    failure = RuntimeError("private_driver_details")
    client.driver.session.return_value.__enter__.return_value.run.side_effect = failure
    assert client.execute_query("RETURN 'private_literal'") == []
    with pytest.raises(RuntimeError, match="private_driver_details"):
        client.execute_query("RETURN 'private_literal'", raise_on_error=True)
    client._read_export_graph = Mock(side_effect=failure)
    assert client.export_knowledge_graph() == {}
    client._execute_write_batch = Mock(side_effect=failure)
    result = client.import_knowledge_graph({"nodes": [], "edges": []})
    error_id = result["error"].split()[-1]
    assert len(error_id) == 12 and f"error_id={error_id}" in "".join(graph_logs)
    assert "RuntimeError" in "".join(graph_logs)


def _assert_clear_failed(result, logs):
    assert result["nodes"] == result["relationships"] == 0
    assert "错误编号" in result["error"] and "private_" not in result["error"]
    error_id = result["error"].split()[-1]
    assert len(error_id) == 12 and f"error_id={error_id}" in "".join(logs)


@pytest.mark.parametrize("closed", [False, True])
def test_clear_fails_without_an_open_driver(graph_logs, closed):
    client = _client()
    if closed:
        client.driver = MagicMock(_closed=True)
    _assert_clear_failed(client.clear_knowledge_graph(), graph_logs)
    if closed:
        client.driver.session.assert_not_called()


@pytest.mark.parametrize("failure", [None, "consume", "commit"])
def test_clear_uses_one_transaction_and_only_returns_committed_counts(graph_logs, failure):
    client = _client()
    client.driver = MagicMock()
    session = client.driver.session.return_value.__enter__.return_value
    tx = Mock()
    consume = tx.run.return_value.consume
    consume.return_value.counters = Mock(nodes_deleted=15001, relationships_deleted=37)
    if failure == "consume":
        consume.side_effect = RuntimeError("private_driver_details")

    def execute_write(work):
        result = work(tx)
        if failure == "commit":
            raise RuntimeError("private_commit_details")
        return result

    session.execute_write.side_effect = execute_write
    result = client.clear_knowledge_graph()
    session.execute_write.assert_called_once()
    session.run.assert_not_called()
    tx.run.assert_called_once_with("MATCH (n) DETACH DELETE n")
    consume.assert_called_once_with()
    if failure:
        _assert_clear_failed(result, graph_logs)
        assert "RuntimeError" in "".join(graph_logs)
    else:
        assert result == {"nodes": 15001, "relationships": 37}


def test_lineage_errors_do_not_include_questions_or_sql(graph_logs, monkeypatch):
    failure = ValueError("private_business_data")
    graph = Mock()
    graph.execute_query.side_effect = failure
    assert LineageContextBuilder(graph).build_notes("private_question") == ""
    monkeypatch.setattr("core.lineage.sql_parser.sqlglot.parse", Mock(side_effect=failure))
    doc = HiveSqlLineageParser().parse("select private_column")
    assert doc.parse_issues[0].issue_code == "SQL_PARSE_ERROR"
    assert "".join(graph_logs).count("ValueError") == 2
