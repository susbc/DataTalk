"""E3.1：正式 SDK、Agent Card、DataPart、Artifact 与 Registry 控制面。"""
from __future__ import annotations

import httpx
import pytest
from google.protobuf import json_format

from core.a2a_agents.client import AsyncMetadataA2AClient, SyncMetadataA2AClient, stable_metadata_task_id
from core.a2a_agents.contracts import (
    AGENT_RESPONSE_ARTIFACT_NAME, A2AContractError, make_send_request,
    response_artifact_parts, response_from_task,
)
from core.a2a_agents.registry import RemoteAgentRegistration, RemoteAgentRegistry
from core.a2a_agents.server import AGENT_VERSION, build_metadata_a2a_application
from core.agents.base import AgentContext, AgentInput
from core.agents.metadata_qa import MetadataQAAgent
from core.agents.response import AgentResponse
from tests.e2.test_e2_2_metadata_graph import FakeMetadata
from tests.e3.helpers import LocalOIDC, running_uvicorn


def agent_input(message_id="e3-1-message"):
    return AgentInput(
        user_query="orders 表有哪些字段？", conversation_id="e3-conversation",
        message_id=message_id, intent="metadata_qa",
        parameters={"action": "table_schema", "database_id": "db-1", "table_names": ["orders"]},
    )


def test_real_a2a_card_discovery_message_artifact_and_direct_parity():
    oidc = LocalOIDC()
    local_agent = MetadataQAAgent(AgentContext(metadata_service=FakeMetadata()))
    app = build_metadata_a2a_application(
        local_agent, base_url="http://127.0.0.1", verifier=oidc.verifier(),
    )
    with running_uvicorn(app) as (base_url, _):
        # Card 中 URL 必须指向实际服务；测试启动后更新同一正式 Card。
        app.state.agent_card.supported_interfaces[0].url = f"{base_url}/rpc"
        registry = RemoteAgentRegistry({
            "metadata_qa_agent": RemoteAgentRegistration(
                "metadata_qa_agent", base_url, AGENT_VERSION,
            )
        })
        client = SyncMetadataA2AClient(AsyncMetadataA2AClient(
            registry, lambda task, run: oidc.issue(task, run), recovery_timeout_seconds=2,
        ))
        events = []
        try:
            request = agent_input()
            response = client.execute(request, run_id="e3-run-1", progress=events.append)
            direct = local_agent.execute(request)
            assert response.status == direct.status
            assert response.content == direct.content
            assert response.data == direct.data
            assert [(a.type, a.data) for a in response.artifacts] == [(a.type, a.data) for a in direct.artifacts]
            assert response.diagnostics["a2a"]["artifact_sha256"]
            assert response.diagnostics["a2a"]["agent_version"] == AGENT_VERSION
            assert response.diagnostics["a2a"]["disconnected"] is False
            assert [e["event"] for e in events].count("status_update") >= 2
            assert any(e["event"] == "artifact_update" for e in events)
            assert not hasattr(registry, "send") and not hasattr(registry, "invoke")
        finally:
            client.close()


def test_agent_card_is_public_but_never_authorizes_rpc():
    oidc = LocalOIDC()
    app = build_metadata_a2a_application(
        MetadataQAAgent(AgentContext(metadata_service=FakeMetadata())),
        base_url="http://127.0.0.1", verifier=oidc.verifier(),
    )
    with running_uvicorn(app) as (base_url, _):
        card = httpx.get(f"{base_url}/.well-known/agent-card.json").json()
        assert card["name"] == "metadata_qa_agent"
        assert len(card["skills"]) == 2
        assert card["supportedInterfaces"][0]["protocolVersion"] == "1.0.0"
        request = make_send_request(agent_input(), task_id=stable_metadata_task_id(agent_input()))
        body = {
            "jsonrpc": "2.0", "id": "1", "method": "message/send",
            "params": json_format.MessageToDict(request),
        }
        assert httpx.post(f"{base_url}/rpc", json=body).status_code == 401
        wrong = oidc.issue(stable_metadata_task_id(agent_input()), "run", audience="another-agent")
        assert httpx.post(
            f"{base_url}/rpc", json=body, headers={"Authorization": f"Bearer {wrong}"},
        ).status_code == 401


def test_artifact_hash_and_schema_are_fail_closed():
    response = AgentResponse.error_response(
        conversation_id="c", message_id="m", intent="metadata_qa", agent="metadata_qa_agent", error="x",
    )
    # 真实 MetadataService 的 updated_at 是 float；Protobuf Struct 会规范化其文本。
    response.diagnostics = {"source_info": {"updated_at": 1796175421.4697442}}
    parts, metadata = response_artifact_parts(response)
    from a2a.types import Artifact, Task, TaskState, TaskStatus
    task = Task(
        id="task-1", context_id="c", status=TaskStatus(state=TaskState.TASK_STATE_FAILED),
        artifacts=[Artifact(artifact_id="a", name=AGENT_RESPONSE_ARTIFACT_NAME, parts=parts)],
    )
    json_format.ParseDict(metadata, task.artifacts[0].metadata)
    parsed, receipt = response_from_task(task, expected_task_id="task-1")
    assert parsed.error == "x" and len(receipt["artifact_sha256"]) == 64

    body = json_format.MessageToDict(task.artifacts[0].parts[0].data)
    body["response"]["content"] = "tampered"
    task.artifacts[0].parts[0].ClearField("data")
    json_format.ParseDict({"data": body}, task.artifacts[0].parts[0])
    with pytest.raises(A2AContractError, match="SHA-256"):
        response_from_task(task, expected_task_id="task-1")


def test_registry_rejects_remote_plaintext_and_unknown_agent():
    with pytest.raises(ValueError, match="HTTPS"):
        RemoteAgentRegistration("metadata_qa_agent", "http://agent.example.com", "1.0.0")
    registry = RemoteAgentRegistry({
        "metadata_qa_agent": RemoteAgentRegistration(
            "metadata_qa_agent", "https://agent.example.com", "1.0.0",
        )
    })
    with pytest.raises(Exception, match="未注册"):
        registry.get_registration("sql_generation_agent")
