"""Agent 注册表：统一管理专业 Agent 实例。"""
from __future__ import annotations

from typing import Dict, Iterable, List, Optional

from .base import BaseAgent


class AgentRegistry:
    """按名称与意图索引 Agent，避免硬编码分发逻辑。"""

    def __init__(self) -> None:
        self._agents: Dict[str, BaseAgent] = {}
        self._intent_index: Dict[str, str] = {}

    def register(self, agent: BaseAgent, *, replace: bool = False) -> None:
        if agent.name in self._agents and not replace:
            raise ValueError(f"Agent 已注册：{agent.name}")
        self._agents[agent.name] = agent
        for intent in agent.supported_intents:
            existing = self._intent_index.get(intent)
            if existing and existing != agent.name and not replace:
                raise ValueError(
                    f"意图 {intent} 已被 {existing} 占用，无法注册给 {agent.name}"
                )
            self._intent_index[intent] = agent.name

    def get(self, name: str) -> Optional[BaseAgent]:
        return self._agents.get(name)

    def get_by_intent(self, intent: str) -> Optional[BaseAgent]:
        name = self._intent_index.get(intent)
        return self._agents.get(name) if name else None

    def list_agents(self) -> List[BaseAgent]:
        return list(self._agents.values())

    def list_intents(self) -> Iterable[str]:
        return self._intent_index.keys()

    def clear(self) -> None:
        self._agents.clear()
        self._intent_index.clear()
