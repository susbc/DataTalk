"""SQL Optimization Agent 自动化测试。"""
import json
import sqlite3
from unittest.mock import Mock

import pytest

from core.agents.base import AgentContext, AgentInput
from core.agents.response import AgentStatus, Artifact
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.live_db import LiveDbManager
from core.metadata.service import MetadataService
from core.sql.generator import SQLGenerator


def make_input(sql=None, **kwargs):
    params = kwargs.pop("parameters", {})
    if sql is not None:
        params["sql"] = sql
    return AgentInput(
        user_query=kwargs.pop("user_query", "请优化 SQL"),
        conversation_id="conv-opt",
        message_id="msg-opt",
        intent="sql_optimize",
        parameters=params,
        **kwargs,
    )


def make_agent(llm=None):
    return SQLOptimizationAgent(AgentContext(llm=llm))


def make_llm(payload):
    llm = Mock()
    response = Mock()
    response.content = payload if isinstance(payload, str) else json.dumps(payload)
    llm.invoke.return_value = response
    return llm


def test_static_analysis_detects_common_performance_issues():
    agent = make_agent()
    issues = agent._analyze_sql(
        "SELECT * FROM users ORDER BY id", "mysql"
    )
    issue_types = {issue.type for issue in issues}
    assert "select_star" in issue_types
    assert "full_table_scan" in issue_types
    assert "order_by_without_limit" in issue_types


def test_static_analysis_detects_joins_distinct_and_repeated_scan():
    agent = make_agent()
    sql = """
    SELECT DISTINCT a.id
    FROM a
    JOIN b ON a.id = b.a_id
    JOIN c ON b.id = c.b_id
    JOIN d ON c.id = d.c_id
    JOIN a AS a2 ON a2.id = d.a_id
    WHERE a.id > 0
    """
    issue_types = {issue.type for issue in agent._analyze_sql(sql, "mysql")}
    assert {"distinct", "large_join", "repeated_scan"}.issubset(issue_types)


def test_without_llm_returns_static_report_and_original_sql():
    response = make_agent().execute(make_input("SELECT * FROM users"))
    assert response.status == AgentStatus.COMPLETED
    assert response.agent == "sql_optimization_agent"
    assert response.data["optimized_sql"] == "SELECT * FROM users"
    assert response.data["issues"]
    assert response.data["semantic_check"]["note"] == "SQL 未修改"
    assert [a.type for a in response.artifacts] == [Artifact.OPTIMIZATION_REPORT]


def test_missing_sql_requests_clarification():
    response = make_agent().execute(make_input())
    assert response.status == AgentStatus.WAITING_FOR_INPUT
    assert "SQL" in response.content


def test_extracts_inline_sql_from_user_query():
    response = make_agent().execute(make_input(
        user_query="帮我优化这段 SQL：SELECT * FROM users"
    ))
    assert response.status == AgentStatus.COMPLETED
    assert response.data["original_sql"] == "SELECT * FROM users"


def test_extracts_fenced_sql_from_user_query():
    response = make_agent().execute(make_input(
        user_query="优化：\n```sql\nSELECT id FROM users\n```"
    ))
    assert response.data["original_sql"] == "SELECT id FROM users"


def test_semantic_change_is_high_risk_and_not_executable_candidate():
    llm = make_llm({
        "issues": [],
        "optimized_sql": "SELECT id FROM users WHERE status = 1",
        "changes": [{"type": "filter", "description": "错误新增过滤"}],
        "expected_benefit": "不编造收益",
        "requires_validation": ["核对结果"],
    })
    response = make_agent(llm).execute(make_input("SELECT id FROM users"))
    semantic = response.data["semantic_check"]
    assert semantic["equivalent"] is False
    assert semantic["risk_level"] == "high"
    assert "filters" in semantic["differences"]
    assert response.data["execution_candidate"] is False
    assert [a.type for a in response.artifacts] == [Artifact.OPTIMIZATION_REPORT]


def test_table_change_is_high_risk():
    agent = make_agent()
    result = agent._check_semantic_equivalence(
        "SELECT id FROM users", "SELECT id FROM orders", "mysql"
    )
    assert result["risk_level"] == "high"
    assert "tables" in result["differences"]


def test_formatting_only_change_preserves_semantic_signature():
    llm = make_llm({
        "issues": [],
        "optimized_sql": "SELECT id, name\nFROM users\nWHERE id > 10",
        "changes": [{"type": "formatting", "description": "格式化"}],
        "expected_benefit": "无可量化收益",
        "requires_validation": ["仍需核对执行计划"],
    })
    response = make_agent(llm).execute(make_input(
        "SELECT id, name FROM users WHERE id > 10"
    ))
    assert response.data["semantic_check"]["equivalent"] is True
    assert response.data["semantic_check"]["risk_level"] == "low"
    assert response.data["execution_candidate"] is True
    assert {a.type for a in response.artifacts} == {
        Artifact.OPTIMIZATION_REPORT, Artifact.SQL
    }


def test_write_sql_from_llm_is_rejected_by_validation():
    llm = make_llm({
        "issues": [],
        "optimized_sql": "DELETE FROM users",
        "changes": [{"type": "unsafe", "description": "不安全改写"}],
        "expected_benefit": "",
        "requires_validation": [],
    })
    response = make_agent(llm).execute(make_input("SELECT * FROM users"))
    assert response.data["validation"]["valid"] is False
    assert response.data["execution_candidate"] is False
    assert "sql" not in response.context_update["task"]
    assert not any(a.type == Artifact.SQL for a in response.artifacts)


def test_invalid_llm_json_falls_back_to_static_analysis():
    response = make_agent(make_llm("不是 JSON")).execute(
        make_input("SELECT * FROM users")
    )
    assert response.status == AgentStatus.COMPLETED
    assert response.data["optimized_sql"] == "SELECT * FROM users"
    assert "LLM 调用失败" in response.data["expected_benefit"]


def test_limit_and_distinct_changes_are_detected():
    agent = make_agent()
    result = agent._check_semantic_equivalence(
        "SELECT DISTINCT id FROM users",
        "SELECT id FROM users LIMIT 10",
        "mysql",
    )
    assert result["equivalent"] is False
    assert result["risk_level"] == "high"
    assert {"limit", "distinct"}.issubset(result["differences"])


@pytest.mark.parametrize(("original", "candidate", "key"), [
    ("id FROM sales LIMIT 1", "id FROM sales LIMIT 2", "limit"),
    ("id FROM sales LIMIT 1 OFFSET 0", "id FROM sales LIMIT 1 OFFSET 1", "offset"),
    ("amount * 1.1 FROM sales", "amount * 1.2 FROM sales", "projections"),
    ("id, amount FROM sales", "amount, id FROM sales", "projections"),
    ("id, id FROM sales", "id FROM sales", "projections"),
    ("id AS order_id FROM sales", "id AS buyer_id FROM sales", "projections"),
    ("id FROM sales WHERE status = 'NEW'", "id FROM sales WHERE status = 'new'", "filters"),
    ("id FROM sales WHERE code = 'A B'", "id FROM sales WHERE code = 'AB'", "filters"),
    ("id FROM sales ORDER BY id, amount", "id FROM sales ORDER BY amount, id", "order_by"),
    ("id FROM (SELECT id FROM sales LIMIT 1) t",
     "id FROM (SELECT id FROM sales LIMIT 2) t", "structure"),
    ("id FROM sales UNION SELECT id FROM sales",
     "id FROM sales UNION ALL SELECT id FROM sales", "structure"),
    ("id FROM sales s JOIN buyers b ON s.name = 'ANN'",
     "id FROM sales s JOIN buyers b ON s.name = 'Ann'", "joins"),
])
def test_changed_semantics_only_return_an_optimization_report(original, candidate, key):
    llm = make_llm({"optimized_sql": "SELECT " + candidate})
    response = make_agent(llm).execute(make_input("SELECT " + original))
    assert response.data["validation"]["valid"]
    assert key in response.data["semantic_check"]["differences"]
    assert response.data["execution_candidate"] is False
    assert [item.type for item in response.artifacts] == [Artifact.OPTIMIZATION_REPORT]
    assert "sql" not in response.context_update["task"]


def test_semantic_check_requires_one_parsed_query_and_preserves_literal_case():
    check = make_agent()._check_semantic_equivalence
    sql = "SELECT 'Priority A' AS label FROM sales"
    assert check(sql, "select  'Priority A' as label\nfrom sales;", "mysql")["equivalent"]
    assert not check(sql, sql.replace("Priority", "priority"), "mysql")["equivalent"]
    assert not check(sql, sql + "; SELECT 2", "mysql")["equivalent"]
    # SQLGlot 将两个函数均解析为 Coalesce，但 SQLite 不支持 NVL。
    assert not check("SELECT IFNULL(NULL, 1)", "SELECT NVL(NULL, 1)", "sqlite")["equivalent"]


def test_standalone_live_optimization_uses_only_verified_tables_and_schema(tmp_path):
    target = tmp_path / "remote.db"
    with sqlite3.connect(target) as conn:
        conn.executescript("""
            CREATE TABLE invoices (id INTEGER, client_id INTEGER);
            CREATE TABLE clients (id INTEGER);
            CREATE TABLE unrelated (id INTEGER);
            INSERT INTO invoices VALUES (101, 9);
            INSERT INTO clients VALUES (9);
        """)
    live = LiveDbManager(configs={"mysql": {"url": f"sqlite:///{target}"}}, environ={})
    original = (
        "WITH bills AS (SELECT id, client_id FROM main.invoices) "
        "SELECT b.id FROM bills b JOIN clients c ON b.client_id = c.id"
    )
    llm = make_llm({"optimized_sql": original.replace("SELECT b.id", "\nSELECT b.id")})
    local = Mock()
    generator = SQLGenerator(llm, None, Mock(), live_manager=live, db_client=local)
    optimizer = SQLOptimizationAgent(AgentContext(
        llm=llm, live_manager=live, sql_generator=generator, metadata_service=MetadataService(live_manager=live),
    ))
    try:
        response = optimizer.execute(make_input(
            original, parameters={"database_connection": "live:mysql"},
        ))
        card = next(a.data for a in response.artifacts if a.type == Artifact.SQL)
        assert card["allowed_tables"] == ["clients", "invoices"]
        assert card["allowed_schemas"] == ["main"]
        result = generator.execute_sql(
            card["sql"], execution_target=card["database_id"],
            allowed_tables=card["allowed_tables"], allowed_schemas=card["allowed_schemas"],
        )
        assert result["data"] == [{"id": 101}]
        local.get_table_schema.assert_not_called()
    finally:
        live.dispose()


def test_upstream_sql_artifact_is_used_and_authorization_context_is_preserved():
    llm = make_llm({
        "issues": [],
        "optimized_sql": "SELECT id\nFROM users",
        "changes": [],
        "expected_benefit": "",
        "requires_validation": [],
    })
    response = make_agent(llm).execute(make_input(
        upstream_artifacts=[{
            "type": "sql",
            "data": {
                "sql": "SELECT id FROM users",
                "history_id": 7,
                "allowed_tables": ["users"],
                "allowed_schemas": ["main"],
                "user_query": "查询用户 ID",
                "semantic_version": "v1",
                "content_sha256": "abc123",
            },
        }]
    ))
    sql_artifact = next(a for a in response.artifacts if a.type == Artifact.SQL)
    assert sql_artifact.data["history_id"] == 7
    assert sql_artifact.data["allowed_tables"] == ["users"]
    assert sql_artifact.data["semantic_version"] == "v1"


def test_fenced_json_payload_is_supported():
    payload = SQLOptimizationAgent._extract_json(
        "```json\n{\"optimized_sql\": \"SELECT 1\", \"issues\": []}\n```"
    )
    assert payload["optimized_sql"] == "SELECT 1"


def test_sparksql_uses_sqlfluff_sparksql_dialect_for_validation():
    result = make_agent()._validate_optimized_sql(
        "SELECT id FROM users", "sparksql"
    )
    assert result["valid"] is True
