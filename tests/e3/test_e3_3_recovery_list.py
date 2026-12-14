"""断连恢复只应枚举当前委派的任务，使用 SDK 内存存储，无需启动服务。"""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from core.a2a_agents.operations import SQLOperationStore, remote_task_id, task_binding
from core.a2a_agents.security import A2AAuthenticationError, DelegationIdentity
from core.a2a_agents.server import build_metadata_a2a_application, owner_from_context
from core.agents.base import AgentContext
from core.agents.metadata_qa import MetadataQAAgent


@pytest_asyncio.fixture
async def recovery():
    from a2a.server.context import ServerCallContext
    from a2a.server.tasks import InMemoryTaskStore
    from a2a.types import Task, TaskState

    identity = DelegationIdentity(
        user_subject="alice", service_subject="agent", tenant_id="tenant",
        scopes=frozenset({"metadata:read"}), task_id="operation", run_id="run",
        jti="jti", expires_at=2_000_000_000, audience="metadata", issuer="https://id.invalid",
    )
    context = ServerCallContext(state={"delegation": identity}, tenant=identity.tenant_id)
    store = InMemoryTaskStore(owner_resolver=owner_from_context, use_copying=False)
    app = build_metadata_a2a_application(
        MetadataQAAgent(AgentContext()), base_url="https://agent.invalid",
        verifier=SimpleNamespace(issuer=identity.issuer), task_store=store,
    )
    handler = app.state.a2a_handler
    task = Task(id=remote_task_id(identity.tenant_id, identity.task_id), context_id="chat")
    task.status.state = TaskState.TASK_STATE_COMPLETED
    task.status.timestamp.seconds = 1_700_000_000
    task.metadata["datatalk"] = {
        "idempotency_key": identity.task_id, "run_id": identity.run_id, "request_sha256": "a" * 64,
        "owner_sha256": identity.owner,
    }
    task.artifacts.add(artifact_id="result")
    task.history.add(message_id="first")
    task.history.add(message_id="last")
    await store.save(task, context)
    try:
        yield handler, context, task
    finally:
        await handler.aclose()
        await handler.operation_store.close()


@pytest.mark.asyncio
async def test_restore_old_task_beyond_first_hundred_in_one_lookup(recovery, monkeypatch):
    from a2a.types import ListTasksRequest, Task

    handler, context, original = recovery
    store = handler.task_store
    for i in range(100):
        operation = f"new-{i}"
        task = Task(id=remote_task_id(context.tenant, operation), context_id=original.context_id)
        task.status.timestamp.seconds = original.status.timestamp.seconds + 1 + i
        task.metadata["datatalk"] = {"idempotency_key": operation, "run_id": "run"}
        await store.save(task, context)

    params = ListTasksRequest(context_id="chat", page_size=100, include_artifacts=True)
    first = await store.list(params, context)
    assert first.total_size == 101 and first.next_page_token
    assert all(task.id != original.id for task in first.tasks)
    monkeypatch.setattr(store, "get", AsyncMock(wraps=store.get))
    monkeypatch.setattr(store, "list", AsyncMock(wraps=store.list))
    page = await handler.on_list_tasks(params, context)
    assert list(page.tasks) == [original]
    assert page.page_size == 100 and page.total_size == 1 and not page.next_page_token
    assert task_binding(page.tasks[0])["request_sha256"] == "a" * 64
    store.get.assert_awaited_once_with(original.id, context)
    store.list.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_applies_sdk_filters_and_history_without_mutating_task(recovery):
    from a2a.types import ListTasksRequest, TaskState
    from a2a.utils.constants import DEFAULT_LIST_TASKS_PAGE_SIZE
    from a2a.utils.errors import InvalidParamsError

    handler, context, original = recovery
    params = ListTasksRequest(context_id="chat", status=original.status.state, history_length=1)
    params.status_timestamp_after.CopyFrom(original.status.timestamp)
    page = await handler.on_list_tasks(params, context)
    assert page.page_size == DEFAULT_LIST_TASKS_PAGE_SIZE
    assert not page.tasks[0].artifacts
    assert [m.message_id for m in page.tasks[0].history] == ["last"]
    assert len(original.history) == 2 and len(original.artifacts) == 1

    params.status_timestamp_after.nanos = 1
    assert not (await handler.on_list_tasks(params, context)).tasks
    params.ClearField("status_timestamp_after")
    params.status = TaskState.TASK_STATE_WORKING
    assert not (await handler.on_list_tasks(params, context)).tasks
    with pytest.raises(InvalidParamsError):
        await handler.on_list_tasks(ListTasksRequest(context_id="chat", history_length=-1), context)
    with pytest.raises(A2AAuthenticationError):
        await handler.on_list_tasks(ListTasksRequest(context_id="chat", page_size=101), context)


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["run", "operation", "context", "owner", "tenant", "service", "tables"])
async def test_recovery_requires_the_original_binding(recovery, mismatch):
    from a2a.types import ListTasksRequest

    handler, context, task = recovery
    identity = context.state["delegation"]
    params = ListTasksRequest(context_id="chat", include_artifacts=True)
    if mismatch == "run":
        context.state["delegation"] = replace(identity, run_id="other")
    elif mismatch == "operation":
        task.metadata["datatalk"]["idempotency_key"] = "other"
    elif mismatch == "context":
        params.context_id = "other"
    elif mismatch == "owner":
        context.state["delegation"] = replace(identity, user_subject="other")
    elif mismatch == "service":
        context.state["delegation"] = replace(identity, service_subject="other")
    elif mismatch == "tables":
        context.state["delegation"] = replace(identity, allowed_tables=frozenset({"orders"}))
    else:
        context.state["delegation"] = replace(identity, tenant_id="other")
    page = await handler.on_list_tasks(params, context)
    assert not page.tasks and not page.total_size and not page.next_page_token


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"user_subject": "other"}, {"service_subject": "other"}, {"scopes": frozenset({"graph:read"})},
    {"allowed_databases": frozenset({"orders"})}, {"allowed_tables": frozenset({"orders"})},
    {"allowed_datasources": frozenset({"other"})}, {"allow_global_graph_stats": True},
])
async def test_delegation_binding_distinguishes_new_grants_from_token_refresh(recovery, change):
    from a2a.types import GetTaskRequest
    from a2a.utils.errors import TaskNotFoundError

    handler, context, task = recovery
    identity = context.state["delegation"]
    record, new = await handler.operation_store.claim(identity, "a" * 64)
    assert new and record.remote_task_id == task.id and record.request_sha256 == "a" * 64
    refreshed = replace(identity, jti="refresh", expires_at=identity.expires_at + 100)
    assert await handler.operation_store.claim(refreshed, "a" * 64) == (record, False)
    context.state["delegation"] = replace(refreshed, task_id=task.id)
    assert await handler.on_get_task(GetTaskRequest(id=task.id), context) == task

    changed = replace(refreshed, **change)
    with pytest.raises(A2AAuthenticationError):
        await handler.operation_store.claim(changed, "a" * 64)
    context.state["delegation"] = replace(changed, task_id=task.id)
    with pytest.raises((A2AAuthenticationError, TaskNotFoundError)):
        await handler.on_get_task(GetTaskRequest(id=task.id), context)


@pytest.mark.asyncio
async def test_legacy_task_without_binding_cannot_be_read_cancelled_or_subscribed(recovery):
    from a2a.types import CancelTaskRequest, GetTaskRequest, ListTasksRequest, SubscribeToTaskRequest

    handler, context, task = recovery
    del task.metadata["datatalk"]["owner_sha256"]
    listed = await handler.on_list_tasks(ListTasksRequest(context_id="chat"), context)
    assert not listed.tasks
    context.state["delegation"] = replace(context.state["delegation"], task_id=task.id)
    with pytest.raises(A2AAuthenticationError):
        await handler.on_get_task(GetTaskRequest(id=task.id), context)
    with pytest.raises(A2AAuthenticationError):
        await handler.on_cancel_task(CancelTaskRequest(id=task.id), context)
    with pytest.raises(A2AAuthenticationError):
        await anext(handler.on_subscribe_to_task(SubscribeToTaskRequest(id=task.id), context))


@pytest.mark.asyncio
async def test_operation_storage_digest_preserves_wire_hash_and_rejects_unbound_rows(recovery):
    from sqlalchemy.exc import IntegrityError

    _, context, task = recovery
    identity = context.state["delegation"]
    engine = MagicMock()
    write = engine.begin.return_value.__aenter__.return_value
    write.execute = AsyncMock()
    store = SQLOperationStore(engine, create_table=False)
    digest = task_binding(task)["request_sha256"]
    record, new = await store.claim(identity, digest)
    values = write.execute.await_args.args[0].compile().params
    assert new and record.request_sha256 == digest
    assert values["request_sha256"] != digest and values["remote_task_id"] == task.id
    write.execute.side_effect = IntegrityError("duplicate", None, Exception())
    row = MagicMock()
    row.mappings.return_value.one.return_value = values
    engine.connect.return_value.__aenter__.return_value.execute = AsyncMock(return_value=row)
    assert await store.claim(replace(identity, jti="new"), digest) == (record, False)
    with pytest.raises(A2AAuthenticationError):
        await store.claim(replace(identity, service_subject="other"), digest)
    values["request_sha256"] = digest
    with pytest.raises(A2AAuthenticationError):
        await store.claim(identity, digest)
