"""查询关系和血缘时，始终携带当前选择，不能用别库的同名表补齐。"""

from unittest.mock import Mock

import pytest

from core.agents.base import AgentContext, AgentInput
from core.agents.metadata_qa import MetadataQAAgent
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.metadata.models import (
    LineageInfo, MetadataQueryResult, MetadataSource, SourceInfo, TableInfo, TableSchema,
)
from core.metadata.service import MetadataService


def _request(target, action, **kwargs):
    return AgentInput(
        user_query="查询订单", conversation_id="c", message_id="m", intent="metadata_qa",
        parameters={"action": action, "table_names": ["orders"], "database_id": "old", **kwargs},
        context={"target_database_id": target, "current_task": {"database_connection_id": "old"}},
    )


@pytest.mark.parametrize("target", [0, "sales"])
def test_graph_selection_applies_to_relations_lineage_and_optimizer(target):
    service = Mock()
    source = SourceInfo(MetadataSource.NEO4J, is_complete=True)
    service.get_table_schema.return_value = MetadataQueryResult(
        TableSchema(TableInfo("sales.orders", "orders", target)), source,
    )
    service.get_table_relations.return_value = MetadataQueryResult([], source)
    service.get_table_lineage.return_value = MetadataQueryResult(
        LineageInfo("sales.orders", "upstream", 3), source,
    )
    ctx = AgentContext(metadata_service=service)
    qa = MetadataQAAgent(ctx)
    qa.execute(_request(target, "table_relations"))
    service.get_table_relations.assert_called_once_with("orders", database_id=target)
    qa.execute(_request(target, "lineage"))
    service.get_table_schema.assert_called_once_with(target, "orders")
    service.get_table_lineage.assert_called_once_with("sales.orders", "upstream", 3, database_id=target)
    service.get_table_relations.reset_mock()
    request = _request(target, "sql_optimize", sql="SELECT id FROM orders")
    SQLOptimizationAgent(ctx)._get_schema_context(request, request.parameters)
    service.get_table_relations.assert_called_once_with("orders", database_id=target)


def test_missing_scoped_table_does_not_fall_back_to_a_global_lineage_id():
    service = Mock()
    service.get_table_schema.return_value = MetadataQueryResult(None, SourceInfo(MetadataSource.NEO4J))
    response = MetadataQAAgent(AgentContext(metadata_service=service)).execute(_request("sales", "lineage"))
    service.get_table_lineage.assert_not_called()
    assert response.status.value == "waiting_for_input" and "orders" in response.content
    assert [artifact.type for artifact in response.artifacts] == ["clarification"]


def test_relationship_and_every_lineage_hop_require_the_selected_graph():
    graph = Mock()
    graph.execute_query.return_value = []
    service = MetadataService(neo4j_client=graph)
    service.get_table_relations("orders", database_id="sales")
    query, params = graph.execute_query.call_args.args
    assert params == {"db": "sales", "table_name": "orders"}
    assert "all(node IN [t1, t2]" in query
    for direction in ("upstream", "downstream"):
        service.get_table_lineage("sales.orders", direction, database_id="sales")
        query, params = graph.execute_query.call_args.args
        assert "all(node IN nodes(path)" in query
        assert "coalesce(d.database_id, d.id) = $db" in query
        assert params == {"id": "sales.orders", "db": "sales", "scopes": []}


@pytest.mark.parametrize("action", [
    "graph_stats", "list_databases", "count_tables", "list_tables", "table_schema",
    "table_relations", "search_columns", "lineage",
])
def test_graph_read_failure_cannot_be_reported_as_an_empty_catalog(action):
    graph = Mock()

    def unavailable(query, parameters=None, *, raise_on_error=False):
        if raise_on_error:
            raise RuntimeError("private driver details")
        return []

    graph.execute_query.side_effect = unavailable
    agent = MetadataQAAgent(AgentContext(metadata_service=MetadataService(neo4j_client=graph)))
    answer = agent.execute(_request("sales", action, keyword="id"))
    assert answer.status.value == "failed"
    assert not answer.artifacts and "private driver details" not in str(answer.to_dict())


def test_valid_zero_counts_are_not_failures():
    graph = Mock()
    graph.execute_query.side_effect = [
        [{"databases": 1, "tables": 0, "columns": 0, "relationships": 0}], [],
    ]
    agent = MetadataQAAgent(AgentContext(metadata_service=MetadataService(neo4j_client=graph)))
    stats = agent.execute(_request("sales", "graph_stats"))
    count = agent.execute(_request("sales", "count_tables"))
    assert stats.status.value == count.status.value == "completed"
    assert stats.data["databases"] == 1 and stats.data["columns"] == count.data["count"] == 0
