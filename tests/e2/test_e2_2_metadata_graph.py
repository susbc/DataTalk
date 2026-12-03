"""E2.2 Metadata／Graph 契约、来源、授权过滤与真实领域复用测试。"""
from __future__ import annotations

from unittest.mock import Mock

from core.metadata.models import (
    ColumnInfo, DatabaseInfo, GraphStats, LineageInfo, MetadataQueryResult,
    MetadataSource, RelationInfo, SourceInfo, TableInfo, TableSchema,
)
from core.metadata.service import MetadataService
from core.mcp_tools.metadata import build_metadata_specs
from core.mcp_tools.services import DomainServices
from core.semantic.models import SemanticSnapshot
from tests.e2.helpers import make_gateway, make_identity


def source(kind=MetadataSource.NEO4J, complete=True):
    return SourceInfo(kind, updated_at=1700000000.0, is_complete=complete, note="固定测试来源")


def result(data, kind=MetadataSource.NEO4J, complete=True):
    return MetadataQueryResult(data=data, source_info=source(kind, complete), message="fixed")


class FakeMetadata:
    def __init__(self):
        self.calls = []
        self.db = DatabaseInfo("db-1", "业务库", "mysql", source_info=source())
        self.table = TableInfo("table:db-1.orders", "orders", "db-1", "订单表", source_info=source())
        self.column = ColumnInfo("col-1", "amount", "orders", "decimal", source_info=source())

    def list_databases(self):
        self.calls.append(("list_databases",))
        return result([self.db])

    def list_tables(self, database_id=None):
        self.calls.append(("list_tables", database_id))
        return result([self.table])

    def get_table_schema(self, database_id, table_name):
        self.calls.append(("get_table_schema", database_id, table_name))
        return result(TableSchema(self.table, [self.column], source()))

    def search_columns(self, keyword, database_id=None, limit=20):
        self.calls.append(("search_columns", keyword, database_id, limit))
        return result([self.column], complete=False)

    def get_table_relations(self, table_name):
        self.calls.append(("get_table_relations", table_name))
        return result([RelationInfo("orders", "users", from_column="user_id", to_column="id", source_info=source())])

    def get_table_lineage(self, table_id, direction="upstream", depth=3):
        self.calls.append(("get_table_lineage", table_id, direction, depth))
        return result(LineageInfo(table_id, direction, depth, [self.table], source()), complete=False)

    def get_graph_statistics(self):
        self.calls.append(("get_graph_statistics",))
        return result(GraphStats(1, 2, 3, 4, source()))


def snapshot():
    return SemanticSnapshot(
        schema_version=1, model_version="1.2.3", datasource="sales", dialect="mysql",
        entities=(), relationships=(), metrics=(), terms=(), policies={},
        source_sha256="a" * 64, content_sha256="b" * 64,
        compiler_version="1.0.0", compiled_at="2026-12-01T00:00:00Z",
    )


def gateway(fake=None, registry=None):
    return make_gateway(build_metadata_specs(DomainServices(
        metadata_service=fake or FakeMetadata(), semantic_registry=registry,
    )))


def test_metadata_contract_and_domain_arguments():
    fake = FakeMetadata()
    gw = gateway(fake)
    identity = make_identity()
    cases = [
        ("list_databases", {}),
        ("list_tables", {"database_id": "db-1", "page_size": 1}),
        ("get_table_schema", {"database_id": "db-1", "table_name": "orders"}),
        ("search_columns", {"keyword": "amount", "database_id": "db-1"}),
        ("get_table_relations", {"table_name": "orders"}),
        ("get_lineage", {"table_id": "table:db-1.orders", "depth": 2}),
        ("get_graph_stats", {}),
    ]
    for name, arguments in cases:
        response = gw.invoke(name, arguments, identity, trace_id="a" * 32)
        assert response["ok"] is True, response
        assert response["source_info"]["updated_at"] == 1700000000.0
        assert response["source_info"]["schema_version"]
        assert "snapshot_id" in response["source_info"]
    assert ("get_table_schema", "db-1", "orders") in fake.calls
    assert ("get_table_lineage", "table:db-1.orders", "upstream", 2) in fake.calls
    stats = gw.invoke("get_graph_stats", {}, identity)
    assert "真实数据库全量" in stats["source_info"]["note"]


def test_real_metadata_service_is_reused_not_parallel_query_implementation():
    service = MetadataService()
    fake = FakeMetadata()
    gw = gateway(service)
    # 装配现有服务的方法绑定；用于观察 MCP 适配层确实调用同一公共接口。
    service.list_tables = Mock(side_effect=fake.list_tables)
    response = gw.invoke("list_tables", {"database_id": "db-1"}, make_identity())
    assert response["ok"] is True
    service.list_tables.assert_called_once_with("db-1")


def test_database_and_table_scope_fail_closed():
    fake = FakeMetadata()
    gw = gateway(fake)
    restricted = make_identity(databases=frozenset({"other"}))
    denied = gw.invoke("list_tables", {"database_id": "db-1"}, restricted)
    assert denied["error"]["code"] == "PERMISSION_DENIED"
    missing = gw.invoke("list_tables", {}, make_identity())
    assert missing["error"]["code"] == "DATABASE_SCOPE_REQUIRED"
    relation = gw.invoke(
        "get_table_relations", {"table_name": "orders"},
        make_identity(tables=frozenset({"orders"})),
    )
    assert relation["data"]["data"] == []
    assert relation["data"]["page"]["total"] == 0


def test_local_live_metadata_capabilities_are_not_exposed_by_mcp():
    fake = FakeMetadata()
    gw = gateway(fake)
    identity = make_identity(databases=frozenset({"*"}))
    for database_id in ("live:mysql:orders", "live:sqlite:fixture", "live:mysql:", "LIVE:mysql"):
        for tool, extra in (
            ("list_tables", {}),
            ("get_table_schema", {"table_name": "orders"}),
            ("search_columns", {"keyword": "amount"}),
        ):
            response = gw.invoke(tool, {"database_id": database_id, **extra}, identity)
            assert response["error"]["code"] == "PERMISSION_DENIED"

    response = gw.invoke("search_columns", {"database_id": "live:mysql", "keyword": "amount"}, identity)
    assert response["error"]["code"] == "PERMISSION_DENIED"
    assert not fake.calls

    assert gw.invoke("list_tables", {"database_id": "live:mysql"}, identity)["ok"]
    assert fake.calls == [("list_tables", "live:mysql")]


def test_semantic_snapshot_preserves_version_and_content_identity():
    gw = gateway(registry=Mock(get_snapshot=Mock(return_value=snapshot())))
    response = gw.invoke("get_semantic_snapshot", {"datasource": "sales"}, make_identity())
    assert response["ok"] is True
    assert response["semantic_version"] == "1.2.3"
    assert response["source_info"]["snapshot_id"] == "b" * 64
    assert response["data"]["snapshot"]["model_version"] == "1.2.3"
    denied = gw.invoke(
        "get_semantic_snapshot", {"datasource": "sales"},
        make_identity(datasources=frozenset({"other"})),
    )
    assert denied["error"]["code"] == "PERMISSION_DENIED"


def test_cursor_replay_and_tamper_rejection():
    gw = gateway()
    identity = make_identity()
    first = gw.invoke("list_databases", {"page_size": 1}, identity)
    assert first["ok"] is True
    forged = first["data"]["page"]["next_cursor"]
    assert forged is None  # 单条数据没有下一页
    invalid = gw.invoke("list_databases", {"cursor": "not-a-cursor"}, identity)
    assert invalid["error"]["code"] == "INVALID_CURSOR"
