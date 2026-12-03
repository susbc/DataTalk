"""14 个工具的真实 Stdio／HTTP 与直连结果一致性，以及授权发现测试。"""
from __future__ import annotations

import asyncio
import copy
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core.mcp_tools.client import HttpClientConfig, MCPClient, StdioClientConfig
from core.mcp_tools.errors import PERMISSION_DENIED
from core.mcp_tools.registry import TOOL_NAMES
from scripts.e2.test_domain_server import METADATA_TOKEN, TOKEN, build_domain_server
from tests.e2.cases import TOOL_CASES
from tests.e2.helpers import make_identity

ROOT = Path(__file__).resolve().parents[2]


def normalized(response):
    """Trace 每次不同；动态时间戳不参与领域内容相等判断。"""
    value = copy.deepcopy(response)
    value.pop("trace_id", None)
    value["source_info"].pop("updated_at", None)
    return value


def direct_results():
    server = build_domain_server()
    try:
        results = {
            name: server.gateway.gateway.invoke(name, arguments, make_identity())
            for name, arguments in TOOL_CASES.items()
        }
        assert all(result["ok"] for result in results.values())
        return results
    finally:
        server.gateway.close()


def domain_stdio_client(token=TOKEN):
    return MCPClient(
        StdioClientConfig(
            command=sys.executable, args=(str(ROOT / "scripts/e2/test_domain_server.py"),),
            cwd=str(ROOT), env=dict(os.environ),
        ),
        test_token=token, timeout_seconds=10,
    )


def test_all_14_stdio_results_equal_direct_domain_results():
    expected = direct_results()

    async def scenario():
        client = domain_stdio_client()
        tools = await client.list_tools()
        assert {tool["name"] for tool in tools} == TOOL_NAMES
        observed = {}
        for name, arguments in TOOL_CASES.items():
            response = await client.call_tool(name, arguments)
            assert response["ok"] is True, response
            observed[name] = response
        return observed

    observed = asyncio.run(scenario())
    assert set(observed) == TOOL_NAMES
    for name in TOOL_CASES:
        assert observed[name]["data"] == expected[name]["data"], name
        assert normalized(observed[name]) == normalized(expected[name]), name


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_http_domain_consistency_and_scope_filtered_discovery():
    expected = direct_results()
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/e2/test_domain_server.py"),
         "--transport", "streamable-http", "--port", str(port)],
        cwd=ROOT, env=dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        for _ in range(100):
            if process.poll() is not None:
                stdout, stderr = process.communicate(timeout=1)
                pytest.fail(f"领域 HTTP Server 退出：{stdout}\n{stderr}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("领域 HTTP Server 未及时监听")

        async def scenario():
            url = f"http://127.0.0.1:{port}/mcp"
            full = MCPClient(HttpClientConfig(url), test_token=TOKEN, timeout_seconds=10)
            metadata = MCPClient(HttpClientConfig(url), test_token=METADATA_TOKEN, timeout_seconds=10)
            full_tools = await full.list_tools()
            metadata_tools = await metadata.list_tools()
            assert {tool["name"] for tool in full_tools} == TOOL_NAMES
            assert {tool["name"] for tool in metadata_tools} == {
                "list_databases", "list_tables", "get_table_schema", "search_columns",
            }
            denied = await metadata.call_tool("parse_sql", TOOL_CASES["parse_sql"])
            assert denied["error"]["code"] == PERMISSION_DENIED
            for name, arguments in TOOL_CASES.items():
                response = await full.call_tool(name, arguments)
                assert response["ok"] is True, response
                direct = expected[name]
                assert response["data"] == direct["data"], name
                assert normalized(response) == normalized(direct), name

        asyncio.run(scenario())
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
