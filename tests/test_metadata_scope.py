"""知识库元数据查询必须在限定范围内完成过滤和投影。"""
from unittest.mock import Mock

import pytest

from core.metadata.models import MetadataSource
from core.metadata.service import MetadataService


def _query(graph):
    graph.execute_query.assert_called_once()
    query, params = graph.execute_query.call_args.args
    return " ".join(query.split()), params


def test_list_tables_uses_legacy_id_only_when_database_id_is_absent():
    graph = Mock()
    graph.execute_query.return_value = [{"id": "table:orders", "name": "orders"}]
    result = MetadataService(neo4j_client=graph).list_tables("warehouse")
    assert [t.name for t in result.data] == ["orders"]
    query, params = _query(graph)
    assert "WHERE coalesce(d.database_id, d.id) = $database_id" in query
    assert params == {"database_id": "warehouse"}


def test_list_databases_uses_the_same_canonical_identifier_as_table_filters():
    graph = Mock()
    graph.execute_query.return_value = [{"database_id": "warehouse", "name": "订单库"}]
    result = MetadataService(neo4j_client=graph).list_databases()
    assert [db.database_id for db in result.data] == ["warehouse"]
    assert "coalesce(d.database_id, d.id) AS database_id" in graph.execute_query.call_args.args[0]


def test_schema_reads_columns_from_the_selected_node_in_one_query():
    graph = Mock()
    graph.execute_query.return_value = [{
        "name": "orders", "columns": [{"name": "gross_total", "type": "decimal", "ordinal_position": 1}],
    }]
    result = MetadataService(neo4j_client=graph).get_table_schema("warehouse", "orders")
    query, params = _query(graph)
    assert params == {"database_id": "warehouse", "table_name": "orders"}
    assert "OPTIONAL MATCH (d:Database)" not in query
    assert query.index("coalesce(d.database_id, d.id) = $database_id") < query.index("LIMIT 1")
    assert query.index("LIMIT 1") < query.index("(t)-[:HAS_COLUMN|CONTAINS]->(c:Column)")
    assert "ORDER BY c.ordinal_position" in query
    assert result.data.table.database_id == "warehouse"
    assert [(c.name, c.data_type) for c in result.data.columns] == [("gross_total", "decimal")]


@pytest.mark.parametrize("database_id", ["warehouse", None])
def test_column_keyword_and_scope_filter_rows_before_limit(database_id):
    graph = Mock()
    graph.execute_query.return_value = []
    result = MetadataService(neo4j_client=graph).search_columns("total", database_id, limit=2)
    query, params = _query(graph)
    assert params == {"database_id": database_id, "keyword": "total", "limit": 2}
    assert "OPTIONAL MATCH" not in query
    assert "$database_id IS NULL OR EXISTS" in query
    assert "coalesce(d.database_id, d.id) = $database_id" in query
    assert query.index("toLower(c.name) CONTAINS toLower($keyword)") < query.index("LIMIT $limit")
    assert result.data == []
    assert result.source_info.source == MetadataSource.NEO4J


@pytest.mark.parametrize("mode", ["offline", "error", "missing"])
def test_graph_target_never_uses_local_tables_or_columns(mode):
    local = Mock()
    local.get_table_schema.return_value = [{"table_name": "orders"}]
    local.get_column_schema.return_value = [{"column_name": "private_note"}]
    graph = Mock()
    if mode == "offline":
        graph.driver = None
    elif mode == "error":
        # Neo4jClient 默认吞掉异常并返回空列表，读取失败需与查询成功但无匹配区分。
        def unavailable(query, params, *, raise_on_error=False):
            if raise_on_error:
                raise RuntimeError("offline")
            return []

        graph.execute_query.side_effect = unavailable
    else:
        graph.execute_query.return_value = []
    service = MetadataService(neo4j_client=graph, db_client=local)
    tables = service.list_tables("warehouse")
    schema = service.get_table_schema("warehouse", "orders")
    assert tables.data == []
    assert schema.data is None
    if mode != "missing":
        assert not tables.source_info.is_complete
        assert not schema.source_info.is_complete
    local.get_table_schema.assert_not_called()
    local.get_column_schema.assert_not_called()


def test_unscoped_schema_keeps_sqlite_fallback():
    local = Mock()
    local.get_column_schema.return_value = [{"column_name": "gross_total"}]
    result = MetadataService(db_client=local).get_table_schema(None, "orders")
    assert result.source_info.source == MetadataSource.SQLITE_CACHE
    assert [c.name for c in result.data.columns] == ["gross_total"]
