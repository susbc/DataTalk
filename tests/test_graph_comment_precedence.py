"""图谱检索、SQL 提示和元数据页面应优先使用已有说明，空白时读取补充注释。"""
import os
from unittest.mock import Mock

import pytest

from app.graph_status import _RECENT
from core.knowledge.neo4j_client import Neo4jClient
from core.knowledge.visibility import COLUMN_DESCRIPTION, TABLE_DESCRIPTION
from core.metadata.service import MetadataService
from core.sql.generator import SQLGenerator


@pytest.mark.parametrize("database_id", [None, 0, "0"])
def test_schema_queries_and_recent_tables_do_not_hide_comments(database_id):
    graph = Neo4jClient("", "", "")
    graph.driver = Mock()
    graph.execute_query = Mock(return_value=[])
    graph.get_schema_metadata(include_relationships=False)
    generator = SQLGenerator.__new__(SQLGenerator)
    generator.neo4j_client = graph
    generator._get_schema_from_neo4j(database_id)
    index, tables, _joins = graph.execute_query.call_args_list
    for expression in (TABLE_DESCRIPTION, COLUMN_DESCRIPTION):
        assert expression in index.args[0]
        assert expression in tables.args[0]
    assert TABLE_DESCRIPTION in _RECENT


def test_cypher_ignores_non_text_descriptions_and_comments():
    import config

    if os.getenv("TEXT2SQL_RUN_DB_TESTS") != "1" or not config.NEO4J_ENABLED:
        pytest.skip("设置 TEXT2SQL_RUN_DB_TESTS=1 且 NEO4J_ENABLED=true 后验证 Neo4j 说明回退")
    from neo4j import GraphDatabase, READ_ACCESS

    samples = [
        {"description": 42, "comment": "表注释"},
        {"description": ["非文本"], "comment": "字段注释"},
        {"description": False, "comment": 123},
        {"description": "　 ", "comment": "回退"},
        {"description": " 说明 ", "comment": "后备"},
        {},
    ]
    query = f"""
        UNWIND range(0, size($rows) - 1) AS i
        WITH i, $rows[i] AS t, $rows[i] AS c
        RETURN {TABLE_DESCRIPTION} AS table_note, {COLUMN_DESCRIPTION} AS column_note
        ORDER BY i
    """
    auth = (config.NEO4J_USER, config.NEO4J_PASSWORD)
    with GraphDatabase.driver(config.NEO4J_URI, auth=auth) as driver:
        with driver.session(database=config.NEO4J_DATABASE, default_access_mode=READ_ACCESS) as session:
            rows = session.run(query, rows=samples).values()
    assert rows == [[v, v] for v in ["表注释", "字段注释", None, "回退", " 说明 ", None]]


@pytest.mark.parametrize(("description", "comment", "expected"), [
    (None, "新增说明", "新增说明"),
    ("", "新增说明", "新增说明"),
    ("  \t\n\u3000 ", "新增说明", "新增说明"),
    ("原说明", "新增说明", "原说明"),
    ("  原说明  ", "新增说明", "  原说明  "),
    (" ", " ", None),
    (42, "注释", "注释"),
    (["非文本"], False, None),
])
def test_neo4j_metadata_uses_the_same_table_and_column_description(description, comment, expected):
    graph = Mock(driver=True)
    row = {"description": description, "comment": comment}
    field = {**row, "name": "sku", "table_name": "items"}
    table = {**row, "name": "items", "columns": [field]}
    graph.execute_query.side_effect = [[table], [table], [field]]
    service = MetadataService(neo4j_client=graph)
    assert service.list_tables(0).data[0].comment == expected
    schema = service.get_table_schema(0, "items").data
    assert schema.table.comment == schema.columns[0].comment == expected
    assert service.search_columns("sku", 0).data[0].comment == expected
