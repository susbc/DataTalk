"""Orchestrator 测试。"""
import time
from unittest.mock import Mock

import pytest

from core.agents.base import AgentContext, AgentInput
from core.agents.orchestrator import Orchestrator, OrchestratorConfig
from core.agents.registry import AgentRegistry
from core.agents.response import AgentResponse, AgentStatus
from core.agents.router import RouteResult


class DummyAgent:
    def __init__(self, name, intents, response=None, delay=0):
        self.name = name
        self.supported_intents = tuple(intents)
        self.response = response
        self.delay = delay
        self.calls = []

    def execute(self, agent_input: AgentInput) -> AgentResponse:
        self.calls.append(agent_input)
        if self.delay:
            time.sleep(self.delay)
        if self.response:
            return self.response
        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.COMPLETED,
            content=f"{self.name} 完成",
        )


def make_orchestrator(agents, **config_kwargs):
    registry = AgentRegistry()
    for agent in agents:
        registry.register(agent)
    context = AgentContext()
    config = OrchestratorConfig(**config_kwargs)
    return Orchestrator(registry=registry, context=context, config=config)


def test_single_task_dispatch():
    agent = DummyAgent("metadata_qa_agent", ["metadata_qa"])
    orchestrator = make_orchestrator([agent])
    route = RouteResult(
        intent="metadata_qa",
        confidence=0.95,
        agent="metadata_qa_agent",
        action="count_tables",
        parameters={},
    )

    response = orchestrator.execute(
        route,
        user_query="有多少张表",
        conversation_id="conv-1",
    )

    assert response.status == AgentStatus.COMPLETED
    assert response.agent == "metadata_qa_agent"
    assert len(agent.calls) == 1
    assert agent.calls[0].parameters["action"] == "count_tables"


def test_clarify_short_circuits_agents():
    agent = DummyAgent("metadata_qa_agent", ["metadata_qa"])
    orchestrator = make_orchestrator([agent])
    route = RouteResult.clarify("请提供表名")

    response = orchestrator.execute(
        route,
        user_query="它有多少字段",
        conversation_id="conv-1",
    )

    assert response.status == AgentStatus.WAITING_FOR_INPUT
    assert len(agent.calls) == 0


def test_multi_subtasks_sequential_execution():
    agent_a = DummyAgent("sql_generation_agent", ["sql_generate"])
    agent_b = DummyAgent("dialect_conversion_agent", ["sql_convert"])
    orchestrator = make_orchestrator([agent_a, agent_b])

    route = RouteResult(
        intent="sql_generate",
        confidence=0.9,
        agent="sql_generation_agent",
        sub_tasks=[
            {"intent": "sql_generate", "agent": "sql_generation_agent", "parameters": {}},
            {"intent": "sql_convert", "agent": "dialect_conversion_agent", "parameters": {}},
        ],
    )

    response = orchestrator.execute(
        route,
        user_query="生成 SQL 并转换方言",
        conversation_id="conv-1",
    )

    assert response.status == AgentStatus.COMPLETED
    assert len(agent_a.calls) == 1
    assert len(agent_b.calls) == 1
    assert "completed_tasks" in response.data


def test_agent_call_limit_enforced():
    agent = DummyAgent("metadata_qa_agent", ["metadata_qa"])
    orchestrator = make_orchestrator([agent], max_agent_calls=2)
    route = RouteResult(
        intent="metadata_qa",
        confidence=0.9,
        agent="metadata_qa_agent",
        sub_tasks=[
            {"intent": "metadata_qa", "parameters": {}},
            {"intent": "metadata_qa", "parameters": {}},
            {"intent": "metadata_qa", "parameters": {}},
        ],
    )

    response = orchestrator.execute(
        route,
        user_query="test",
        conversation_id="conv-1",
    )

    assert response.status == AgentStatus.FAILED
    assert "上限" in response.error


def test_missing_agent_returns_error():
    orchestrator = make_orchestrator([])
    route = RouteResult(
        intent="sql_optimize",
        confidence=0.9,
        agent="sql_optimization_agent",
    )

    response = orchestrator.execute(
        route,
        user_query="优化 SQL",
        conversation_id="conv-1",
    )

    assert response.status == AgentStatus.FAILED
    assert "未找到" in response.error
