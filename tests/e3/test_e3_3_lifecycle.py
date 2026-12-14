"""E3.3：真实 A2A SSE、幂等、取消、超时、Artifact 与断连恢复。"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from core.a2a_agents.client import AsyncMetadataA2AClient, SyncMetadataA2AClient, stable_metadata_task_id
from core.a2a_agents.operations import remote_task_id
from core.a2a_agents.registry import RemoteAgentRegistration, RemoteAgentRegistry
from core.a2a_agents.server import AGENT_VERSION, build_metadata_a2a_application
from core.agents.base import AgentContext, AgentInput
from core.agents.metadata_qa import MetadataQAAgent
from tests.e2.test_e2_2_metadata_graph import FakeMetadata
from tests.e3.helpers import LocalOIDC, running_uvicorn


def request(message_id="lifecycle-message"):
    return AgentInput(
        user_query="orders 表有哪些字段？", conversation_id="e3-lifecycle",
        message_id=message_id, intent="metadata_qa",
        parameters={"action": "table_schema", "database_id": "db-1", "table_names": ["orders"]},
    )


class SlowMetadataAgent(MetadataQAAgent):
    def __init__(self, context, delay: float):
        super().__init__(context)
        self.delay = delay
        self.executions = 0

    def execute(self, agent_input):
        self.executions += 1
        time.sleep(self.delay)
        return super().execute(agent_input)


def registry(base_url):
    return RemoteAgentRegistry({
        "metadata_qa_agent": RemoteAgentRegistration("metadata_qa_agent", base_url, AGENT_VERSION)
    })


@pytest.mark.asyncio
async def test_initial_task_commit_precedes_events_and_domain_query():
    from core.a2a_agents.contracts import make_send_request
    from core.a2a_agents.server import MetadataAgentExecutor

    oidc = LocalOIDC()
    op = stable_metadata_task_id(request())
    identity = oidc.verifier().verify(oidc.issue(op, "first-save"))
    params = make_send_request(request(), task_id=op)
    params.message.task_id = remote_task_id(identity.tenant_id, op)
    ctx = SimpleNamespace(
        call_context=SimpleNamespace(state={"delegation": identity}),
        _request=params, current_task=None,
        task_id=params.message.task_id, context_id=params.message.context_id,
    )
    domain = FakeMetadata()
    store = AsyncMock()
    store.save.side_effect = OSError("write failed")
    executor = MetadataAgentExecutor(
        MetadataQAAgent(AgentContext(metadata_service=domain)), task_store=store,
    )
    queue = AsyncMock()
    with pytest.raises(OSError, match="write failed"):
        await executor.execute(ctx, queue)
    store.save.assert_awaited_once()
    queue.enqueue_event.assert_not_awaited()
    assert not domain.calls


@pytest.mark.asyncio
async def test_loopback_agent_uses_a_direct_connection(monkeypatch):
    oidc = LocalOIDC()
    app = build_metadata_a2a_application(
        MetadataQAAgent(AgentContext(metadata_service=FakeMetadata())),
        base_url="http://127.0.0.1", verifier=oidc.verifier(),
    )
    with running_uvicorn(app) as (base_url, _):
        app.state.agent_card.supported_interfaces[0].url = f"{base_url}/rpc"
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("NO_PROXY", "example.invalid")
        client = AsyncMetadataA2AClient(registry(base_url), oidc.issue)
        try:
            result = await client.execute(request(), run_id="local-direct")
            assert result.status.value == "completed"
        finally:
            await client.close()


def test_duplicate_submission_returns_original_task_and_rejects_binding_changes():
    oidc = LocalOIDC()
    domain = FakeMetadata()
    app = build_metadata_a2a_application(
        MetadataQAAgent(AgentContext(metadata_service=domain)),
        base_url="http://127.0.0.1", verifier=oidc.verifier(),
    )
    with running_uvicorn(app) as (base_url, _):
        app.state.agent_card.supported_interfaces[0].url = f"{base_url}/rpc"
        client = SyncMetadataA2AClient(AsyncMetadataA2AClient(
            registry(base_url), lambda task, run: oidc.issue(task, run), recovery_timeout_seconds=2,
        ))
        try:
            first = client.execute(request(), run_id="same-run")
            second = client.execute(request(), run_id="same-run")
            assert first.diagnostics["a2a"]["task_id"] == second.diagnostics["a2a"]["task_id"]
            assert first.diagnostics["a2a"]["artifact_sha256"] == second.diagnostics["a2a"]["artifact_sha256"]
            assert domain.calls == [("get_table_schema", "db-1", "orders")]

            with pytest.raises(Exception):
                client.execute(request("changed-message"), run_id="same-run", task_id=stable_metadata_task_id(request()))
            with pytest.raises(Exception):
                client.execute(request(), run_id="different-run")
        finally:
            client.close()


@pytest.mark.asyncio
async def test_real_sse_disconnect_before_task_id_recovers_by_idempotency_key():
    oidc = LocalOIDC()
    agent = SlowMetadataAgent(AgentContext(metadata_service=FakeMetadata()), delay=0.15)
    app = build_metadata_a2a_application(
        agent, base_url="http://127.0.0.1", verifier=oidc.verifier(),
    )
    with running_uvicorn(app) as (base_url, _):
        app.state.agent_card.supported_interfaces[0].url = f"{base_url}/rpc"
        client = AsyncMetadataA2AClient(
            registry(base_url), lambda task, run: oidc.issue(task, run),
            timeout_seconds=2, recovery_timeout_seconds=2, poll_interval_seconds=0.02,
        )
        try:
            await client.open()
            actual = client._client

            class DisconnectAfterFirstRealEvent:
                def __getattr__(self, name):
                    return getattr(actual, name)

                def send_message(self, *args, **kwargs):
                    async def disconnected():
                        stream = actual.send_message(*args, **kwargs)
                        try:
                            async for _event in stream:
                                # 真实 SSE 已到达并被服务端持久化，但在向执行器暴露 Task ID 前断连。
                                raise httpx.RemoteProtocolError("forced A2A SSE disconnect")
                        finally:
                            await stream.aclose()
                        if False:
                            yield None

                    return disconnected()

            client._client = DisconnectAfterFirstRealEvent()
            events = []
            response = await client.execute(request(), run_id="disconnect-run", progress=events.append)
            operation_id = stable_metadata_task_id(request())
            assert response.diagnostics["a2a"]["task_id"] == remote_task_id("tenant-a", operation_id)
            assert response.diagnostics["a2a"]["disconnected"] is True
            assert response.data["columns"][0]["name"] == "amount"
            assert any(event["event"] == "disconnected" for event in events)
            assert agent.executions == 1
        finally:
            await actual.close()
            client._client = None
            await client.close()


@pytest.mark.asyncio
async def test_real_sse_timeout_after_task_id_recovers_artifact():
    oidc = LocalOIDC()
    agent = SlowMetadataAgent(AgentContext(metadata_service=FakeMetadata()), delay=0.2)
    app = build_metadata_a2a_application(
        agent, base_url="http://127.0.0.1", verifier=oidc.verifier(), timeout_seconds=2,
    )
    with running_uvicorn(app) as (base_url, _):
        app.state.agent_card.supported_interfaces[0].url = f"{base_url}/rpc"
        client = AsyncMetadataA2AClient(
            registry(base_url), lambda task, run: oidc.issue(task, run),
            timeout_seconds=0.05, recovery_timeout_seconds=2, poll_interval_seconds=0.02,
        )
        try:
            response = await client.execute(request(), run_id="stream-timeout")
            assert response.diagnostics["a2a"]["disconnected"] is True
            assert response.diagnostics["a2a"]["artifact_sha256"]
            assert response.status.value == "completed"
            assert agent.executions == 1
        finally:
            await client.close()


@pytest.mark.asyncio
async def test_remote_cancellation_and_server_timeout_have_explicit_results():
    oidc = LocalOIDC()
    slow = SlowMetadataAgent(AgentContext(metadata_service=FakeMetadata()), delay=5)
    app = build_metadata_a2a_application(
        slow, base_url="http://127.0.0.1", verifier=oidc.verifier(), timeout_seconds=5,
    )
    with running_uvicorn(app) as (base_url, _):
        app.state.agent_card.supported_interfaces[0].url = f"{base_url}/rpc"
        client = AsyncMetadataA2AClient(
            registry(base_url), lambda task, run: oidc.issue(task, run),
            timeout_seconds=3, recovery_timeout_seconds=2, poll_interval_seconds=0.02,
        )
        try:
            events = []
            execution = asyncio.create_task(client.execute(request(), run_id="cancel-run", progress=events.append))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                remote_ids = [event.get("task_id") for event in events if event.get("task_id")]
                if remote_ids and any("WORKING" in str(event.get("state")) for event in events):
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError(f"未收到执行中事件：{events}")
            from a2a.types import TaskState
            cancelled = await client.cancel(remote_ids[-1], run_id="cancel-run")
            assert TaskState.Name(cancelled.status.state) == "TASK_STATE_CANCELED"
            response = await execution
            assert response.error == "A2A_TASK_CANCELED"
            assert response.diagnostics["a2a"]["task_state"] == "TASK_STATE_CANCELED"
        finally:
            await client.close()

    timeout_agent = SlowMetadataAgent(AgentContext(metadata_service=FakeMetadata()), delay=0.2)
    timeout_app = build_metadata_a2a_application(
        timeout_agent, base_url="http://127.0.0.1", verifier=oidc.verifier(), timeout_seconds=0.05,
    )
    with running_uvicorn(timeout_app) as (base_url, _):
        timeout_app.state.agent_card.supported_interfaces[0].url = f"{base_url}/rpc"
        client = AsyncMetadataA2AClient(
            registry(base_url), lambda task, run: oidc.issue(task, run),
            timeout_seconds=2, recovery_timeout_seconds=2,
        )
        try:
            response = await client.execute(request("server-timeout"), run_id="server-timeout-run")
            assert response.status.value == "failed"
            assert response.error == "A2A_METADATA_TIMEOUT"
            assert response.diagnostics["a2a"]["task_state"] == "TASK_STATE_FAILED"
        finally:
            await client.close()
