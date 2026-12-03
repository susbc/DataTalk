"""E3 A2A Feature Flag 与现有本地 AgentRegistry 适配。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

from core.agents.base import AgentContext
from core.agents.registry import AgentRegistry

A2A_ENABLED_ENV = "DATATALK_A2A_ENABLED"
A2A_AGENT_URL_ENV = "DATATALK_A2A_METADATA_URL"
A2A_TIMEOUT_ENV = "DATATALK_A2A_TIMEOUT_SECONDS"
A2A_FALLBACK_ENV = "DATATALK_A2A_LOCAL_FALLBACK"


class A2AConfigurationError(RuntimeError):
    pass


@dataclass(frozen=True)
class A2AFeatureConfig:
    enabled: bool = False
    agent_url: str | None = None
    timeout_seconds: float = 10.0
    fallback_enabled: bool = False

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None):
        env = os.environ if environ is None else environ
        config = cls(
            enabled=env.get(A2A_ENABLED_ENV, "false").strip().lower() in {"1", "true", "yes"},
            agent_url=env.get(A2A_AGENT_URL_ENV, "").strip() or None,
            timeout_seconds=float(env.get(A2A_TIMEOUT_ENV, "10")),
            fallback_enabled=env.get(A2A_FALLBACK_ENV, "false").strip().lower() in {"1", "true", "yes"},
        )
        if config.enabled:
            config.validate()
        return config

    def validate(self):
        if not self.agent_url:
            raise A2AConfigurationError(f"A2A 显式启用时必须配置 {A2A_AGENT_URL_ENV}")
        if not 0.1 <= self.timeout_seconds <= 60:
            raise A2AConfigurationError("A2A 超时必须在 0.1～60 秒之间")


def build_a2a_sync_client(config: A2AFeatureConfig, token_provider):
    from core.a2a_agents.client import AsyncMetadataA2AClient, SyncMetadataA2AClient
    from core.a2a_agents.registry import RemoteAgentRegistration, RemoteAgentRegistry
    from core.a2a_agents.server import AGENT_VERSION

    registry = RemoteAgentRegistry({
        "metadata_qa_agent": RemoteAgentRegistration(
            "metadata_qa_agent", config.agent_url or "", AGENT_VERSION,
        )
    })
    return SyncMetadataA2AClient(AsyncMetadataA2AClient(
        registry, token_provider, timeout_seconds=config.timeout_seconds,
        recovery_timeout_seconds=max(config.timeout_seconds, 15.0),
    ))


def build_a2a_agent_registry(context: AgentContext, original: AgentRegistry, client, *, fallback_enabled=False):
    from core.a2a_agents.remote_agent import RemoteMetadataQAAgent

    registry = AgentRegistry()
    for agent in original.list_agents():
        registry.register(
            RemoteMetadataQAAgent(context, client, fallback_enabled=fallback_enabled)
            if agent.name == "metadata_qa_agent" else agent
        )
    return registry


__all__ = [
    "A2AConfigurationError", "A2AFeatureConfig", "A2A_ENABLED_ENV",
    "A2A_AGENT_URL_ENV", "A2A_TIMEOUT_ENV", "A2A_FALLBACK_ENV",
    "build_a2a_agent_registry", "build_a2a_sync_client",
]
