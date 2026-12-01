"""第一阶段多 Agent 系统端到端验证脚本。

验证场景：
1. 元数据问讯（表数量、表结构、字段搜索、图谱统计）
2. SQL 生成
3. 连续追问与上下文继承
4. 低置信度澄清
5. 多任务调度（预留，当前 Phase 1 仅支持单任务）
"""
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock

# 确保项目根目录在 sys.path 中
sys.path.insert(0, str(Path(__file__).parents[1]))

from core.agents.base import AgentContext
from core.agents.fallback import FallbackAgent
from core.agents.metadata_qa import MetadataQAAgent
from core.agents.orchestrator import Orchestrator
from core.agents.registry import AgentRegistry
from core.agents.router import RouterAgent
from core.agents.service import DataTalkAgentService
from core.agents.sql_generation import SQLGenerationAgent
from core.conversation.context_manager import ConversationContextManager
from core.metadata.service import MetadataService


class FakeNeo4jClient:
    """模拟 Neo4j 客户端，用于离线验证。"""

    def __init__(self):
        self.driver = object()

    def execute_query(self, query, parameters=None, **kwargs):
        if "count(DISTINCT d)" in query:
            return [{"databases": 1, "tables": 3, "columns": 20, "relationships": 2}]
        if "MATCH (d:Database)" in query and "RETURN" in query:
            return [
                {"id": "db-1", "database_id": "db-1", "name": "测试库", "db_type": "mysql"}
            ]
        if "MATCH (t:Table {name:" in query:
            return [{"id": "table:db.users", "name": "users", "comment": "用户表"}]
        if "MATCH (t:Table {id:" in query:
            return [
                {"id": "col-1", "name": "id", "data_type": "bigint", "is_primary_key": True, "comment": "用户ID"},
                {"id": "col-2", "name": "name", "data_type": "varchar", "is_primary_key": False, "comment": "用户名"},
                {"id": "col-3", "name": "created_at", "data_type": "datetime", "is_primary_key": False, "comment": "创建时间"},
            ]
        # list_tables / search_tables 等表列表查询
        if ("HAS_TABLE" in query or "CONTAINS" in query) and (
            "RETURN t.id" in query or "t.name AS name" in query
        ):
            return [
                {"id": "table:db.users", "name": "users", "comment": "用户表"},
                {"id": "table:db.orders", "name": "orders", "comment": "订单表"},
            ]
        return []


def build_service():
    """构建离线验证用 Agent 服务。"""
    tmpdir = tempfile.mkdtemp(prefix="datatalk_verify_")
    db_path = str(Path(tmpdir) / "verify.db")
    context_manager = ConversationContextManager(db_path)
    neo4j_client = FakeNeo4jClient()
    metadata_service = MetadataService(neo4j_client=neo4j_client)

    sql_generator = Mock()
    sql_generator.generate_sql.return_value = {
        "sql": "SELECT COUNT(*) FROM orders WHERE created_at >= DATE_SUB(CURDATE(), INTERVAL 7 DAY)",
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
    registry.register(FallbackAgent(context))

    router = RouterAgent(llm=None)
    orchestrator = Orchestrator(registry=registry, context=context)
    service = DataTalkAgentService(
        router=router,
        orchestrator=orchestrator,
        context_manager=context_manager,
        conversation_store=None,
    )
    return service, context_manager


def print_response(title, response):
    """格式化输出响应。"""
    print(f"\n{'=' * 60}")
    print(f"【{title}】")
    print(f"Agent: {response.agent} | Intent: {response.intent} | Status: {response.status.value}")
    print(f"Content: {response.content[:200]}...")
    if response.artifacts:
        print(f"Artifacts: {[a.type for a in response.artifacts]}")
    if response.error:
        print(f"Error: {response.error}")
    print(f"Diagnostics: {json.dumps(response.diagnostics, ensure_ascii=False, default=str)[:200]}...")


def main():
    service, context_manager = build_service()
    results = []

    # 场景 1：元数据问讯 - 表数量
    response1 = service.handle_message(
        user_query="当前数据库有多少张表？",
        conversation_id="conv-verify",
    )
    print_response("场景 1：元数据问讯 - 表数量", response1)
    results.append(("表数量查询", response1.agent == "metadata_qa_agent" and response1.status.value == "completed"))

    # 场景 2：元数据问讯 - 表结构
    response2 = service.handle_message(
        user_query="users 表的结构是什么？",
        conversation_id="conv-verify",
    )
    print_response("场景 2：元数据问讯 - 表结构", response2)
    results.append(("表结构查询", response2.agent == "metadata_qa_agent" and "users" in response2.content))

    # 场景 3：连续追问 - 指代继承
    response3 = service.handle_message(
        user_query="它有多少个字段？",
        conversation_id="conv-verify",
    )
    print_response("场景 3：连续追问 - 指代继承", response3)
    context = context_manager.get_context("conv-verify")
    results.append(("指代继承", "users" in context.recent_tables))

    # 场景 4：SQL 生成
    response4 = service.handle_message(
        user_query="查询最近 7 天订单数量",
        conversation_id="conv-verify",
    )
    print_response("场景 4：SQL 生成", response4)
    results.append(("SQL 生成", response4.agent == "sql_generation_agent" and response4.artifacts))

    # 场景 5：低置信度澄清
    response5 = service.handle_message(
        user_query="随便说点什么没有明确意图",
        conversation_id="conv-verify",
    )
    print_response("场景 5：低置信度澄清", response5)
    results.append(("低置信度澄清", response5.intent == "clarify" and response5.status.value == "waiting_for_input"))

    # 场景 6：图谱统计
    response6 = service.handle_message(
        user_query="当前知识图谱中有多少个表节点？",
        conversation_id="conv-verify",
    )
    print_response("场景 6：图谱统计", response6)
    results.append(("图谱统计", response6.agent == "metadata_qa_agent" and "Neo4j" in response6.content))

    # 汇总
    print(f"\n{'=' * 60}")
    print("验证结果汇总：")
    all_passed = True
    for name, passed in results:
        status = "✅ 通过" if passed else "❌ 失败"
        print(f"  {name}: {status}")
        all_passed = all_passed and passed

    print(f"\n总体结果: {'✅ 全部通过' if all_passed else '❌ 存在失败'}")
    return all_passed


if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1)
