"""正式 A2A SDK Client、受限委派和断连后原任务核对。"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from core.agents.base import AgentInput
from core.agents.response import AgentResponse
from core.observability.instrumentation import measure_a2a
from core.observability.metrics import metrics

from .contracts import A2AContractError, make_send_request, response_from_task
from .registry import RemoteAgentRegistry

TokenProvider = Callable[[str, str], str]
ProgressHandler = Callable[[dict[str, Any]], None]


class A2ARemoteError(RuntimeError):
    def __init__(self, message: str, *, recoverable: bool = False):
        super().__init__(message)
        self.recoverable = recoverable


def _is_recoverable_disconnect(error: BaseException) -> bool:
    """只把真实网络／超时／流中断视为可恢复，拒绝把 401 或协议错误当断连。"""
    import httpx
    from a2a.client.errors import A2AClientTimeoutError

    if isinstance(error, (asyncio.TimeoutError, A2AClientTimeoutError)):
        return True
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.HTTPStatusError):
            return False
        if isinstance(current, (httpx.TransportError, httpx.TimeoutException, httpx.StreamError)):
            return True
        current = current.__cause__ or current.__context__
    return False


def stable_metadata_task_id(agent_input: AgentInput) -> str:
    return uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"datatalk:metadata:{agent_input.conversation_id}:{agent_input.message_id}",
    ).hex


class AsyncMetadataA2AClient:
    def __init__(
        self, registry: RemoteAgentRegistry, token_provider: TokenProvider, *,
        timeout_seconds: float = 10.0, recovery_timeout_seconds: float = 15.0,
        poll_interval_seconds: float = 0.1,
    ):
        self.registry = registry
        self.token_provider = token_provider
        self.timeout_seconds = timeout_seconds
        self.recovery_timeout_seconds = recovery_timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self._http = None
        self._client = None
        self.card = None

    async def open(self) -> None:
        if self._client is not None:
            return
        import httpx
        from a2a.client import ClientConfig, ClientFactory
        from a2a.utils.constants import TransportProtocol

        # 注册表仅允许回环地址使用 HTTP。直连本机服务，避免系统代理接收委派令牌
        # 或把进程中断转换为无法识别的网关响应。远程 HTTPS 仍沿用环境配置。
        registration = self.registry.get_registration("metadata_qa_agent")
        self._http = httpx.AsyncClient(
            timeout=self.timeout_seconds, trust_env=not registration.base_url.lower().startswith("http://"),
        )
        try:
            self.card = await self.registry.discover("metadata_qa_agent", httpx_client=self._http)
            self._client = ClientFactory(ClientConfig(
                streaming=True, polling=False, httpx_client=self._http,
                supported_protocol_bindings=[TransportProtocol.JSONRPC],
            )).create(self.card)
        except Exception:
            await self._http.aclose()
            self._http = None
            raise

    def _token(self, task_id: str, run_id: str) -> str:
        token = self.token_provider(task_id, run_id)
        if not isinstance(token, str) or not token:
            raise A2ARemoteError("身份委派服务未返回有效令牌")
        return token

    @staticmethod
    def _call_context(token: str, timeout: float):
        from a2a.client import ClientCallContext
        return ClientCallContext(
            service_parameters={"Authorization": f"Bearer {token}", "A2A-Version": "1.0"}, timeout=timeout,
        )

    @measure_a2a
    async def execute(
        self, agent_input: AgentInput, *, run_id: str,
        task_id: str | None = None, progress: ProgressHandler | None = None,
    ) -> AgentResponse:
        await self.open()
        operation_id = task_id or stable_metadata_task_id(agent_input)
        request = make_send_request(agent_input, task_id=operation_id)
        token = self._token(operation_id, run_id)
        remote_task_id = None
        disconnected = False
        try:
            stream = self._client.send_message(
                request, context=self._call_context(token, self.timeout_seconds),
            )
            async with asyncio.timeout(self.timeout_seconds):
                async for event in stream:
                    payload = self._event_payload(event)
                    remote_task_id = payload.get("task_id") or remote_task_id
                    if progress is not None:
                        progress(payload)
        except Exception as exc:
            if not _is_recoverable_disconnect(exc):
                raise
            disconnected = True
            if progress is not None:
                progress({"event": "disconnected", "error_type": type(exc).__name__})
        if remote_task_id is None:
            if not disconnected:
                raise A2ARemoteError("A2A 流结束但未返回远程 Task ID")
            remote_task_id = await self._find_original_task(
                agent_input, operation_id=operation_id, run_id=run_id,
            )
        # 断连不是失败证明：先核对原 Task；仅长时间未终态时用同一幂等请求接管。
        task = await self._recover(
            remote_task_id, run_id,
            resume_request=request if disconnected else None,
            operation_id=operation_id, progress=progress,
        )
        response, receipt = response_from_task(task, expected_task_id=remote_task_id)
        response.diagnostics = dict(response.diagnostics)
        response.diagnostics["a2a"] = {
            **receipt, "agent_version": self.card.version,
            "transport": "JSONRPC", "disconnected": disconnected,
        }
        if disconnected:
            metrics.inc("datatalk_task_recoveries_total", operation="a2a_original_task", status="recovered")
        return response

    @staticmethod
    def _event_payload(event) -> dict[str, Any]:
        from a2a.types import TaskState
        kind = event.WhichOneof("payload")
        if kind == "status_update":
            return {
                "event": kind, "task_id": event.status_update.task_id,
                "state": TaskState.Name(event.status_update.status.state),
            }
        if kind == "artifact_update":
            return {
                "event": kind, "task_id": event.artifact_update.task_id,
                "artifact_id": event.artifact_update.artifact.artifact_id,
            }
        if kind == "task":
            return {"event": kind, "task_id": event.task.id,
                    "state": TaskState.Name(event.task.status.state)}
        return {"event": kind or "unknown"}

    @staticmethod
    def _task_from_event(event):
        kind = event.WhichOneof("payload")
        if kind == "task":
            return event.task
        return None

    @staticmethod
    def _is_terminal(task) -> bool:
        from a2a.utils.constants import TERMINAL_TASK_STATES
        from a2a.types import TaskState
        return task.status.state in set(TERMINAL_TASK_STATES) | {TaskState.TASK_STATE_INPUT_REQUIRED}

    async def get_task(self, task_id: str, *, run_id: str):
        from a2a.types import GetTaskRequest
        from a2a.utils.errors import TaskNotFoundError

        await self.open()
        try:
            return await self._client.get_task(
                GetTaskRequest(id=task_id),
                context=self._call_context(self._token(task_id, run_id), self.timeout_seconds),
            )
        except Exception as exc:
            recoverable = isinstance(exc, TaskNotFoundError) or _is_recoverable_disconnect(exc)
            raise A2ARemoteError(
                f"A2A 原任务查询失败：{type(exc).__name__}", recoverable=recoverable,
            ) from exc

    async def _find_original_task(self, agent_input: AgentInput, *, operation_id: str, run_id: str) -> str:
        from a2a.types import ListTasksRequest
        from .contracts import payload_sha256
        from .operations import task_binding

        await self.open()
        expected_hash = payload_sha256(agent_input.__dict__)
        deadline = time.monotonic() + self.recovery_timeout_seconds
        last_error = None
        while time.monotonic() < deadline:
            try:
                response = await self._client.list_tasks(
                    ListTasksRequest(
                        context_id=agent_input.conversation_id,
                        include_artifacts=True, page_size=100,
                    ),
                    context=self._call_context(
                        self._token(operation_id, run_id), self.timeout_seconds,
                    ),
                )
                matches = [
                    task for task in response.tasks
                    if task_binding(task).get("idempotency_key") == operation_id
                    and task_binding(task).get("request_sha256") == expected_hash
                ]
                if len(matches) > 1:
                    raise A2AContractError("同一幂等键返回多个远程 Task")
                if matches:
                    return matches[0].id
                last_error = "尚未查询到原任务"
            except Exception as exc:
                if not _is_recoverable_disconnect(exc):
                    raise
                last_error = type(exc).__name__
            await asyncio.sleep(self.poll_interval_seconds)
        raise A2ARemoteError(
            f"按幂等键恢复原 Task 超时：{last_error or '无匹配任务'}", recoverable=True,
        )

    async def _resume_original(self, request, *, operation_id: str, run_id: str, progress) -> None:
        """同一操作键的受控接管；Server 会对仍在运行的 producer 只返回快照。"""
        try:
            stream = self._client.send_message(
                request, context=self._call_context(
                    self._token(operation_id, run_id), self.timeout_seconds,
                ),
            )
            async with asyncio.timeout(self.timeout_seconds):
                async for event in stream:
                    if progress is not None:
                        payload = self._event_payload(event)
                        payload["event"] = "recovery_" + str(payload["event"])
                        progress(payload)
        except Exception as exc:
            if not _is_recoverable_disconnect(exc):
                raise

    async def _recover(
        self, task_id: str, run_id: str, *, resume_request=None,
        operation_id: str | None = None, progress=None,
    ):
        deadline = time.monotonic() + self.recovery_timeout_seconds
        resume_at = time.monotonic() + min(1.0, self.recovery_timeout_seconds / 3)
        resume_attempted = False
        last_error = None
        while time.monotonic() < deadline:
            try:
                task = await self.get_task(task_id, run_id=run_id)
                if self._is_terminal(task):
                    return task
            except A2ARemoteError as exc:
                if not exc.recoverable:
                    raise
                last_error = exc
                metrics.inc("datatalk_a2a_retries_total", operation="get_original_task", status="error")
            if resume_request is not None and not resume_attempted and time.monotonic() >= resume_at:
                resume_attempted = True
                metrics.inc("datatalk_a2a_retries_total", operation="resume_original", status="recovered")
                if progress is not None:
                    progress({"event": "resume_original", "task_id": task_id})
                await self._resume_original(
                    resume_request, operation_id=operation_id or "", run_id=run_id, progress=progress,
                )
            await asyncio.sleep(self.poll_interval_seconds)
        raise A2ARemoteError(
            f"A2A 断连恢复超时：{last_error or '任务未进入终态'}", recoverable=True,
        )

    async def cancel(self, task_id: str, *, run_id: str):
        from a2a.types import CancelTaskRequest
        await self.open()
        return await self._client.cancel_task(
            CancelTaskRequest(id=task_id),
            context=self._call_context(self._token(task_id, run_id), self.timeout_seconds),
        )

    async def close(self) -> None:
        try:
            if self._client is not None:
                await self._client.close()
        finally:
            if self._http is not None:
                await self._http.aclose()
            self._client = None
            self._http = None


class SyncMetadataA2AClient:
    """独立事件循环供同步 LangGraph 节点使用；复用 HTTP Client。"""

    def __init__(self, client: AsyncMetadataA2AClient):
        self.client = client
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="datatalk-a2a-client")
        self._thread.start()
        self._closed = False

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _run(self, coroutine):
        if self._closed:
            raise RuntimeError("A2A Client 已关闭")
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        return future.result(timeout=self.client.recovery_timeout_seconds + self.client.timeout_seconds + 3)

    def execute(self, agent_input: AgentInput, **kwargs) -> AgentResponse:
        return self._run(self.client.execute(agent_input, **kwargs))

    def get_task(self, task_id: str, **kwargs):
        return self._run(self.client.get_task(task_id, **kwargs))

    def cancel(self, task_id: str, **kwargs):
        return self._run(self.client.cancel(task_id, **kwargs))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            future = asyncio.run_coroutine_threadsafe(self.client.close(), self._loop)
            future.result(timeout=5)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)
            self._loop.close()


def httpx_error():
    import httpx
    return httpx.HTTPError
