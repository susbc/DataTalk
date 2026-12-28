"""补入桥表的候选和首次生成的 SQL 必须遵守相同的执行边界。"""

from unittest.mock import Mock, patch

import pytest

from core.chain.prompts import IncrementalSQLQuery
from core.sql.generator import SQLGenerator
from core.sql.semantic_repair import repair_generation

from . import test_join_repair as lab


schema = lab.schema
ENDPOINTS = ("sample", "patient_info")
ALL_TABLES = (*ENDPOINTS, "lab_visit")


def _validate(generator, catalog, allowed=ALL_TABLES, query=lab.QUESTION, **kwargs):
    result = {
        "status": "success",
        "sql": lab.SQL,
        "raw_response": lab.SQL,
        "allowed_tables": list(allowed),
        "allowed_schemas": [],
    }
    return generator._validate_generation_result(
        result, "sqlite", list(allowed), [], schema_info=catalog, user_query=query, **kwargs
    )


def test_bridge_is_checked_once_and_original_provider_output_is_retained(schema):
    generator = SQLGenerator(None, None, None)
    with patch("core.sql.generator.repair_generation", wraps=repair_generation) as repair:
        result = _validate(generator, schema)
    repair.assert_called_once()
    assert result["status"] == "success" and result["validation"]["valid"]
    assert result["validation"]["business_adjustments"]
    assert "lab_visit" in result["sql"] and result["raw_response"] == lab.SQL
    assert result["allowed_tables"] == list(ALL_TABLES)


@pytest.mark.parametrize(
    ("allowed", "config"),
    [
        (ENDPOINTS, {}),
        (ALL_TABLES, {"sql_blocked_tables": ["LAB_VISIT"]}),
        (ALL_TABLES, {"sql_max_length": len(lab.SQL)}),
        (ALL_TABLES, {"sql_scope_enforcement": False}),
    ],
    ids=["outside-allowlist", "blocked-bridge", "candidate-too-long", "scope-off"],
)
def test_rejected_bridge_keeps_original_sql_scope_and_binding_errors(schema, allowed, config):
    generator = SQLGenerator(None, None, None, config=config)
    original = _validate(generator, schema, allowed, allow_adjustment=False)
    checked = _validate(generator, schema, allowed)
    assert checked == original
    assert checked["sql"] == lab.SQL and checked["status"] == "error"
    assert "字段不存在" in checked["error"]
    assert "business_adjustments" not in checked["validation"]


@pytest.mark.parametrize(
    "options",
    [
        {"query": IncrementalSQLQuery(lab.QUESTION)},
        {"require_scope_validation": True},  # 历史 SQL 的 fix_and_retry
        {"live_revision": "original-metadata-revision"},
        {"allowed": ["sample"]},  # 原始查询已越界，不能利用修正扩大范围
    ],
)
def test_bridge_is_not_attempted_outside_new_local_authorized_generation(schema, options):
    generator = SQLGenerator(None, None, None)
    with patch("core.sql.semantic_repair.repair_join") as bridge:
        checked = _validate(generator, schema, **options)
    bridge.assert_not_called()
    assert checked["status"] == "error" and checked["sql"] == lab.SQL


def test_governed_generation_sends_original_sql_to_correctness_pipeline(schema):
    pipeline = Mock()
    pipeline.describe_prepared.return_value = ("", "version", "digest")
    chain = Mock()
    chain.generate.return_value = {"status": "success", "sql": lab.SQL}
    generator = SQLGenerator(None, None, chain, correctness_pipeline=pipeline)
    generator._prepare_pipeline = Mock(
        return_value={
            "final_query": lab.QUESTION,
            "detected_dialect": "mysql",
            "schema_info": schema,
            "knowledge_results": [],
        }
    )
    generator._prompt_examples = Mock(return_value="")
    generator._merge_correctness_result = Mock()
    with patch("core.sql.generator.repair_generation") as repair:
        generator.generate_sql(lab.QUESTION, auto_save_history=False)
    repair.assert_not_called()
    pipeline.process_prepared.assert_called_once()
    assert pipeline.process_prepared.call_args.kwargs["candidate_sql"] == lab.SQL


def test_direct_validation_cannot_apply_an_ordinary_repair_in_governance_mode(schema):
    generator = SQLGenerator(None, None, None, correctness_pipeline=Mock())
    with patch("core.sql.generator.repair_generation") as repair:
        checked = _validate(generator, schema)
    repair.assert_not_called()
    assert checked["status"] == "error" and checked["sql"] == lab.SQL
    assert "字段不存在" in checked["error"]
