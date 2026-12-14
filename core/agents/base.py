"""Agent 基础接口与上下文对象。"""
from __future__ import annotations

import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .response import AgentResponse


@dataclass
class AgentInput:
    """传递给专业 Agent 的标准输入。"""

    user_query: str
    conversation_id: str
    message_id: str
    intent: str
    parameters: Dict[str, Any] = field(default_factory=dict)
    context: Dict[str, Any] = field(default_factory=dict)
    context_reference: Dict[str, Any] = field(default_factory=dict)
    # 多任务场景：上游任务产物
    upstream_artifacts: List[Dict[str, Any]] = field(default_factory=list)

    def selected_database(self, parameters: Optional[Dict[str, Any]] = None) -> str | int | None:
        """显式选择优先于路由参数与历史任务。数字 0 也是有效的知识库 ID。"""
        params = self.parameters if parameters is None else parameters
        for value in (
            self.context.get("target_database_id"),
            params.get("database_connection"), params.get("database_id"),
            (self.context.get("current_task") or {}).get("database_connection_id"),
            self.context.get("database_connection_id"),
        ):
            if value is not None and value != "":
                return value
        return None


@dataclass
class AgentContext:
    """Agent 执行时依赖的共享组件。

    由 ApplicationContext 装配后注入 Orchestrator，再分发给各 Agent。
    """

    llm: Any = None
    neo4j_client: Any = None
    db_client: Any = None
    conversation_store: Any = None
    sql_generator: Any = None
    knowledge_retriever: Any = None
    live_manager: Any = None
    semantic_registry: Any = None
    correctness_pipeline: Any = None
    metadata_service: Any = None
    context_manager: Any = None
    config: Dict[str, Any] = field(default_factory=dict)


class BaseAgent(ABC):
    """专业 Agent 基类。

    约束：
    - 子类必须实现 execute()，返回 AgentResponse。
    - 不允许在 Agent 内部直接操作 Streamlit UI。
    - 不允许在 Agent 之间无限递归调用；跨 Agent 协作必须通过 Orchestrator。
    """

    name: str = "base_agent"
    supported_intents: tuple[str, ...] = ()

    def __init__(self, context: AgentContext):
        self.context = context

    @abstractmethod
    def execute(self, agent_input: AgentInput) -> AgentResponse:
        """执行任务并返回统一响应。"""

    def supports(self, intent: str) -> bool:
        return intent in self.supported_intents

    def _make_message_id(self) -> str:
        return uuid.uuid4().hex

    def _now(self) -> float:
        return time.time()

    def _error(
        self,
        agent_input: AgentInput,
        message: str,
        *,
        content: str = "",
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> AgentResponse:
        return AgentResponse.error_response(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            error=message,
            content=content,
            diagnostics=diagnostics,
        )
