"""普通生成分支的业务校验、提示策略和元数据边界。"""
from unittest.mock import Mock

import pytest

from core.chain.prompts import _business_guidance
from core.chain.schema_prompt import SchemaPrompt
from core.chain.sql_chain import SQLGenerationChain
from core.live_db import LiveDbError
from core.sql.column_binding import validate_column_bindings
from core.sql.generator import SQLGenerator


def validate(sql, *, declared=True, query=""):
    columns = [
        {"table_name": "marks", "column_name": "target_id", "column_comment": "用户ID或设备ID"},
        {"table_name": "marks", "column_name": "target_type", "column_comment": "1-用户，2-设备"},
        {"table_name": "marks", "column_name": "is_deleted"},
        {"table_name": "accounts", "column_name": "user_id", "column_comment": "用户编号"},
    ]
    if declared:
        columns[0]["type_discriminator"] = "target_type"
    warnings = []
    errors = validate_column_bindings(
        sql, {"columns": columns}, "mysql", business_warnings=warnings, user_query=query,
    )
    return errors, warnings


JOIN = "SELECT a.user_id FROM accounts a LEFT JOIN marks m ON a.user_id = m.target_id"
EXISTS = "SELECT user_id FROM accounts a WHERE NOT EXISTS (SELECT 1 FROM marks m WHERE m.target_id = a.user_id"


@pytest.mark.parametrize("sql", [JOIN, EXISTS + ")"])
def test_missing_discriminator_requires_a_declared_key_for_rejection(sql):
    errors, warnings = validate(sql)
    assert len(errors) == 1 and "m.target_type" in errors[0] and not warnings
    errors, warnings = validate(sql, declared=False)
    assert not errors and "m.target_type = 1" in warnings[0]


@pytest.mark.parametrize("sql", [
    JOIN + " AND 1 = m.target_type",
    JOIN + " AND m.target_type IN (1)",
    JOIN + " AND m.target_type = 1 WHERE m.target_id IS NULL",
    EXISTS + " AND m.target_type = 1)",
    "WITH m AS (SELECT target_id FROM marks WHERE target_type=1) "
    "SELECT a.user_id FROM accounts a JOIN m ON m.target_id = a.user_id",
])
def test_discriminator_scope_and_literal_variants(sql):
    assert validate(sql) == ([], [])


def test_another_alias_or_nested_block_cannot_satisfy_the_join():
    for extra in (
        " JOIN marks q ON q.target_id=a.user_id AND q.target_type=1",
        " WHERE EXISTS (SELECT 1 FROM marks m WHERE m.target_type=1)",
    ):
        errors, _ = validate(JOIN + extra)
        assert len(errors) == 1 and "m.target_type" in errors[0]


@pytest.mark.parametrize("suffix,expected", [
    (" AND m.target_type=2", "取值"),
    (" AND (m.target_type=1 OR m.target_type=2)", "复杂"),
    (" WHERE m.target_type=1", "LEFT JOIN"),
    (" AND m.target_type=1 AND m.is_deleted=1", "逻辑删除"),
])
def test_review_only_conditions_do_not_veto_an_executable_query(suffix, expected):
    errors, warnings = validate(JOIN + suffix, query="排除已删除记录")
    assert not errors and any(expected in w for w in warnings)
    assert validate(JOIN + " AND m.target_type=1 AND m.is_deleted=0", query="排除已删除记录") == ([], [])


def test_live_column_completion_requires_original_target_and_prior_scope_check():
    live = Mock()
    live.get_target_schema.side_effect = LiveDbError("版本变化")
    generator = SQLGenerator(None, None, SQLGenerationChain(None), live_manager=live)
    schema = {"tables": [{"table_name": "shown"}], "columns": []}

    def check(table):
        return generator._validate_generation_result(
            dict(status="success", sql=f"SELECT y FROM {table}", target_database_id="live:sqlite:test"),
            "sqlite", ["shown"], [], ["shown", "extra"], schema_info=schema, live_revision="initial",
        )

    assert check("unknown")["validation"]["valid"] is False
    live.get_target_schema.assert_not_called()
    assert "原数据库" in check("extra")["error"]
    live.get_target_schema.assert_called_once_with(
        "live:sqlite:test", table_names=["extra"], max_tables=1, expected_revision="initial",
    )
    assert not schema["columns"]


def test_join_guidance_requires_a_path_and_ranking_respects_tie_breaks():
    lookup = SchemaPrompt([], has_join_path=True)
    assert not _business_guidance("从未提交反馈的客户", SchemaPrompt([]))
    assert "NOT EXISTS" in _business_guidance("从未提交反馈的客户", lookup)
    assert "LEFT JOIN" in _business_guidance("没有反馈的客户也要保留", lookup)
    assert "DISTINCT" in _business_guidance("客户总数和其中提交过反馈的客户数，缺失填零", lookup)
    assert "DISTINCT" not in _business_guidance("按门店统计订单笔数，缺失填零", lookup)
    assert not _business_guidance("排除未匹配的记录", lookup)
    assert "DENSE_RANK" in _business_guidance("最高分并列都保留", lookup)
    assert not _business_guidance("最高分并列时取最小编号", lookup)


def test_sqlite_non_ascii_identifier_prompt_depends_on_names_not_comments():
    chain = SQLGenerationChain(None, dialect="sqlite")
    schema = {
        "tables": [{"table_name": "items", "table_comment": "商品"}],
        "columns": [{"table_name": "items", "column_name": "price", "column_comment": "单价"}],
    }

    def prompt():
        return chain._build_generate_messages("合计单价", schema, [], "")[0].content

    assert "非 ASCII" not in prompt()
    schema["columns"][0]["column_name"] = "单价"
    assert "双引号" in prompt()
