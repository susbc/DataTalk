"""Router Agent 测试。"""
import json
from unittest.mock import Mock

import pytest

from core.agents.router import (
    INTENT_CLARIFY,
    INTENT_METADATA_QA,
    INTENT_SQL_CONVERT,
    INTENT_SQL_GENERATE,
    INTENT_SQL_OPTIMIZE,
    RouteResult,
    RouterAgent,
    RouterConfig,
)


def make_router(llm=None, **config_kwargs):
    config = RouterConfig(**config_kwargs)
    return RouterAgent(llm=llm, config=config)


def test_rule_route_count_tables():
    router = make_router()
    result = router.route("当前数据库有多少张表？")
    assert result.intent == INTENT_METADATA_QA
    assert result.action == "count_tables"
    assert result.confidence >= 0.9


def test_rule_route_table_schema():
    router = make_router()
    result = router.route("users 表的结构是什么？")
    assert result.intent == INTENT_METADATA_QA
    assert result.action == "table_schema"


def test_rule_route_sql_optimize():
    router = make_router()
    result = router.route("帮我优化这段 SQL：SELECT * FROM users")
    assert result.intent == INTENT_SQL_OPTIMIZE


def test_rule_route_dialect_conversion():
    router = make_router()
    result = router.route("把这段 Hive SQL 转换成 StarRocks")
    assert result.intent == INTENT_SQL_CONVERT
    assert result.parameters.get("target_dialect") == "starrocks"


def test_rule_route_sql_generate():
    router = make_router()
    result = router.route("查询最近 7 天订单数量")
    assert result.intent == INTENT_SQL_GENERATE


def test_low_confidence_triggers_clarification():
    router = make_router(clarify_threshold=0.8)
    # 无明确意图的输入，规则无法命中，LLM 未配置，应返回澄清
    result = router.route("随便说点什么")
    assert result.intent == INTENT_CLARIFY
    assert result.need_clarification
    assert result.clarification_question


def test_llm_route_schema_validation():
    mock_llm = Mock()
    mock_response = Mock()
    mock_response.content = json.dumps(
        {
            "intent": "metadata_qa",
            "confidence": 0.95,
            "agent": "metadata_qa_agent",
            "action": "count_tables",
            "parameters": {},
            "reason": "测试",
        }
    )
    mock_llm.invoke.return_value = mock_response

    router = make_router(llm=mock_llm, enable_rule_short_circuit=False)
    result = router.route("当前数据库有多少张表？")
    assert result.intent == INTENT_METADATA_QA
    assert result.confidence > 0.8
    assert result.diagnostics["route_source"] == "llm"


def test_llm_invalid_json_falls_back_to_rule():
    mock_llm = Mock()
    mock_response = Mock()
    mock_response.content = "这不是 JSON"
    mock_llm.invoke.return_value = mock_response

    router = make_router(llm=mock_llm, enable_rule_short_circuit=False)
    result = router.route("当前数据库有多少张表？")
    # LLM 失败，规则兜底
    assert result.intent == INTENT_METADATA_QA
    assert result.diagnostics["route_source"] == "rule_fallback"


def test_llm_and_rule_agreement_boosts_confidence():
    mock_llm = Mock()
    mock_response = Mock()
    mock_response.content = json.dumps(
        {
            "intent": "metadata_qa",
            "confidence": 0.8,
            "agent": "metadata_qa_agent",
            "action": "count_tables",
            "parameters": {},
            "reason": "测试",
        }
    )
    mock_llm.invoke.return_value = mock_response

    router = make_router(llm=mock_llm, enable_rule_short_circuit=False)
    result = router.route("当前数据库有多少张表？")
    # 规则与 LLM 一致，置信度应高于 LLM 原始值
    assert result.confidence > 0.8
    assert result.diagnostics["calibration"] == "rule_llm_agree"


def test_context_inheritance_for_incremental_sql():
    router = make_router()
    context = {
        "current_task": {
            "intent": "sql_generate",
            "sql": "SELECT * FROM orders",
            "database_connection_id": "db-1",
            "dialect": "mysql",
        }
    }
    result = router.route("再按城市分组", context_snapshot=context)
    assert result.intent == INTENT_SQL_GENERATE
    assert result.action == "incremental_modify_sql"
    assert result.context_reference["inherited_sql"] is True


def test_reference_resolution_for_metadata_followup():
    router = make_router()
    context = {
        "current_task": {"intent": "metadata_qa"},
        "recent_tables": ["users"],
    }
    result = router.route("它有多少个字段？", context_snapshot=context)
    assert result.intent == INTENT_METADATA_QA
    assert result.parameters["table_names"] == ["users"]
