"""Agent 响应协议测试。"""
import pytest

from core.agents.response import AgentResponse, AgentStatus, Artifact


def test_agent_response_serialization_roundtrip():
    response = AgentResponse(
        conversation_id="conv-1",
        message_id="msg-1",
        intent="metadata_qa",
        agent="metadata_qa_agent",
        status=AgentStatus.COMPLETED,
        content="查询完成",
        data={"count": 10},
        artifacts=[Artifact(type=Artifact.TABLE_LIST, data={"tables": []})],
        suggestions=["下一步"],
        context_update={"task": {"intent": "metadata_qa"}},
        diagnostics={"source": "neo4j"},
    )

    payload = response.to_dict()
    restored = AgentResponse.from_dict(payload)

    assert restored.conversation_id == "conv-1"
    assert restored.status == AgentStatus.COMPLETED
    assert restored.data["count"] == 10
    assert len(restored.artifacts) == 1
    assert restored.artifacts[0].type == Artifact.TABLE_LIST
    assert restored.diagnostics["source"] == "neo4j"


def test_error_response():
    response = AgentResponse.error_response(
        conversation_id="conv-1",
        message_id="msg-1",
        intent="sql_generate",
        agent="sql_generation_agent",
        error="生成失败",
    )
    assert response.status == AgentStatus.FAILED
    assert response.error == "生成失败"
    assert response.content == "生成失败"


def test_clarify_response():
    response = AgentResponse.clarify_response(
        conversation_id="conv-1",
        message_id="msg-1",
        question="请提供表名",
    )
    assert response.status == AgentStatus.WAITING_FOR_INPUT
    assert response.intent == "clarify"
    assert response.agent == "router"
    assert response.artifacts[0].type == Artifact.CLARIFICATION
