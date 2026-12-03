"""E2.1 真实 Stdio／Streamable HTTP、授权发现和 Trace 测试。"""
from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core.mcp_tools.client import HttpClientConfig, MCPClient, StdioClientConfig, SyncMCPClient
from core.mcp_tools.errors import AUTH_REQUIRED, INVALID_ARGUMENT, TIMEOUT
from scripts.e2.probe_server import build_server, identity
from core.mcp_tools.errors import TOOL_DISABLED

ROOT = Path(__file__).resolve().parents[2]
TOKEN = "e2-test-only-token"


def stdio_client(token: str | None = TOKEN) -> MCPClient:
    return MCPClient(
        StdioClientConfig(
            command=sys.executable,
            args=(str(ROOT / "scripts/e2/probe_server.py"),),
            cwd=str(ROOT), env={**os.environ, "E2_TEST_TOKEN": TOKEN},
        ),
        test_token=token, timeout_seconds=3,
    )


def test_direct_gateway_and_schema_validation():
    server = build_server("stdio", 8765)
    gateway = server.gateway.gateway
    try:
        result = gateway.invoke("contract_probe", {"value": "ok"}, identity(), trace_id="a" * 32)
        assert result["ok"] is True
        assert result["data"]["user_subject"] == "probe-user"
        assert result["data"]["service_subject"] == "probe-service"
        invalid = gateway.invoke("contract_probe", {"value": "ok", "tenant_id": "forged"}, identity())
        assert invalid["error"]["code"] == INVALID_ARGUMENT
        unknown = gateway.invoke("not_enabled", {}, identity())
        assert unknown["error"]["code"] == TOOL_DISABLED
    finally:
        server.gateway.close()


def test_real_stdio_json_rpc_discovery_call_and_auth():
    async def scenario():
        client = stdio_client()
        tools = await client.list_tools(trace_id="b" * 32)
        assert [tool["name"] for tool in tools] == ["contract_probe"]
        assert tools[0]["inputSchema"]["additionalProperties"] is False
        assert tools[0]["outputSchema"]["oneOf"]
        assert tools[0]["annotations"]["readOnlyHint"] is True
        result = await client.call_tool("contract_probe", {"value": "stdio"}, trace_id="c" * 32)
        assert result["ok"] is True and result["data"]["value"] == "stdio"
        assert result["trace_id"] == "c" * 32
        denied = stdio_client("wrong-token")
        assert await denied.list_tools() == []
        response = await denied.call_tool("contract_probe", {"value": "denied"})
        assert response["error"]["code"] == AUTH_REQUIRED
        timeout = await client.call_tool("contract_probe", {"value": "slow"})
        assert timeout["error"]["code"] == TIMEOUT

    asyncio.run(scenario())


def test_sync_client_does_not_nested_asyncio_run():
    async def scenario():
        client = SyncMCPClient(stdio_client())
        try:
            result = client.call_tool("contract_probe", {"value": "from-running-loop"})
            assert result["ok"] is True
        finally:
            client.close()

    asyncio.run(scenario())


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_real_streamable_http_bearer_identity_and_trace():
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/e2/probe_server.py"),
         "--transport", "streamable-http", "--port", str(port)],
        cwd=ROOT, env={**os.environ, "E2_TEST_TOKEN": TOKEN},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        url = f"http://127.0.0.1:{port}/mcp"
        for _ in range(60):
            if process.poll() is not None:
                stdout, stderr = process.communicate(timeout=1)
                pytest.fail(f"HTTP Server 退出：{stdout}\n{stderr}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("HTTP Server 未及时监听")

        async def scenario():
            client = MCPClient(HttpClientConfig(url), test_token=TOKEN, timeout_seconds=3)
            tools = await client.list_tools(trace_id="d" * 32)
            assert [tool["name"] for tool in tools] == ["contract_probe"]
            result = await client.call_tool("contract_probe", {"value": "http"}, trace_id="e" * 32)
            assert result["ok"] is True and result["data"]["value"] == "http"
            denied = MCPClient(HttpClientConfig(url), test_token="wrong", timeout_seconds=3)
            assert await denied.list_tools() == []
            response = await denied.call_tool("contract_probe", {"value": "denied"})
            assert response["error"]["code"] == AUTH_REQUIRED

        asyncio.run(scenario())
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
