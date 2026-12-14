"""筛选权限、读取失败和跨页变化在 MCP 和问答链路中必须可区分。"""
import base64
from dataclasses import replace
from unittest.mock import Mock

import pytest

from core.agents.base import AgentContext, AgentInput
from core.agents.metadata_qa import MetadataQAAgent
from core.mcp_tools.metadata_client import MCPMetadataService
from core.metadata.models import MetadataSource
from core.metadata.service import MetadataService
from tests.e2.helpers import make_identity
from tests.e2.test_e2_2_metadata_graph import gateway, result


def _ask(service, identity, database, action):
    bridge = Mock()
    gw = gateway(service)
    bridge.call_tool.side_effect = lambda tool, args: gw.invoke(tool, args, identity)
    agent = MetadataQAAgent(AgentContext(metadata_service=MCPMetadataService(bridge)))
    return agent.execute(AgentInput(
        user_query="查询订单", conversation_id="c", message_id="m", intent="metadata_qa",
        parameters={"action": action, "table_names": ["orders"]},
        context={"target_database_id": database},
    ))


@pytest.mark.parametrize("visible", [[], ["orders"]])
def test_restricted_live_list_and_count_are_usable_but_not_claimed_as_full(visible):
    db = "live:postgresql"
    manager = Mock()
    manager.get_schema.return_value = {"tables": [{"name": name} for name in ["orders", "hidden"]]}
    identity = make_identity(databases={db}, tables=set(visible))
    service = MetadataService(live_manager=manager)
    tables = _ask(service, identity, db, "list_tables")
    count = _ask(service, identity, db, "count_tables")
    assert tables.status.value == count.status.value == "completed"
    assert [row["name"] for row in tables.data["tables"]] == visible
    assert count.data["count"] == len(visible)
    for answer in (tables, count):
        assert not answer.diagnostics["source_info"]["is_complete"]
        assert "授权范围" in answer.content
        assert "hidden" not in str(answer.to_dict()) and "共有 2 张表" not in answer.content


@pytest.mark.parametrize("tool, extra", [("list_tables", {}), ("get_table_schema", {"table_name": "orders"})])
def test_live_read_failure_is_not_a_successful_empty_result(tool, extra):
    manager = Mock()
    manager.get_schema.side_effect = RuntimeError("private driver error")
    db = "live:postgresql"
    service = MetadataService(live_manager=manager)
    response = gateway(service).invoke(tool, {"database_id": db, **extra}, make_identity())
    assert not response["ok"] and response["error"]["code"] == "UPSTREAM_UNAVAILABLE"
    assert "private" not in str(response)
    assert _ask(service, make_identity(), db, "count_tables").status.value == "failed"


def test_lineage_resolves_table_name_grants_only_inside_selected_database():
    graph = Mock()
    graph.execute_query.side_effect = [
        [{"id": "opaque-1", "name": "orders", "columns": []}],
        [{"allowed": True}],
        [{"id": "opaque-2", "name": "source"}],
    ]
    identity = make_identity(databases={"sales"}, tables={"orders", "source"})
    answer = _ask(MetadataService(neo4j_client=graph), identity, "sales", "lineage")
    assert answer.status.value == "completed" and "source" in answer.content
    _, permission, lineage = graph.execute_query.call_args_list
    for call in (permission, lineage):
        query, params = call.args
        assert params == {"id": "opaque-1", "db": "sales", "scopes": [["orders", "source"]] * 2}
        assert "coalesce(d.database_id, d.id) = $db" in query and "all(grants IN $scopes" in query
        assert call.kwargs["raise_on_error"] is True


@pytest.mark.parametrize("database", [None, "sales"])
def test_lineage_id_suffix_is_never_an_authoritative_table_name(database):
    graph = Mock()
    graph.execute_query.return_value = []
    args = {"table_id": "table:sales.orders"}
    if database:
        args["database_id"] = database
    response = gateway(MetadataService(neo4j_client=graph)).invoke(
        "get_lineage", args, make_identity(tables={"orders"}),
    )
    assert response["error"]["code"] == "PERMISSION_DENIED"
    assert not any("DERIVES_TO" in call.args[0] for call in graph.execute_query.call_args_list)


@pytest.mark.parametrize("change", ["actor", "service", "grants", "rows", "lookahead", "timestamp"])
@pytest.mark.parametrize("tool", ["list_tables", "search_columns"])
def test_metadata_cursor_binds_authorized_prefix_and_identity(tool, change):
    service = Mock()
    names = ["orders", "payments", "users"]
    observed_at = 10

    def query(*args, **kwargs):
        rows = [{"name": name, "table_name": name, "source_info": {"updated_at": observed_at}}
                for name in names]
        return result(rows, MetadataSource.NEO4J)

    getattr(service, tool).side_effect = query
    identity = make_identity(tables=set(names + ["replacement"]))
    args = {"database_id": "sales", "page_size": 1}
    if tool == "search_columns":
        args["keyword"] = "x"
    gw = gateway(service)
    first = gw.invoke(tool, args, identity)
    cursor = first["data"]["page"]["next_cursor"]
    raw = base64.urlsafe_b64decode(cursor + "===")
    assert b"orders" not in raw and identity.user.subject.encode() not in raw
    if change == "actor":
        identity = replace(identity, user=replace(identity.user, subject="another"))
    elif change == "service":
        identity = replace(identity, service=replace(identity.service, subject="another"))
    elif change == "grants":
        identity = replace(identity, service=replace(identity.service, allowed_tables=frozenset(names)))
    elif change == "rows":
        names[0] = "replacement"
    elif change == "lookahead":
        names[1] = "replacement"
    observed_at += 1
    second = gw.invoke(tool, {**args, "cursor": cursor}, identity)
    if change == "timestamp":
        assert second["data"]["data"][0]["name"] == "payments"
    else:
        assert not second["ok"] and second["error"]["code"] == "INVALID_CURSOR"
