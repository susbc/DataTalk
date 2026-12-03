"""DataTalk E2 MCP Server 入口。

仅当显式提供 `DATATALK_MCP_TEST_IDENTITIES` 时启用测试身份；未配置时拒绝启动。
JSON 格式：{token: {"user": Principal 字段, "service": Principal 字段}}。
这不是生产 OIDC／身份委派实现。
"""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.app_context import create_app_context_from_env
from core.mcp_tools.registry import build_tool_registry
from core.mcp_tools.runtime import AsyncToolGateway, ToolGateway
from core.mcp_tools.security import Principal, RequestIdentity, StaticAuthorizationPolicy, TestTokenIdentityResolver
from core.mcp_tools.server import DataTalkMCPServer
from core.mcp_tools.services import DomainServices


def test_identities_from_env() -> TestTokenIdentityResolver:
    raw = os.environ.get("DATATALK_MCP_TEST_IDENTITIES")
    if not raw:
        raise RuntimeError("未配置身份提供者；E2 内置入口仅支持显式测试身份，拒绝无认证启动")
    payload = json.loads(raw)
    identities = {}
    for token, pair in payload.items():
        identities[token] = RequestIdentity(
            user=Principal(**pair["user"]), service=Principal(**pair["service"]),
        )
    return TestTokenIdentityResolver(identities)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--tools", default="", help="逗号分隔的显式工具白名单；默认启用 14 个只读工具")
    args = parser.parse_args()
    context = create_app_context_from_env()
    if not context.ensure_initialized():
        raise RuntimeError(f"应用上下文初始化失败：{context.initialization_error}")
    enabled = {item.strip() for item in args.tools.split(",") if item.strip()} or None
    registry = build_tool_registry(
        DomainServices(
            metadata_service=context.metadata_service,
            semantic_registry=context.semantic_registry,
            knowledge_retriever=context.knowledge_retriever,
        ),
        enabled_tools=enabled,
    )
    server = DataTalkMCPServer(
        AsyncToolGateway(ToolGateway(registry, StaticAuthorizationPolicy())),
        test_identities_from_env(), host=args.host, port=args.port,
    )
    try:
        server.run(args.transport)
    finally:
        context.shutdown()


if __name__ == "__main__":
    main()
