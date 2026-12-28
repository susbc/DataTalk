"""工作流入口与桌面入口采用相同的澄清和切题边界。"""
from langgraph.checkpoint.memory import InMemorySaver

from core.agents.base import AgentContext
from core.agents.registry import AgentRegistry
from core.agents.response import AgentStatus
from core.agents.router import RouterAgent
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.conversation.context_manager import ConversationContextManager
from core.workflow.service import LangGraphAgentService


def test_topic_switch_and_resume_optimization_in_graph():
    manager = ConversationContextManager(":memory:")
    registry = AgentRegistry()
    registry.register(SQLOptimizationAgent(AgentContext()))
    agent = LangGraphAgentService(
        router=RouterAgent(), registry=registry, checkpointer=InMemorySaver(), context_manager=manager,
    )

    def ask(question):
        return agent.handle_message(tenant_id="tenant", conversation_id="chat", user_query=question)

    try:
        manager.update_task("chat", database_connection_id=0, dialect="sqlite", sql="SELECT 1")
        assert ask("调优 SELECT 2").data["original_sql"] == "SELECT 2"
        assert ask("再调优一下").data["original_sql"] == "SELECT 2"
        assert ask("换个问题，优化一下").status == AgentStatus.WAITING_FOR_INPUT
        task = manager.restore_task("chat")
        assert task.sql is None and task.discussion_sql is None and task.database_connection_id == 0
        assert ask("SELECT 3").data["original_sql"] == "SELECT 3"
        assert not manager.restore_task("chat").pending_parameters
    finally:
        manager.close()
