"""历史图谱保持可追溯，检索和推荐只使用当前表和字段。"""
from unittest.mock import Mock

import pytest

from app.pages.knowledge_management import get_knowledge_graph_template
from core.knowledge.details import adjacent_links
from core.knowledge.neo4j_client import Neo4jClient
from core.lineage.queries import LineageQueryRepository
from core.metadata.service import MetadataService
from core.sql.generator import SQLGenerator


@pytest.mark.parametrize("target", [None, 0, "0"])
def test_sql_and_catalogue_do_not_recommend_retired_tables_columns_or_join_keys(target):
    client = Neo4jClient("", "", "")
    client.driver = Mock()
    client.execute_query = Mock(return_value=[])
    generator = SQLGenerator.__new__(SQLGenerator)
    generator.neo4j_client = client
    generator._get_schema_from_neo4j(target)
    table_read, join_read = client.execute_query.call_args_list
    for name in ("t", "c"):
        assert f"{name}.schema_retired" in table_read.args[0]
    service = MetadataService(neo4j_client=client)
    service.get_table_relations("items", database_id=target)
    for query in (join_read.args[0], client.execute_query.call_args.args[0]):
        assert "t1.schema_retired" in query and "t2.schema_retired" in query
        assert "old.name = r.from_column" in query and "old.name = r.to_column" in query
    service.list_tables(target)
    assert "t.schema_retired" in client.execute_query.call_args.args[0]
    service.get_table_schema(target, "items")
    assert "c.schema_retired" in client.execute_query.call_args.args[0]
    service.search_columns("sku", target)
    assert "c.schema_retired" in client.execute_query.call_args.args[0]
    client.get_schema_metadata(include_relationships=False)
    query = client.execute_query.call_args.args[0]
    assert "t.schema_retired" in query and "c.schema_retired" in query


def test_scope_includes_retirement_before_recommending_a_multi_source_rule():
    client = Mock()
    repo = LineageQueryRepository(client)
    repo.column_lineage_for_table("sales", database_id="db")
    query = client.execute_query.call_args.args[0]
    assert query.index("s.schema_retired") < query.index("AS in_scope")
    assert query.index("AS in_scope") < query.index("all(edge IN inputs WHERE edge.in_scope)")
    repo.table_join_keys("sales", database_id="db")
    assert "peer.schema_retired" in client.execute_query.call_args.args[0]
    repo.table_upstream("sales", database_id="db")
    assert "node.schema_retired" in client.execute_query.call_args.args[0]


def test_history_shows_a_retired_join_even_if_both_tables_are_still_active():
    left = dict(name="orders", uid="a", inactive=False, columns=[
        dict(name="sku", uid="c", inactive=True, links=[]),
    ], links=[dict(target="b", kind="CONNECTS", from_column="sku", to_column="id")])
    right = dict(name="items", uid="b", inactive=False, columns=[], links=[])
    graph = {"tables": [left, right]}
    assert adjacent_links(graph, right)[0]["inactive"]
    left["columns"][0]["inactive"] = False
    assert not adjacent_links(graph, left)[0]["inactive"]


@pytest.mark.parametrize("bad", ["false", 1, None])
def test_invalid_retirement_flag_is_rejected_before_import(bad):
    doc = get_knowledge_graph_template()
    doc["nodes"][1]["properties"]["schema_retired"] = bad
    client = Neo4jClient("", "", "")
    assert not client.validate_knowledge_graph_json(doc)["valid"]
