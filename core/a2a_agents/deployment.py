"""E3 独立服务装配；只复用 E2 MCP 与现有 Metadata QA 领域能力。"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Mapping

from core.agents.base import AgentContext
from core.agents.metadata_qa import MetadataQAAgent
from core.mcp_tools.client import HttpClientConfig, MCPClient, SyncMCPClient
from core.mcp_tools.metadata_client import MCPMetadataService
from core.mcp_tools.registry import build_tool_registry
from core.mcp_tools.runtime import AsyncToolGateway, ToolGateway
from core.mcp_tools.security import StaticAuthorizationPolicy
from core.mcp_tools.server import DataTalkMCPServer
from core.mcp_tools.services import DomainServices

from .mcp_security import OIDCIdentityResolver
from .security import HTTPXJWKSProvider, OIDCVerifier, current_delegation_token

OIDC_ISSUER_ENV = "DATATALK_OIDC_ISSUER"
OIDC_AUDIENCE_ENV = "DATATALK_OIDC_AUDIENCE"
A2A_MCP_URL_ENV = "DATATALK_A2A_MCP_URL"


def oidc_verifier_from_environ(environ: Mapping[str, str] | None = None) -> OIDCVerifier:
    env = os.environ if environ is None else environ
    issuer = env.get(OIDC_ISSUER_ENV, "").strip().rstrip("/")
    audience = env.get(OIDC_AUDIENCE_ENV, "").strip()
    if not issuer or not audience:
        raise RuntimeError(f"独立服务必须配置 {OIDC_ISSUER_ENV} 和 {OIDC_AUDIENCE_ENV}")
    return OIDCVerifier(
        issuer=issuer, audience=audience, jwks_provider=HTTPXJWKSProvider(issuer),
    )


def build_oidc_mcp_server(
    services: DomainServices, verifier: OIDCVerifier, *, host: str, port: int,
    enabled_tools: set[str] | None = None,
) -> DataTalkMCPServer:
    registry = build_tool_registry(services, enabled_tools=enabled_tools)
    return DataTalkMCPServer(
        AsyncToolGateway(ToolGateway(registry, StaticAuthorizationPolicy())),
        OIDCIdentityResolver(verifier), name="DataTalk E3 OIDC Tools", host=host, port=port,
    )


def mcp_streamable_http_application(server: DataTalkMCPServer):
    """持续运行的 FastMCP Streamable HTTP 应用，并提供独立健康检查。"""
    from starlette.responses import JSONResponse

    server.transport = "streamable-http"
    app = server.app.streamable_http_app()

    async def health(_request):
        return JSONResponse({"status": "ok", "service": "datatalk-mcp"})

    app.add_route("/health", health, methods=["GET"])
    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with original_lifespan(application):
            try:
                yield
            finally:
                server.gateway.close()

    app.router.lifespan_context = lifespan
    return app


def build_mcp_backed_metadata_agent(
    mcp_url: str, *, timeout_seconds: float = 10.0,
) -> tuple[MetadataQAAgent, SyncMCPClient]:
    """每次工具调用从当前 A2A 请求上下文取受限令牌，不保存用户令牌。"""
    client = SyncMCPClient(MCPClient(
        HttpClientConfig(mcp_url), timeout_seconds=timeout_seconds,
        access_token_provider=current_delegation_token,
    ))
    service = MCPMetadataService(client)
    return MetadataQAAgent(AgentContext(metadata_service=service)), client
