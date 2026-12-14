"""表权限同时受用户和服务身份约束，计数、消息和翻页不得泄漏被过滤项。"""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from core.metadata.service import MetadataService
from tests.e2.helpers import make_identity
from tests.e2.test_e2_2_metadata_graph import gateway, result


def identity():
    both = make_identity(tables={"orders", "only_user"})
    return replace(both, service=replace(both.service, allowed_tables=frozenset({"orders", "only_service"})))


def test_list_tables_counts_only_visible_tables():
    service = Mock()
    tables = result([{"name": name} for name in ("only_user", "orders", "only_service")])
    tables.message = "3 tables including only_user"
    service.list_tables.return_value = tables
    response = gateway(service).invoke("list_tables", {"database_id": "db-1", "page_size": 1}, identity())
    payload = response["data"]
    assert payload["data"] == [{"name": "orders"}]
    assert payload["page"]["total"] == 1 and not payload["page"]["has_more"]
    assert "only_user" not in str(payload) and "3" not in str(payload["message"])
    assert response["source_info"]["is_complete"] is payload["source_info"]["is_complete"] is False


@pytest.mark.parametrize("table", ["only_user", "only_service"])
def test_denied_schema_never_reaches_domain_service(table):
    service = Mock()
    response = gateway(service).invoke(
        "get_table_schema", {"database_id": "db-1", "table_name": table}, identity(),
    )
    assert response["error"]["code"] == "PERMISSION_DENIED"
    service.get_table_schema.assert_not_called()


@pytest.mark.parametrize("user,server", [({"*"}, {"orders"}), ({"orders"}, {"*"}), ({"orders"}, set())])
def test_wildcard_cannot_expand_the_other_principal(user, server):
    who = make_identity(tables=user)
    who = replace(who, service=replace(who.service, allowed_tables=frozenset(server)))
    service = Mock()
    service.list_tables.return_value = result([{"name": "orders"}, {"name": "other"}])
    payload = gateway(service).invoke("list_tables", {"database_id": "db-1"}, who)["data"]
    assert payload["data"] == ([{"name": "orders"}] if server else [])


@pytest.mark.parametrize("schema", [
    {"table": {"name": "only_user"}, "columns": []},
    {"table": {"name": "orders"}, "columns": [{"table_name": "only_service"}]},
])
def test_schema_rechecks_returned_table_and_columns(schema):
    service = Mock()
    service.get_table_schema.return_value = result(schema)
    response = gateway(service).invoke(
        "get_table_schema", {"database_id": "db-1", "table_name": "orders"}, identity(),
    )
    assert response["error"]["code"] == "PERMISSION_DENIED"


@pytest.mark.parametrize("legacy", [False, True])
def test_column_scope_precedes_limit_and_pagination(legacy):
    rows = [{"name": f"col_{i}", "table_name": name} for i, name in enumerate(
        ("only_user", "only_service", "orders", "only_user", "orders", "only_service")
    )]
    if legacy:
        def search(keyword, database_id, limit):
            response = result(rows[:limit])
            response.message = "6 fields including only_service"
            return response
        service = Mock(search_columns=search)
    else:
        def query(cypher, params, **kwargs):
            assert cypher.index("t.name IN $allowed_tables") < cypher.index("LIMIT $limit")
            assert params["allowed_tables"] == ["orders"]
            return [row for row in rows if row["table_name"] in params["allowed_tables"]][:params["limit"]]
        service = MetadataService(neo4j_client=Mock(execute_query=query))
    gw = gateway(service)
    args = {"database_id": "db-1", "keyword": "col", "page_size": 1}
    for index in (2, 4):
        response = gw.invoke("search_columns", args, identity())
        payload = response["data"]
        assert [row["name"] for row in payload["data"]] == [f"col_{index}"]
        assert "only_service" not in str(payload)
        assert payload["source_info"]["is_complete"] is response["source_info"]["is_complete"] is False
        assert payload["page"]["has_more"] == (index == 2)
        args["cursor"] = payload["page"]["next_cursor"]
    assert args["cursor"] is None


def test_column_search_last_partial_page_has_no_unusable_cursor(monkeypatch):
    monkeypatch.setattr("core.mcp_tools.metadata.MAX_SEARCH_OFFSET", 3)
    service = Mock()
    service.search_columns.return_value = result([
        {"name": f"c{i}", "table_name": "orders"} for i in range(4)
    ])
    gw = gateway(service)
    args = {"database_id": "db-1", "keyword": "c", "page_size": 2}
    first = gw.invoke("search_columns", args, identity())["data"]
    args["cursor"] = first["page"]["next_cursor"]
    last = gw.invoke("search_columns", args, identity())["data"]
    assert last["data"] == [{"name": "c2", "table_name": "orders"}]
    assert not last["page"]["has_more"] and last["page"]["next_cursor"] is None
