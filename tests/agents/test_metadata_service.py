"""MetadataService 测试。"""
from unittest.mock import Mock

import pytest

from core.metadata.models import MetadataSource
from core.metadata.service import MetadataService


class FakeNeo4jClient:
    def __init__(self):
        self.driver = object()  # 标记已连接
        self.queries = []

    def execute_query(self, query, parameters=None, **kwargs):
        self.queries.append((query, parameters))
        if "count(DISTINCT d)" in query:
            return [{"databases": 2, "tables": 10, "columns": 50, "relationships": 5}]
        if "MATCH (d:Database)" in query and "RETURN" in query:
            return [
                {"id": "db-1", "database_id": "db-1", "name": "测试库", "db_type": "mysql"}
            ]
        if "HAS_TABLE" in query or "CONTAINS" in query:
            return [
                {"id": "table:db.users", "name": "users", "comment": "用户表"}
            ]
        return []


def test_list_databases_neo4j_source():
    client = FakeNeo4jClient()
    service = MetadataService(neo4j_client=client)
    result = service.list_databases()

    assert result.source_info.source == MetadataSource.NEO4J
    assert result.source_info.is_complete is True
    assert len(result.data) == 1
    assert result.data[0].name == "测试库"


def test_count_tables_includes_source_and_completeness():
    client = FakeNeo4jClient()
    service = MetadataService(neo4j_client=client)
    result = service.count_tables("db-1")

    assert result.data >= 0
    assert result.source_info.source == MetadataSource.NEO4J
    assert result.source_info.updated_at is not None
    assert "Neo4j" in result.message


def test_graph_statistics_distinguishes_from_real_db():
    client = FakeNeo4jClient()
    service = MetadataService(neo4j_client=client)
    result = service.get_graph_statistics()

    assert result.source_info.source == MetadataSource.NEO4J
    assert result.data.databases == 2
    assert result.data.tables == 10
    assert "不代表实际数据库" in result.message


def test_unavailable_source_returns_incomplete_not_fake_data():
    service = MetadataService(neo4j_client=None, db_client=None)
    result = service.list_tables()

    assert result.data == []
    assert result.source_info.is_complete is False
    assert "无法" in result.message or "失败" in result.message or "无可用" in result.message


def test_sqlite_fallback_when_neo4j_unavailable():
    db_client = Mock()
    db_client.get_table_schema.return_value = [
        {"table_name": "orders", "table_comment": "订单表"}
    ]
    service = MetadataService(neo4j_client=None, db_client=db_client)
    result = service.list_tables()

    assert result.source_info.source == MetadataSource.SQLITE_CACHE
    assert len(result.data) == 1
    assert result.data[0].name == "orders"
    assert "缓存" in result.message
