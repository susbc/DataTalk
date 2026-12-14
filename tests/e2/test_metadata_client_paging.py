"""MCP 元数据适配器翻页必须完整，且不能拼接不一致的页面。"""
from unittest.mock import Mock

import pytest

from core.mcp_tools.metadata_client import MCPMetadataService, MCPServiceError
from core.metadata.models import ColumnInfo, DatabaseInfo, RelationInfo, TableInfo
from tests.e2.helpers import make_identity
from tests.e2.test_e2_2_metadata_graph import FakeMetadata, gateway, result, source


def _client():
    fake = FakeMetadata()
    rows = [f"t_{i:03}" for i in range(115)]
    fake.list_databases = lambda: result([DatabaseInfo(name, name, source_info=source()) for name in rows])
    fake.list_tables = lambda db: result([TableInfo(name, name, db, source_info=source()) for name in rows])
    fake.get_table_relations = lambda key: result([RelationInfo(key, name, source_info=source()) for name in rows])
    fake.search_columns = lambda keyword, db, limit: result(
        [ColumnInfo(name, name, "orders", source_info=source()) for name in rows[:limit]], complete=False,
    )
    gw = gateway(fake)
    transport = Mock()
    transport.call_tool.side_effect = lambda tool, args: gw.invoke(tool, args, make_identity())
    return MCPMetadataService(transport), rows


def test_collections_larger_than_one_page_return_the_authorized_result():
    service, rows = _client()
    assert [d.name for d in service.list_databases().data] == rows
    assert [t.name for t in service.list_tables("db-1").data] == rows
    assert service.count_tables("db-1").data == len(rows)
    assert [r.to_table for r in service.get_table_relations("orders").data] == rows
    assert [c.name for c in service.search_columns("t", "db-1", limit=67).data] == rows[:67]


@pytest.mark.parametrize("field, value", [
    ("total", 122), ("offset", 1), ("returned", 4), ("next_cursor", None), ("page_size", 1),
])
def test_inconsistent_page_is_rejected(field, value):
    service, _ = _client()
    original = service.client.call_tool.side_effect

    def altered(tool, args):
        response = original(tool, args)
        if args.get("cursor"):
            response["data"]["page"][field] = value
        return response

    service.client.call_tool.side_effect = altered
    with pytest.raises(MCPServiceError):
        service.list_tables("db-1")
    assert service.client.call_tool.call_count == 2


@pytest.mark.parametrize("value", ["W10", "bnVsbA"])  # [] 和 null
def test_non_object_cursor_is_rejected_as_invalid(value):
    response = gateway().invoke("list_databases", {"cursor": value}, make_identity())
    assert response["error"]["code"] == "INVALID_CURSOR"
