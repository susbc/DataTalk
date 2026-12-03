"""E3 OIDC MCP Server：复用 E2 工具和真实应用上下文，不接收明文凭据参数。"""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.a2a_agents.deployment import (
    build_oidc_mcp_server, mcp_streamable_http_application, oidc_verifier_from_environ,
)
from core.app_context import create_app_context_from_env
from core.mcp_tools.services import DomainServices


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--tools", default="", help="逗号分隔的显式只读工具白名单")
    args = parser.parse_args()
    context = create_app_context_from_env()
    if not context.ensure_initialized():
        raise RuntimeError(f"应用上下文初始化失败：{context.initialization_error}")
    enabled = {item.strip() for item in args.tools.split(",") if item.strip()} or None
    server = build_oidc_mcp_server(
        DomainServices(
            metadata_service=context.metadata_service,
            semantic_registry=context.semantic_registry,
            knowledge_retriever=context.knowledge_retriever,
        ),
        oidc_verifier_from_environ(), host=args.host, port=args.port, enabled_tools=enabled,
    )
    try:
        import uvicorn
        uvicorn.run(mcp_streamable_http_application(server), host=args.host, port=args.port)
    finally:
        context.shutdown()


if __name__ == "__main__":
    main()
