"""基于 A2A SDK 1.4 的 Metadata QA Server；不实现其他 Agent 服务。"""
from __future__ import annotations

import asyncio
from typing import Any

from core.agents.base import AgentInput, BaseAgent
from core.agents.response import AgentResponse
from core.live_db.registry import is_remote_metadata_target_allowed

from .contracts import (
    AGENT_RESPONSE_ARTIFACT_NAME, A2AContractError, agent_input_from_request,
    payload_sha256, response_artifact_parts,
)
from .operations import (
    InMemoryOperationStore, OperationRecord, SQLOperationStore, request_binding, task_binding,
    remote_task_id, validate_task_binding,
)
from .security import A2AAuthenticationError, DelegationIdentity, OIDCVerifier, bearer_token

AGENT_NAME = "metadata_qa_agent"
AGENT_VERSION = "1.0.0"


def _permits_remote_metadata_target(agent_input: AgentInput) -> bool:
    params = agent_input.parameters or {}
    state = agent_input.context or {}
    database_id = agent_input.selected_database()
    action = params.get("action") or state.get("route_action")
    return is_remote_metadata_target_allowed(database_id, column_search=action == "search_columns")


def metadata_agent_card(base_url: str, *, oidc_issuer: str):
    from google.protobuf import json_format
    from a2a.types import AgentCard

    base_url = base_url.rstrip("/")
    return json_format.ParseDict({
        "name": AGENT_NAME,
        "description": "DataTalk 元数据与 Neo4j 图谱问答；仅只读查询。",
        "version": AGENT_VERSION,
        "supportedInterfaces": [{
            "url": f"{base_url}/rpc", "protocolBinding": "JSONRPC",
            "protocolVersion": "1.0.0",
        }],
        "capabilities": {"streaming": True, "pushNotifications": False},
        "defaultInputModes": ["application/json"],
        "defaultOutputModes": ["application/json", "text/plain"],
        "securitySchemes": {
            "oidc": {
                "openIdConnectSecurityScheme": {
                    "description": "受限 OIDC 委派；令牌不是 Agent Card。",
                    "openIdConnectUrl": f"{oidc_issuer.rstrip('/')}/.well-known/openid-configuration",
                }
            }
        },
        "securityRequirements": [{"schemes": {"oidc": {"list": []}}}],
        "skills": [
            {
                "id": "metadata.schema", "name": "数据库元数据问答",
                "description": "数据库、表、字段和字段搜索；保留来源与完整性。",
                "tags": ["metadata", "schema", "read-only"],
                "examples": ["orders 表有哪些字段？", "当前有多少张表？"],
            },
            {
                "id": "metadata.graph", "name": "Neo4j 图谱问答",
                "description": "表关系、血缘和图谱统计；图谱子集不冒充真实库全量。",
                "tags": ["neo4j", "lineage", "read-only"],
                "examples": ["orders 的下游血缘", "图谱有多少表节点？"],
            },
        ],
    }, AgentCard())


def identity_from_context(context: Any) -> DelegationIdentity:
    identity = context.call_context.state.get("delegation")
    if not isinstance(identity, DelegationIdentity):
        raise A2AAuthenticationError("A2A 请求缺少已验证身份")
    return identity


def owner_from_context(context: Any) -> str:
    identity = context.state.get("delegation")
    if not isinstance(identity, DelegationIdentity):
        raise A2AAuthenticationError("TaskStore 拒绝未认证所有者")
    return identity.owner


class MetadataAgentExecutor:
    """A2A AgentExecutor：只调用现有 MetadataQAAgent.execute，不重写领域逻辑。"""

    def __init__(self, agent: BaseAgent, *, task_store: Any, timeout_seconds: float = 10.0):
        if agent.name != AGENT_NAME:
            raise ValueError("E3 只允许服务化 Metadata QA Agent")
        self.agent = agent
        self.task_store = task_store
        self.timeout_seconds = timeout_seconds
        self._cancelled: dict[str, asyncio.Event] = {}
        self._responses: dict[tuple[str, str], tuple[str, AgentResponse]] = {}
        self._response_lock = asyncio.Lock()

    async def execute(self, context, event_queue) -> None:
        from a2a.server.tasks import TaskUpdater
        from a2a.types import Part, Task, TaskState

        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        identity = identity_from_context(context)
        operation_id, request_hash = request_binding(context._request, identity)
        agent_input = agent_input_from_request(context._request, expected_task_id=context.task_id)
        if payload_sha256(agent_input.__dict__) != request_hash:
            raise A2AContractError("AgentInput 与幂等请求摘要不一致")
        if context.current_task is None:
            initial = Task(id=context.task_id, context_id=context.context_id)
            initial.status.state = TaskState.TASK_STATE_SUBMITTED
            initial.status.timestamp.GetCurrentTime()
            initial.metadata["datatalk"] = {
                "idempotency_key": operation_id, "request_sha256": request_hash,
                "run_id": identity.run_id, "owner_sha256": identity.owner,
            }
            # SDK 在另一个协程消费事件后才保存任务。领域查询开始前必须已可按幂等键恢复，
            # 否则此时进程退出会只剩操作键，重启后无法找到原任务。
            await self.task_store.save(initial, context.call_context)
            await event_queue.enqueue_event(initial)
        else:
            validate_task_binding(context.current_task, OperationRecord.bind(identity, request_hash))
        cancel_event = self._cancelled.setdefault(context.task_id, asyncio.Event())
        from core.observability.metrics import metrics
        metrics.set_gauge("datatalk_active_tasks", len(self._cancelled),
                          operation="metadata_a2a")
        try:
            idem_key = (identity.owner, operation_id)
            async with self._response_lock:
                previous = self._responses.get(idem_key)
            if previous is not None:
                if previous[0] != request_hash:
                    raise A2AContractError("同一 Task 的请求摘要发生变化")
                response = previous[1]
            else:
                await updater.start_work(message=updater.new_agent_message([
                    Part(text="Metadata QA 已接收任务，正在查询元数据。")
                ]))
                if cancel_event.is_set():
                    await updater.cancel()
                    return
                if not _permits_remote_metadata_target(agent_input):
                    response = AgentResponse.error_response(
                        conversation_id=agent_input.conversation_id,
                        message_id=agent_input.message_id,
                        intent=agent_input.intent, agent=AGENT_NAME,
                        error="PERMISSION_DENIED", content="此活体数据库操作仅支持本地 SQL 对话。",
                    )
                else:
                    try:
                        response = await asyncio.wait_for(
                            asyncio.to_thread(self.agent.execute, agent_input),
                            timeout=self.timeout_seconds,
                        )
                    except asyncio.TimeoutError:
                        response = AgentResponse.error_response(
                            conversation_id=agent_input.conversation_id,
                            message_id=agent_input.message_id,
                            intent=agent_input.intent, agent=AGENT_NAME,
                            error="A2A_METADATA_TIMEOUT", content="远程元数据任务执行超时。",
                        )
                async with self._response_lock:
                    self._responses[idem_key] = (request_hash, response)

            parts, metadata = response_artifact_parts(response)
            await updater.add_artifact(
                parts, name=AGENT_RESPONSE_ARTIFACT_NAME, metadata=metadata, last_chunk=True,
            )
            message = updater.new_agent_message([Part(text=response.content)])
            if cancel_event.is_set() and response.status.value != "failed":
                await updater.cancel(message=message)
            elif response.status.value == "failed":
                await updater.failed(message=message)
            elif response.status.value == "waiting_for_input":
                await updater.requires_input(message=message)
            else:
                await updater.complete(message=message)
        except (A2AContractError, A2AAuthenticationError):
            raise
        except Exception as exc:
            # 返回协议任务失败，不向客户端泄露领域异常细节或连接信息。
            await updater.failed(message=updater.new_agent_message([
                Part(text=f"Metadata QA 远程任务失败：{type(exc).__name__}")
            ]))
        finally:
            self._cancelled.pop(context.task_id, None)
            metrics.set_gauge("datatalk_active_tasks", len(self._cancelled),
                              operation="metadata_a2a")

    async def cancel(self, context, event_queue) -> None:
        from a2a.server.tasks import TaskUpdater

        identity_from_context(context)
        self._cancelled.setdefault(context.task_id, asyncio.Event()).set()
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


class AuthorizedRequestHandlerMixin:
    """Task 查询、取消与恢复列表均绑定当前受限委派。"""

    @staticmethod
    def _identity(context: Any) -> DelegationIdentity:
        identity = context.state.get("delegation")
        if not isinstance(identity, DelegationIdentity):
            raise A2AAuthenticationError("缺少已验证委派身份")
        return identity

    async def _check_task(self, context: Any, task_id: str, *, get_request=None):
        from a2a.utils.errors import TaskNotFoundError

        identity = self._identity(context)
        if identity.task_id != task_id:
            raise A2AAuthenticationError("委派令牌不能访问其他 Task")
        # 查询时直接复用 SDK 已应用历史长度限制的结果，避免重复读取或检查后再取另一版本。
        task = (await super().on_get_task(get_request, context) if get_request is not None
                else await self.task_store.get(task_id, context))
        if task is None:
            raise TaskNotFoundError
        binding = task_binding(task)
        if (
            binding.get("owner_sha256") != identity.owner or binding.get("run_id") != identity.run_id
            or remote_task_id(identity.tenant_id, binding.get("idempotency_key")) != task_id
        ):
            raise A2AAuthenticationError("任务委派已变更或缺少绑定，请新建任务")
        return task

    async def on_get_task(self, params, context):
        return await self._check_task(context, params.id, get_request=params)

    async def on_cancel_task(self, params, context):
        await self._check_task(context, params.id)
        return await super().on_cancel_task(params, context)

    async def on_subscribe_to_task(self, params, context):
        await self._check_task(context, params.id)
        async for event in super().on_subscribe_to_task(params, context):
            yield event

    async def on_list_tasks(self, params, context):
        from a2a.server.tasks import InMemoryTaskStore
        from a2a.utils.task import apply_history_length, validate_history_length, validate_page_size

        identity = self._identity(context)
        if not params.context_id or params.page_size > 100:
            raise A2AAuthenticationError("恢复列表必须限定 Context 且单页不超过 100")
        validate_history_length(params)
        if params.HasField("page_size"):
            validate_page_size(params.page_size)

        # 委派只对应一个操作。先按租户和操作键精确读取，避免先分页再过滤
        # 导致旧任务永远落在第一页之外。持久 TaskStore 仍通过 context 核对所有者。
        task_id = remote_task_id(identity.tenant_id, identity.task_id)
        task = await self.task_store.get(task_id, context)
        # 请求内的单项视图复用 SDK 的状态、时间戳、游标和默认页大小语义。
        view = InMemoryTaskStore(owner_resolver=owner_from_context, use_copying=False)
        if task is not None and task.id == task_id and task.context_id == params.context_id:
            binding = task_binding(task)
            if (binding.get("idempotency_key") == identity.task_id
                    and binding.get("owner_sha256") == identity.owner
                    and binding.get("run_id") == identity.run_id):
                await view.save(apply_history_length(task, params), context)
        response = await view.list(params, context)
        if not params.include_artifacts:
            for item in response.tasks:
                item.ClearField("artifacts")
        return response


class IdempotentRequestHandlerMixin:
    """在正式 SDK Handler 前执行原子操作认领、原 Task 返回与孤儿任务接管。"""

    async def _claim_operation(self, params, context):
        identity = self._identity(context)
        operation_id, request_hash = request_binding(params, identity)
        # 终态任务会直接返回，认领前也要验证请求正文与声明的摘要一致。
        expected = remote_task_id(identity.tenant_id, operation_id) if params.message.task_id else ""
        agent_input_from_request(params, expected_task_id=expected)
        return await self.operation_store.claim(identity, request_hash)

    def _operation_active(self, task_id: str) -> bool:
        return task_id in self._running_agents or task_id in self._pending_operations

    @staticmethod
    def _submitted_task(record: OperationRecord, context_id: str):
        from a2a.types import Task, TaskState

        task = Task(id=record.remote_task_id, context_id=context_id)
        task.status.state = TaskState.TASK_STATE_SUBMITTED
        task.status.timestamp.GetCurrentTime()
        task.metadata["datatalk"] = {
            "idempotency_key": record.operation_id,
            "request_sha256": record.request_sha256, "run_id": record.run_id, "owner_sha256": record.owner,
        }
        return task

    async def _operation_task(self, params, context):
        record, is_new = await self._claim_operation(params, context)
        task = await self.task_store.get(record.remote_task_id, context)
        if task is not None:
            validate_task_binding(task, record)
        return record, is_new, task

    async def on_message_send(self, params, context):
        from a2a.utils.constants import TERMINAL_TASK_STATES

        record, _is_new, task = await self._operation_task(params, context)
        if task is not None and task.status.state in TERMINAL_TASK_STATES:
            return task
        if task is None and self._operation_active(record.remote_task_id):
            return self._submitted_task(record, params.message.context_id)
        if task is not None and self._operation_active(record.remote_task_id):
            return task
        if task is not None:
            # 进程重启后没有运行中的 producer；同一请求接管原 Task。
            params.message.task_id = record.remote_task_id
        self._pending_operations.add(record.remote_task_id)
        try:
            return await super().on_message_send(params, context)
        finally:
            self._pending_operations.discard(record.remote_task_id)

    async def on_message_send_stream(self, params, context):
        from a2a.utils.constants import TERMINAL_TASK_STATES

        record, _is_new, task = await self._operation_task(params, context)
        if task is not None and task.status.state in TERMINAL_TASK_STATES:
            yield task
            return
        if task is None and self._operation_active(record.remote_task_id):
            yield self._submitted_task(record, params.message.context_id)
            return
        if task is not None and self._operation_active(record.remote_task_id):
            yield task
            return
        if task is not None:
            params.message.task_id = record.remote_task_id
        self._pending_operations.add(record.remote_task_id)
        try:
            async for event in super().on_message_send_stream(params, context):
                yield event
        finally:
            self._pending_operations.discard(record.remote_task_id)


def build_metadata_a2a_application(
    agent: BaseAgent, *, base_url: str, verifier: OIDCVerifier,
    task_store: Any = None, operation_store: Any = None, timeout_seconds: float = 10.0,
):
    from a2a.server.agent_execution import SimpleRequestContextBuilder
    from a2a.server.context import ServerCallContext
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.routes.agent_card_routes import create_agent_card_routes
    from a2a.server.routes.common import DefaultServerCallContextBuilder
    from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
    from a2a.server.tasks import InMemoryTaskStore
    from starlette.applications import Starlette
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse

    card = metadata_agent_card(base_url, oidc_issuer=verifier.issuer)

    class OIDCMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            if request.url.path not in {"/rpc"}:
                return await call_next(request)
            try:
                token = bearer_token(request.headers.get("authorization", ""))
                identity = verifier.verify(token)
                request.state.delegation = identity
            except A2AAuthenticationError:
                return JSONResponse(
                    {"error": {"code": "A2A_AUTH_REQUIRED", "message": "OIDC 委派验证失败"}},
                    status_code=401, headers={"WWW-Authenticate": "Bearer"},
                )
            from .security import delegation_token_scope, reset_delegation_token
            scope = delegation_token_scope(token)
            try:
                return await call_next(request)
            finally:
                reset_delegation_token(scope)

    class ContextBuilder(DefaultServerCallContextBuilder):
        def build(self, request):
            identity = request.state.delegation
            return ServerCallContext(
                state={"delegation": identity, "headers": dict(request.headers)},
                tenant=identity.tenant_id,
            )

    class OperationRequestContextBuilder(SimpleRequestContextBuilder):
        async def build(self, context, params=None, task_id=None, context_id=None, task=None):
            if task_id is None and params is not None:
                identity = context.state.get("delegation")
                if not isinstance(identity, DelegationIdentity):
                    raise A2AAuthenticationError("缺少已验证委派身份")
                operation_id, _ = request_binding(params, identity)
                task_id = remote_task_id(identity.tenant_id, operation_id)
            return await super().build(
                context=context, params=params, task_id=task_id,
                context_id=context_id, task=task,
            )

    class RequestHandler(IdempotentRequestHandlerMixin, AuthorizedRequestHandlerMixin, DefaultRequestHandler):
        pass

    store = task_store or InMemoryTaskStore(owner_resolver=owner_from_context)
    operations = operation_store or (
        SQLOperationStore(store.engine) if hasattr(store, "engine") else InMemoryOperationStore()
    )
    handler = RequestHandler(
        MetadataAgentExecutor(agent, task_store=store, timeout_seconds=timeout_seconds), store, card,
        request_context_builder=OperationRequestContextBuilder(task_store=store),
        validate_input_modes=True,
    )
    handler.operation_store = operations
    handler._pending_operations = set()
    # SDK 1.4 仅声明该字段，首次注册 producer 前不会主动初始化。
    handler._running_agents = {}

    async def health(request):
        return JSONResponse({"status": "ok", "agent": AGENT_NAME, "version": AGENT_VERSION})

    from contextlib import asynccontextmanager
    from starlette.routing import Route

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            await handler.aclose()
            await operations.close()

    app = Starlette(
        routes=[Route("/health", health, methods=["GET"])]
        + create_agent_card_routes(card)
        + create_jsonrpc_routes(handler, "/rpc", context_builder=ContextBuilder()),
        lifespan=lifespan,
    )
    app.add_middleware(OIDCMiddleware)
    app.state.a2a_handler = handler
    app.state.agent_card = card
    return app
