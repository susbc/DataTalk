"""RemoteAgentRegistry：仅做远程 Agent 发现，不承载业务调用。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit


class RemoteAgentDiscoveryError(RuntimeError):
    pass


@dataclass(frozen=True)
class RemoteAgentRegistration:
    name: str
    base_url: str
    version: str
    card_path: str = "/.well-known/agent-card.json"

    def __post_init__(self) -> None:
        parsed = urlsplit(self.base_url)
        loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            raise ValueError("远程 Agent 必须 HTTPS；明文 HTTP 仅允许本机测试")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Agent Endpoint 不得包含凭据、查询或片段")
        if not self.name or not self.version or not self.card_path.startswith("/"):
            raise ValueError("Agent 注册信息不完整")


class RemoteAgentRegistry:
    """控制面注册表；没有 send、invoke、proxy 等数据面方法。"""

    def __init__(self, registrations: Mapping[str, RemoteAgentRegistration]):
        self._registrations = dict(registrations)
        if not self._registrations:
            raise ValueError("至少注册一个远程 Agent")

    def get_registration(self, name: str) -> RemoteAgentRegistration:
        try:
            return self._registrations[name]
        except KeyError as exc:
            raise RemoteAgentDiscoveryError(f"远程 Agent 未注册：{name}") from exc

    async def discover(self, name: str, *, httpx_client: Any):
        from a2a.client import A2ACardResolver

        registration = self.get_registration(name)
        try:
            card = await A2ACardResolver(
                httpx_client, registration.base_url,
                agent_card_path=registration.card_path,
            ).get_agent_card()
        except Exception as exc:
            raise RemoteAgentDiscoveryError(
                f"Agent Card 获取失败：{registration.name}（{type(exc).__name__}）"
            ) from exc
        if card.name != registration.name or card.version != registration.version:
            raise RemoteAgentDiscoveryError("Agent Card 名称或版本与注册信息不一致")
        if not card.capabilities.streaming or not card.skills:
            raise RemoteAgentDiscoveryError("Metadata Agent Card 必须声明流式能力和 Skills")
        if not any(i.protocol_binding == "JSONRPC" for i in card.supported_interfaces):
            raise RemoteAgentDiscoveryError("Agent Card 缺少正式 JSON-RPC 接口")
        return card
