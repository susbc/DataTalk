"""异步／同步 MCP Client；身份不进入工具 JSON 参数。"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import json
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, AsyncIterator, Mapping

from .errors import INVALID_ARGUMENT, INTERNAL_ERROR, ToolFailure
from .runtime import new_trace_id
from .telemetry import new_span_id

_SECRET_KEYS = {
    "password", "passwd", "secret", "access_token", "refresh_token", "api_key",
    "authorization", "dsn", "database_url", "connection_string",
}


@dataclass(frozen=True)
class StdioClientConfig:
    command: str
    args: tuple[str, ...] = ()
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class HttpClientConfig:
    url: str


class MCPClient:
    """每次会话均执行真实 MCP initialize；测试令牌仅用于本地测试解析器。"""

    def __init__(self, transport: StdioClientConfig | HttpClientConfig, *,
                 test_token: str | None = None, timeout_seconds: float = 10.0,
                 access_token_provider=None):
        self.transport = transport
        self.test_token = test_token
        self.access_token_provider = access_token_provider
        self.timeout_seconds = timeout_seconds
        self.last_trace_id: str | None = None

    def _access_token(self) -> str | None:
        if self.access_token_provider is not None:
            return self.access_token_provider()
        return self.test_token

    def _meta(self, trace_id: str, *, include_token: bool) -> dict[str, Any]:
        datatalk: dict[str, Any] = {"trace_id": trace_id, "span_id": new_span_id()}
        if include_token:
            token = self._access_token()
            if not token:
                raise ToolFailure(INVALID_ARGUMENT, "Stdio 客户端缺少访问令牌")
            datatalk["access_token"] = token
        return {"datatalk": datatalk}

    @asynccontextmanager
    async def session(self) -> AsyncIterator[Any]:
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        if isinstance(self.transport, StdioClientConfig):
            config = self.transport
            parameters = StdioServerParameters(
                command=config.command, args=list(config.args), cwd=config.cwd,
                env=config.env or None,
            )
            transport_context = stdio_client(parameters)
            include_token = True
            http_client = None
        else:
            import httpx
            from mcp.client.streamable_http import streamable_http_client

            token = self._access_token()
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            http_client = httpx.AsyncClient(headers=headers, timeout=self.timeout_seconds)
            transport_context = streamable_http_client(self.transport.url, http_client=http_client)
            include_token = False
        try:
            async with transport_context as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(
                    read, write,
                    read_timeout_seconds=timedelta(seconds=self.timeout_seconds),
                ) as session:
                    await session.initialize()
                    yield session
        finally:
            if http_client is not None:
                await http_client.aclose()

    async def list_tools(self, *, trace_id: str | None = None) -> list[dict[str, Any]]:
        from mcp import types

        trace_id = trace_id or new_trace_id()
        self.last_trace_id = trace_id
        async with self.session() as session:
            include_token = isinstance(self.transport, StdioClientConfig)
            # SDK 1.26 的 PaginatedRequestParams 只接受序列化别名 `_meta`。
            params = types.PaginatedRequestParams(_meta=self._meta(trace_id, include_token=include_token))
            result = await session.list_tools(params=params)
            return [tool.model_dump(by_alias=True, exclude_none=True) for tool in result.tools]

    async def call_tool(self, name: str, arguments: Mapping[str, Any], *,
                        trace_id: str | None = None) -> dict[str, Any]:
        _reject_credential_arguments(arguments)
        trace_id = trace_id or new_trace_id()
        self.last_trace_id = trace_id
        async with self.session() as session:
            include_token = isinstance(self.transport, StdioClientConfig)
            result = await session.call_tool(
                name, dict(arguments), meta=self._meta(trace_id, include_token=include_token),
                read_timeout_seconds=timedelta(seconds=self.timeout_seconds),
            )
            payload = result.structuredContent
            if not isinstance(payload, dict):
                raise ToolFailure(INTERNAL_ERROR, "MCP 响应缺少结构化工具信封")
            if payload.get("trace_id") != trace_id:
                raise ToolFailure(INTERNAL_ERROR, "MCP 响应 Trace 与请求不一致")
            return payload


class SyncMCPClient:
    """供同步 LangGraph 节点使用的独立事件循环，避免嵌套 asyncio.run。"""

    def __init__(self, client: MCPClient):
        self.client = client
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="datatalk-mcp-client")
        self._thread.start()
        self._closed = False

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _run(self, coroutine):
        if self._closed:
            coroutine.close()
            raise RuntimeError("MCP Client 已关闭")
        # run_coroutine_threadsafe 不传播调用方 ContextVar。A2A 的当前请求委派
        # 必须在同步 Agent 线程中捕获，并绑定到本次 Task，不能放到共享客户端字段。
        caller_context = contextvars.copy_context()
        future = concurrent.futures.Future()

        def start() -> None:
            try:
                task = self._loop.create_task(coroutine, context=caller_context)
            except Exception as exc:
                coroutine.close()
                future.set_exception(exc)
                return

            def finish(completed) -> None:
                if completed.cancelled():
                    future.cancel()
                    return
                error = completed.exception()
                if error is not None:
                    future.set_exception(error)
                else:
                    future.set_result(completed.result())

            task.add_done_callback(finish)

        self._loop.call_soon_threadsafe(start)
        return future.result(timeout=self.client.timeout_seconds + 2)

    def list_tools(self, *, trace_id: str | None = None) -> list[dict[str, Any]]:
        return self._run(self.client.list_tools(trace_id=trace_id))

    def call_tool(self, name: str, arguments: Mapping[str, Any], *,
                  trace_id: str | None = None) -> dict[str, Any]:
        return self._run(self.client.call_tool(name, arguments, trace_id=trace_id))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        self._loop.close()


def _reject_credential_arguments(arguments: Any, *, depth: int = 0) -> None:
    if depth > 20:
        raise ToolFailure(INVALID_ARGUMENT, "工具参数嵌套深度超过限制")
    if isinstance(arguments, Mapping):
        for key, value in arguments.items():
            if str(key).casefold() in _SECRET_KEYS:
                raise ToolFailure(INVALID_ARGUMENT, "数据库或身份凭据不得进入 MCP 工具参数")
            _reject_credential_arguments(value, depth=depth + 1)
    elif isinstance(arguments, (list, tuple)):
        for value in arguments:
            _reject_credential_arguments(value, depth=depth + 1)
