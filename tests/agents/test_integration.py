"""多 Agent 集成测试：Router → Orchestrator → Agent → ContextManager。"""
import json
import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from core.agents.base import AgentContext
from core.agents.dialect_converter import DialectConversionAgent
from core.agents.fallback import FallbackAgent
from core.agents.metadata_qa import MetadataQAAgent
from core.agents.orchestrator import Orchestrator
from core.agents.registry import AgentRegistry
from core.agents.router import RouterAgent
from core.agents.service import DataTalkAgentService
from core.agents.sql_generation import SQLGenerationAgent
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.conversation.context_manager import ConversationContextManager
from core.metadata.service import MetadataService


class FakeNeo4jClient:
    def __init__(self):
        self.driver = object()

    def execute_query(self, query, parameters=None, **kwargs):
        if "count(DISTINCT d)" in query:
            return [{"databases": 1, "tables": 3, "columns": 20, "relationships": 2}]
        if "MATCH (d:Database)" in query:
            return [{"id": "db-1", "database_id": "db-1", "name": "测试库", "db_type": "mysql"}]
        if "HAS_TABLE" in query or "CONTAINS" in query:
            return [{"id": "table:db.users", "name": "users", "comment": "用户表"}]
        if "MATCH (t:Table {name:" in query:
            return [{"id": "table:db.users", "name": "users", "comment": "用户表"}]
        if "MATCH (t:Table {id:" in query:
            return [
                {"id": "col-1", "name": "id", "data_type": "bigint", "is_primary_key": True},
                {"id": "col-2", "name": "name", "data_type": "varchar", "is_primary_key": False},
            ]
        return []


@pytest.fixture
def service():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "test.db")
        context_manager = ConversationContextManager(db_path)
        neo4j_client = FakeNeo4jClient()
        metadata_service = MetadataService(neo4j_client=neo4j_client)

        sql_generator = Mock()
        sql_generator.generate_sql.return_value = {
            "sql": "SELECT COUNT(*) FROM orders",
            "status": "success",
            "validation": {"valid": True},
            "allowed_tables": ["orders"],
            "history_id": 1,
        }
        sql_generator.sql_chain.dialect = "mysql"

        context = AgentContext(
            llm=None,
            neo4j_client=neo4j_client,
            metadata_service=metadata_service,
            sql_generator=sql_generator,
            context_manager=context_manager,
            conversation_store=None,
        )

        registry = AgentRegistry()
        registry.register(MetadataQAAgent(context))
        registry.register(SQLGenerationAgent(context))
        registry.register(SQLOptimizationAgent(context))
        registry.register(DialectConversionAgent(context))
        registry.register(FallbackAgent(context))

        router = RouterAgent(llm=None)
        orchestrator = Orchestrator(registry=registry, context=context)
        yield DataTalkAgentService(
            router=router,
            orchestrator=orchestrator,
            context_manager=context_manager,
            conversation_store=None,
        )


def test_metadata_count_tables_end_to_end(service):
    response = service.handle_message(
        user_query="当前数据库有多少张表？",
        conversation_id="conv-1",
    )
    assert response.status.value == "completed"
    assert response.agent == "metadata_qa_agent"
    assert "张表" in response.content
    assert response.diagnostics["source_info"]["source"] == "neo4j"


def test_sql_generation_end_to_end(service):
    response = service.handle_message(
        user_query="查询最近 7 天订单数量",
        conversation_id="conv-1",
    )
    assert response.status.value == "completed"
    assert response.agent == "sql_generation_agent"
    assert response.artifacts[0].type == "sql"
    assert "SELECT" in response.artifacts[0].data["sql"]


def test_context_inheritance_across_turns(service):
    # 第一轮：元数据查询
    response1 = service.handle_message(
        user_query="users 表的结构是什么？",
        conversation_id="conv-1",
    )
    assert response1.agent == "metadata_qa_agent"

    # 第二轮：指代追问，应继承 users 表
    response2 = service.handle_message(
        user_query="它有多少个字段？",
        conversation_id="conv-1",
    )
    assert response2.agent == "metadata_qa_agent"
    # 上下文已记录 users
    context = service.context_manager.get_context("conv-1")
    assert "users" in context.recent_tables


def test_low_confidence_returns_clarification(service):
    response = service.handle_message(
        user_query="随便说点什么没有明确意图",
        conversation_id="conv-1",
    )
    assert response.intent == "clarify"
    assert response.status.value == "waiting_for_input"



def test_sql_optimization_end_to_end_with_inline_sql(service):
    response = service.handle_message(
        user_query="帮我优化这段 SQL：SELECT * FROM users",
        conversation_id="conv-opt-inline",
    )
    assert response.status.value == "completed"
    assert response.agent == "sql_optimization_agent"
    assert response.artifacts[0].type == "optimization_report"
    assert response.data["original_sql"] == "SELECT * FROM users"


def test_dialect_conversion_end_to_end_with_inline_sql(service):
    response = service.handle_message(
        user_query="把这段 Hive SQL 转换成 MySQL：SELECT id FROM users",
        conversation_id="conv-convert-inline",
    )
    assert response.status.value == "completed"
    assert response.agent == "dialect_conversion_agent"
    assert response.artifacts[0].type == "dialect_conversion"
    assert response.data["source_dialect"] == "hive"
    assert response.data["target_dialect"] == "mysql"
    assert response.data["source_sql"] == "SELECT id FROM users"


def test_generation_then_optimization_inherits_sql(service):
    first = service.handle_message(
        user_query="查询最近 7 天订单数量",
        conversation_id="conv-generate-opt",
    )
    assert first.agent == "sql_generation_agent"

    second = service.handle_message(
        user_query="优化一下",
        conversation_id="conv-generate-opt",
    )
    assert second.agent == "sql_optimization_agent"
    assert second.data["original_sql"] == "SELECT COUNT(*) FROM orders"


def test_generation_then_dialect_conversion_inherits_sql_and_dialect(service):
    first = service.handle_message(
        user_query="查询最近 7 天订单数量",
        conversation_id="conv-generate-convert",
    )
    assert first.agent == "sql_generation_agent"

    second = service.handle_message(
        user_query="转换成 PostgreSQL",
        conversation_id="conv-generate-convert",
    )
    assert second.agent == "dialect_conversion_agent"
    assert second.data["source_sql"] == "SELECT COUNT(*) FROM orders"
    assert second.data["source_dialect"] == "mysql"
    assert second.data["target_dialect"] == "postgresql"
