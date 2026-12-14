"""启动时的检索索引不能覆盖生成时的知识库范围。"""
from unittest.mock import Mock

from core.chain.sql_chain import SQLGenerationChain
from core.sql.generator import SQLGenerator, create_sql_generator


def test_retrieved_nodes_use_current_tables_columns_and_descriptions():
    graph = Mock()
    graph.execute_query.side_effect = [
        [], [{
            "table_name": "orders", "table_comment": "订单新说明",
            "columns": [{"table_name": "orders", "column_name": "amount", "column_comment": "金额新说明"}],
        }], [],
    ]
    model = Mock()
    model.invoke.return_value.content = "SELECT amount FROM orders"
    retriever = Mock(history_index=None)
    prior = {"node_type": "table", "database_id": "sales", "description": "停用说明"}
    column = {**prior, "node_type": "column", "table_name": "orders"}
    retriever.retrieve_all.return_value = [
        ({**prior, "name": "removed_table"}, 1),
        ({**prior, "name": "orders", "database_id": "another", "db_id": "sales"}, 0.9),
        ({**prior, "name": "orders"}, 0.8),
        ({**column, "name": "removed_column"}, 0.7),
        ({**column, "name": "amount"}, 0.6),
    ]
    generator = SQLGenerator(model, retriever, SQLGenerationChain(model), neo4j_client=graph)
    generator._attach_lineage_notes = Mock()
    result = generator.generate_sql("订单金额", target_database_id="sales", auto_save_history=False)
    assert result["status"] == "success"
    prompt = "\n".join(m.content for m in model.invoke.call_args.args[0])
    assert "removed_table" not in prompt and "removed_column" not in prompt and "停用说明" not in prompt
    assert "订单新说明" in prompt and "金额新说明" in prompt
    assert [m["name"] for m in result["matched_knowledge"]] == ["orders", "amount"]
    assert retriever.retrieve_all.return_value[2][0]["description"] == "停用说明"


def test_factory_uses_supplied_graph_when_reading_the_selected_database():
    graph = Mock()
    graph.get_schema_metadata.return_value = {"tables": []}
    graph.execute_query.side_effect = [[{"table_name": "orders"}], []]
    local = Mock()
    local.get_table_schema.return_value = [{"table_name": "other_local_table"}]
    local.get_column_schema.return_value = []
    generator = create_sql_generator(Mock(), graph, local, config={"few_shot_enabled": False})
    assert generator._detect_dialect_and_db("查询订单", None, None) == ("sqlite", None)
    schema = generator._get_schema_info("sales")
    assert [t["table_name"] for t in schema["tables"]] == ["orders"]
    local.get_table_schema.assert_not_called()
