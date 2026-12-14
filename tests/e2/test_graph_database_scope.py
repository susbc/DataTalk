"""远程关系及血缘调用必须遵守用户和服务两侧的数据库权限。"""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from core.mcp_tools.metadata_client import MCPMetadataService
from core.metadata.service import MetadataService
from tests.e2.helpers import make_identity
from tests.e2.test_e2_2_metadata_graph import FakeMetadata, gateway


@pytest.mark.parametrize("tool, params", [
    ("get_table_relations", {"table_name": "orders"}),
    ("get_lineage", {"table_id": "table:db-1.orders"}),
])
@pytest.mark.parametrize("limited", ["user", "service"])
def test_only_globally_authorized_callers_can_omit_database(tool, params, limited):
    fake = FakeMetadata()
    gw = gateway(fake)
    identity = make_identity()
    principal = replace(getattr(identity, limited), allowed_databases=frozenset({"db-1"}))
    identity = replace(identity, **{limited: principal})
    missing = gw.invoke(tool, params, identity)
    assert missing["error"]["code"] == "DATABASE_SCOPE_REQUIRED"
    for database_id in ("db-2", "live:mysql"):
        denied = gw.invoke(tool, {**params, "database_id": database_id}, identity)
        assert denied["error"]["code"] == "PERMISSION_DENIED"
    assert not fake.calls


def test_client_and_gateway_propagate_scope_to_domain():
    fake = FakeMetadata()
    fake.get_table_relations = Mock(return_value=fake.get_table_relations("orders"))
    fake.get_table_lineage = Mock(return_value=fake.get_table_lineage("table:db-1.orders"))
    gw = gateway(fake)
    identity = make_identity(databases={"db-1"})
    transport = Mock()
    transport.call_tool.side_effect = lambda tool, args: gw.invoke(tool, args, identity)
    service = MCPMetadataService(transport)
    assert service.get_table_relations("orders", database_id="db-1").data
    assert service.get_table_lineage("table:db-1.orders", database_id="db-1").data
    fake.get_table_relations.assert_called_once_with("orders", database_id="db-1")
    fake.get_table_lineage.assert_called_once_with("table:db-1.orders", "upstream", 3, database_id="db-1")


def test_both_principals_must_allow_intermediate_lineage_nodes():
    graph = Mock()
    graph.execute_query.return_value = []
    gw = gateway(MetadataService(neo4j_client=graph))
    identity = make_identity(databases={"sales"}, tables={"orders", "user_allowed"})
    identity = replace(identity, service=replace(identity.service, allowed_tables=frozenset({"orders", "service_allowed"})))
    result = gw.invoke("get_lineage", {"database_id": "sales", "table_id": "orders"}, identity)
    assert result["ok"]
    query, params = graph.execute_query.call_args.args
    assert "all(node IN nodes(path)" in query and "all(grants IN $scopes" in query
    assert params["scopes"] == [["orders", "user_allowed"], ["orders", "service_allowed"]]


@pytest.mark.parametrize("tool, args", [
    ("get_graph_stats", {}), ("list_databases", {}), ("list_tables", {"database_id": "sales"}),
    ("get_table_relations", {"database_id": "sales", "table_name": "orders"}),
])
def test_unavailable_graph_is_not_a_successful_empty_page(tool, args):
    response = gateway(MetadataService()).invoke(tool, args, make_identity())
    assert response["ok"] is False and response["error"]["code"] == "UPSTREAM_UNAVAILABLE"
