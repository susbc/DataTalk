"""Dialect Conversion Agent 与方言能力注册表测试。"""
import json
from unittest.mock import Mock

import pytest
import sqlglot

from core.agents.base import AgentContext, AgentInput
from core.agents.dialect_converter import DialectConversionAgent
from core.agents.dialect_registry import DialectCapabilityRegistry
from core.agents.response import AgentStatus, Artifact


def make_agent(llm=None):
    return DialectConversionAgent(AgentContext(llm=llm))


def make_input(sql=None, source="hive", target="mysql", **kwargs):
    params = kwargs.pop("parameters", {})
    params.update({"source_dialect": source, "target_dialect": target})
    if sql is not None:
        params["sql"] = sql
    return AgentInput(
        user_query=kwargs.pop("user_query", sql or "转换 SQL"),
        conversation_id="conv-convert",
        message_id="msg-convert",
        intent="sql_convert",
        parameters=params,
        **kwargs,
    )


def make_llm(payload):
    llm = Mock()
    response = Mock()
    response.content = payload if isinstance(payload, str) else json.dumps(payload)
    llm.invoke.return_value = response
    return llm


def test_registry_normalizes_aliases_and_lists_supported_dialects():
    registry = DialectCapabilityRegistry()
    assert registry.normalize("spark") == "sparksql"
    assert registry.normalize("postgres") == "postgresql"
    assert registry.normalize("pg") == "postgresql"
    assert registry.normalize("mariadb") == "mysql"
    assert set(registry.supported_dialects) == {
        "hive", "sparksql", "mysql", "starrocks", "postgresql", "oracle", "sqlite"
    }


def test_registry_rejects_unknown_dialect():
    with pytest.raises(ValueError, match="不支持"):
        DialectCapabilityRegistry().normalize("db2")


def test_capability_manifest_has_function_type_and_syntax_rules():
    manifest = DialectCapabilityRegistry().capability_manifest()
    mysql = manifest["dialects"]["mysql"]
    assert "EXPLODE" in mysql["unsupported_functions"]
    assert "MAP" in mysql["unsupported_data_types"]
    assert "LATERAL_VIEW" in mysql["unsupported_syntax"]
    assert manifest["version"] == "phase2-v1"


def test_registry_detects_unsupported_function_from_ast():
    tree = sqlglot.parse_one("SELECT EXPLODE(items) FROM orders", read="hive")
    issues = DialectCapabilityRegistry().analyze(tree, "mysql", render_dialect="hive")
    assert any(issue.name == "EXPLODE" for issue in issues)


def test_registry_detects_unsupported_data_type():
    tree = sqlglot.parse_one("SELECT CAST(x AS MAP<STRING, INT>) FROM t", read="hive")
    issues = DialectCapabilityRegistry().analyze(tree, "mysql", render_dialect="hive")
    assert any(issue.category == "data_type" and issue.name == "MAP" for issue in issues)


def test_registry_detects_qualify_and_lateral_view():
    registry = DialectCapabilityRegistry()
    qualify = sqlglot.parse_one(
        "SELECT * FROM t QUALIFY row_number() OVER (ORDER BY id) = 1", read="spark"
    )
    lateral = sqlglot.parse_one(
        "SELECT * FROM t LATERAL VIEW EXPLODE(items) x AS item", read="hive"
    )
    assert any(i.name == "QUALIFY" for i in registry.analyze(qualify, "mysql", render_dialect="sparksql"))
    assert any(i.name == "LATERAL_VIEW" for i in registry.analyze(lateral, "mysql", render_dialect="hive"))


def test_ast_conversion_translates_date_function_without_llm():
    llm = make_llm({})
    response = make_agent(llm).execute(make_input(
        "SELECT DATE_FORMAT(dt, 'yyyy-MM-dd') FROM orders", target="postgresql"
    ))
    assert response.status == AgentStatus.COMPLETED
    assert response.data["conversion_status"] == "converted"
    assert "TO_CHAR" in response.data["converted_sql"].upper()
    assert response.data["compatibility_issues"] == []
    assert response.data["llm"]["attempted"] is False
    llm.invoke.assert_not_called()
    assert [a.type for a in response.artifacts] == [Artifact.DIALECT_CONVERSION]


def test_same_dialect_returns_unchanged_sql():
    sql = "SELECT id FROM users"
    response = make_agent().execute(make_input(sql, source="mysql", target="mysql"))
    assert response.data["conversion_status"] == "unchanged"
    assert response.data["converted_sql"] == sql


def test_unresolved_function_marks_partial_conversion():
    response = make_agent().execute(make_input("SELECT EXPLODE(items) FROM orders"))
    assert response.data["conversion_status"] == "partial"
    assert "sql" not in response.context_update["task"]
    assert "dialect" not in response.context_update["task"]
    assert any(i["name"] == "EXPLODE" for i in response.data["compatibility_issues"])
    assert response.data["executable"] is False
    assert not any(a.type == Artifact.SQL for a in response.artifacts)


def test_llm_is_only_called_for_residual_compatibility_issues():
    llm = make_llm({
        "converted_sql": "SELECT item FROM orders, UNNEST(items) AS t(item)",
        "changes": [],
        "compatibility_notes": ["需核对集合展开"],
        "requires_validation": ["核对行数"],
    })
    response = make_agent(llm).execute(make_input("SELECT EXPLODE(items) FROM orders"))
    assert llm.invoke.call_count == 1
    assert response.data["method"] == "sqlglot_ast+llm"
    assert response.data["llm"]["attempted"] is True


def test_llm_semantic_rewrite_is_not_marked_fully_converted():
    llm = make_llm({
        "converted_sql": "SELECT id FROM orders WHERE status = 1",
        "changes": [],
        "compatibility_notes": [],
        "requires_validation": [],
    })
    response = make_agent(llm).execute(make_input("SELECT EXPLODE(items) FROM orders"))
    assert response.data["conversion_status"] == "partial"
    assert response.data["semantic_check"]["signature_consistent"] is False
    assert response.data["semantic_check"]["equivalence_proven"] is False


def test_llm_failure_preserves_deterministic_candidate():
    llm = Mock()
    llm.invoke.side_effect = RuntimeError("unavailable")
    response = make_agent(llm).execute(make_input("SELECT EXPLODE(items) FROM orders"))
    assert response.data["conversion_status"] == "partial"
    assert "EXPLODE" in response.data["converted_sql"].upper()
    assert "RuntimeError" in response.data["llm"]["error"]


def test_invalid_llm_sql_falls_back_to_ast_candidate():
    llm = make_llm({"converted_sql": "NOT A SQL", "changes": []})
    response = make_agent(llm).execute(make_input("SELECT EXPLODE(items) FROM orders"))
    assert "EXPLODE" in response.data["converted_sql"].upper()
    assert "回退" in response.data["llm"]["error"]


def test_qualify_is_auto_rewritten_but_semantic_change_is_disclosed():
    response = make_agent().execute(make_input(
        "SELECT * FROM orders QUALIFY row_number() OVER (PARTITION BY user_id ORDER BY dt) = 1",
        source="sparksql",
        target="mysql",
    ))
    assert "QUALIFY" not in response.data["converted_sql"].upper()
    assert response.data["conversion_status"] == "partial"
    assert response.data["semantic_check"]["signature_consistent"] is False
    assert any(i["name"] == "QUALIFY" for i in response.data["auto_resolved_issues"])


def test_business_semantics_never_claims_equivalence_proof():
    agent = make_agent()
    result = agent._check_business_semantics(
        "SELECT id FROM users", "SELECT id FROM users", "mysql", "mysql"
    )
    assert result["signature_consistent"] is True
    assert result["equivalence_proven"] is False
    assert "不构成" in result["note"]


def test_missing_required_inputs_request_clarification():
    missing_sql = make_agent().execute(make_input())
    missing_target = make_agent().execute(make_input("SELECT 1", target=None))
    missing_source = make_agent().execute(make_input("SELECT 1", source=None))
    assert missing_sql.status == AgentStatus.WAITING_FOR_INPUT
    assert missing_target.status == AgentStatus.WAITING_FOR_INPUT
    assert missing_source.status == AgentStatus.WAITING_FOR_INPUT


def test_unknown_target_returns_error():
    response = make_agent().execute(make_input("SELECT 1", target="db2"))
    assert response.status == AgentStatus.FAILED
    assert "不支持" in response.error


def test_multi_statement_conversion_is_rejected():
    response = make_agent().execute(make_input("SELECT 1; SELECT 2"))
    assert response.status == AgentStatus.FAILED
    assert "解析失败" in response.error


def test_inline_sql_and_context_dialect_are_supported():
    agent = make_agent()
    response = agent.execute(AgentInput(
        user_query="把这段 Hive SQL 转成 MySQL：SELECT id FROM users",
        conversation_id="conv-convert",
        message_id="msg-convert",
        intent="sql_convert",
        parameters={"source_dialect": "hive", "target_dialect": "mysql"},
    ))
    assert response.data["source_sql"] == "SELECT id FROM users"

    inherited = agent.execute(AgentInput(
        user_query="转换成 PostgreSQL",
        conversation_id="conv-convert",
        message_id="msg-convert-2",
        intent="sql_convert",
        parameters={"target_dialect": "postgresql"},
        context={"current_task": {"sql": "SELECT id FROM users", "dialect": "mysql"}},
    ))
    assert inherited.data["source_dialect"] == "mysql"
    assert inherited.data["target_dialect"] == "postgresql"


def test_upstream_sql_artifact_is_used():
    response = make_agent().execute(make_input(
        upstream_artifacts=[{"type": "sql", "data": {"sql": "SELECT id FROM users"}}]
    ))
    assert response.data["source_sql"] == "SELECT id FROM users"


def test_validation_does_not_grant_execution_authorization():
    response = make_agent().execute(make_input("SELECT id FROM users"))
    assert response.data["validation"]["execution_authorized"] is False
    assert response.data["validation"]["read_only"] is True
    assert response.data["executable"] is False


def test_mysql_date_add_literal_gets_explicit_postgresql_date_cast():
    response = make_agent().execute(make_input(
        "SELECT DATE_ADD('2026-11-30', INTERVAL 1 DAY) AS next_day",
        source="mysql",
        target="postgresql",
    ))
    converted = response.data["converted_sql"].upper()
    assert "CAST('2026-11-30' AS DATE)" in converted
    assert "INTERVAL '1 DAY'" in converted
    assert response.data["conversion_status"] == "converted"
    assert any(
        change["type"] == "syntax" and "CAST" in change["target"]
        for change in response.data["changes"]
    )


def test_mysql_datetime_interval_gets_explicit_postgresql_timestamp_cast():
    response = make_agent().execute(make_input(
        "SELECT DATE_SUB('2026-11-30 12:00:00', INTERVAL 1 HOUR) AS previous_hour",
        source="mysql",
        target="postgresql",
    ))
    converted = response.data["converted_sql"].upper()
    assert "CAST('2026-11-30 12:00:00' AS TIMESTAMP)" in converted
    assert "INTERVAL '1 HOUR'" in converted


def test_postgresql_interval_repair_does_not_touch_non_date_literal():
    agent = make_agent()
    tree = sqlglot.parse_one("SELECT 'abc' + INTERVAL '1 DAY'", read="postgres")
    _, repairs = agent._repair_target_ast(tree, "postgresql")
    assert repairs == []
    assert "CAST" not in tree.sql(dialect="postgres").upper()
