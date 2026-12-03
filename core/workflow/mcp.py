"""E2 LangGraph MCP 显式 Feature Flag 与现有 Agent 注册表适配。"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from core.agents.base import AgentContext
from core.agents.metadata_qa import MetadataQAAgent
from core.agents.registry import AgentRegistry

MCP_ENABLED_ENV = "DATATALK_MCP_ENABLED"
MCP_TRANSPORT_ENV = "DATATALK_MCP_TRANSPORT"
MCP_HTTP_URL_ENV = "DATATALK_MCP_HTTP_URL"
MCP_TEST_TOKEN_ENV = "DATATALK_MCP_TEST_TOKEN"
MCP_TIMEOUT_ENV = "DATATALK_MCP_TIMEOUT_SECONDS"


class MCPConfigurationError(RuntimeError):
    pass


@dataclass(frozen=True)
class MCPFeatureConfig:
    enabled: bool = False
    transport: str = "stdio"
    http_url: str | None = None
    test_token: str | None = None
    timeout_seconds: float = 10.0

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None) -> "MCPFeatureConfig":
        env = os.environ if environ is None else environ
        enabled = env.get(MCP_ENABLED_ENV, "false").strip().lower() in {"1", "true", "yes"}
        config = cls(
            enabled=enabled,
            transport=env.get(MCP_TRANSPORT_ENV, "stdio").strip().lower(),
            http_url=env.get(MCP_HTTP_URL_ENV, "").strip() or None,
            test_token=env.get(MCP_TEST_TOKEN_ENV, "").strip() or None,
            timeout_seconds=float(env.get(MCP_TIMEOUT_ENV, "10")),
        )
        if enabled:
            config.validate()
        return config

    def validate(self) -> None:
        if self.transport not in {"stdio", "streamable-http"}:
            raise MCPConfigurationError("MCP 传输仅支持 stdio 或 streamable-http")
        if not 0.1 <= self.timeout_seconds <= 30:
            raise MCPConfigurationError("MCP 客户端超时必须在 0.1～30 秒之间")
        if not self.test_token:
            raise MCPConfigurationError("E2 内置客户端要求显式测试令牌；生产身份委派尚未实现")
        if self.transport == "streamable-http":
            parsed = urlsplit(self.http_url or "")
            loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
                raise MCPConfigurationError("远程 MCP 必须 HTTPS；明文 HTTP 仅允许本机测试")


def build_mcp_sync_client(config: MCPFeatureConfig):
    from core.mcp_tools.client import HttpClientConfig, MCPClient, StdioClientConfig, SyncMCPClient

    if config.transport == "streamable-http":
        transport = HttpClientConfig(config.http_url or "")
    else:
        root = Path(__file__).resolve().parents[2]
        transport = StdioClientConfig(
            command=sys.executable, args=(str(root / "scripts/e2/server.py"),),
            cwd=str(root), env=dict(os.environ),
        )
    return SyncMCPClient(MCPClient(
        transport, test_token=config.test_token, timeout_seconds=config.timeout_seconds,
    ))


def build_mcp_agent_registry(context: AgentContext, original: AgentRegistry, client) -> AgentRegistry:
    """仅替换 Metadata QA 的服务适配器；其余 Agent 保持原实例与业务逻辑。"""
    from core.mcp_tools.metadata_client import MCPMetadataService

    adapted_context = replace(context, metadata_service=MCPMetadataService(client))
    registry = AgentRegistry()
    for agent in original.list_agents():
        registry.register(MetadataQAAgent(adapted_context) if agent.name == "metadata_qa_agent" else agent)
    return registry


__all__ = [
    "MCPConfigurationError", "MCPFeatureConfig", "MCP_ENABLED_ENV",
    "MCP_TRANSPORT_ENV", "MCP_HTTP_URL_ENV", "MCP_TEST_TOKEN_ENV",
    "build_mcp_agent_registry", "build_mcp_sync_client",
]
