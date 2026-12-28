"""普通 SQL 生成拒绝可确认的字段错误，不扩大原有库表范围。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.chain.sql_chain import SQLGenerationChain
from core.sql.generator import SQLGenerator


def generator_for(sql):
    response = SimpleNamespace(content=sql)
    model = Mock(ainvoke=AsyncMock(return_value=response))
    model.invoke.return_value = response
    retriever = Mock()
    retriever.retrieve_all.return_value = []
    return SQLGenerator(model, retriever, SQLGenerationChain(model, prompt_max_length=1300))


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_same_name_in_other_database_cannot_validate_current_query(asynchronous):
    sql = "SELECT s.branch FROM stores s"
    generator = generator_for(sql)
    generator._get_schema_info = Mock(
        side_effect=lambda database_id: {
            "tables": [{"table_name": "stores"}],
            "columns": [
                {"table_name": "stores", "column_name": name}
                for name in (["id", "branch"] if database_id == 1 else ["id"])
            ],
        }
    )
    for target in (1, 2):
        kwargs = dict(target_database_id=target, target_dialect="mysql", auto_save_history=False)
        if asynchronous:
            result = await generator.generate_sql_async("查询分支", **kwargs)
        else:
            result = generator.generate_sql("查询分支", **kwargs)
        assert result["sql"] == sql and result["allowed_tables"] == ["stores"]
        if target == 1:
            assert result["status"] == "success"
        else:
            assert result["status"] == "error" and "s.branch" in result["error"]
            assert result["validation"]["syntax_valid"]
            assert not result["validation"]["valid"]
            assert not result["validation"]["execution_valid"]


def test_original_schema_is_authoritative_after_prompt_truncation():
    generator = generator_for("SELECT field_199 FROM stores")
    generator._get_schema_info = Mock(
        return_value={
            "tables": [{"table_name": "stores"}],
            "columns": [{"table_name": "stores", "column_name": f"field_{i}"} for i in range(200)],
        }
    )
    result = generator.generate_sql(
        "查看 stores", target_database_id=1, target_dialect="mysql", auto_save_history=False
    )
    text = generator.sql_chain.llm.invoke.call_args.args[0][0].content
    assert "field_199" not in text and "内容已截断" in text
    assert result["validation"]["valid"]


def test_table_scope_precedes_column_diagnostics():
    generator = generator_for("SELECT 1")
    result = generator._validate_generation_result(
        {"status": "success", "sql": "SELECT o.secret FROM other o"},
        "sqlite",
        ["stores"],
        [],
        schema_info={"columns": [{"table_name": "other", "column_name": "id"}]},
    )
    assert "表不在允许范围内" in result["error"]
    assert len(result["validation"]["errors"]) == 1


def test_live_table_visible_without_reflected_columns_is_not_rejected():
    generator = generator_for("SELECT 1")
    result = generator._validate_generation_result(
        {"status": "success", "sql": "SELECT r.zone FROM stores s JOIN regions r ON r.id=s.id"},
        "sqlite",
        ["stores"],
        [],
        visible_table_names=["stores", "regions", "archive"],
        schema_info={"columns": [{"table_name": "stores", "column_name": "id"}]},
    )
    assert result["validation"]["valid"] and result["allowed_tables"] == ["regions", "stores"]


def test_hidden_or_orphan_bridge_never_reappears_as_a_candidate():
    generator = generator_for("SELECT id FROM stores")
    generator.config["sql_blocked_tables"] = ["RESTRICTED"]
    generator._get_schema_info = Mock(
        return_value={
            "tables": [{"table_name": t} for t in ("stores", "regions", "restricted")],
            "columns": [
                {"table_name": t, "column_name": field, "column_type": "INT"}
                for t, fields in {
                    "stores": ["id", "store_id"],
                    "regions": ["region_id"],
                    "restricted": ["store_id", "region_id"],
                    "stale": ["store_id", "region_id"],
                }.items()
                for field in fields
            ],
            "relationships": [
                {"from_table": "stores", "to_table": t, "extra_condition": "private_rule"}
                for t in ("restricted", "stale")
            ],
        }
    )
    result = generator.generate_sql(
        "查询 stores 和 regions",
        target_database_id=2,
        target_dialect="mysql",
        auto_save_history=False,
    )
    text = generator.sql_chain.llm.invoke.call_args.args[0][0].content
    assert all(word not in text for word in ("restricted", "stale", "private_rule", "↔"))
    assert result["validation"]["valid"]
