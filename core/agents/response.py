"""统一 Agent 响应协议。

所有专业 Agent 必须返回 AgentResponse，前端根据 artifacts.type 分发渲染。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class AgentStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    WAITING_FOR_INPUT = "waiting_for_input"
    FAILED = "failed"


@dataclass
class Artifact:
    """结构化产物，用于前端差异化渲染。"""

    type: str
    data: Dict[str, Any] = field(default_factory=dict)

    # 常见类型常量，避免硬编码字符串分散
    SQL = "sql"
    TABLE_SCHEMA = "table_schema"
    TABLE_LIST = "table_list"
    COLUMN_LIST = "column_list"
    LINEAGE_GRAPH = "lineage_graph"
    RELATION_LIST = "relation_list"
    GRAPH_STATS = "graph_stats"
    OPTIMIZATION_REPORT = "optimization_report"
    DIALECT_CONVERSION = "dialect_conversion"
    EXECUTION_PLAN = "execution_plan"
    CLARIFICATION = "clarification"


@dataclass
class AgentResponse:
    """多 Agent 统一响应协议。"""

    conversation_id: str
    message_id: str
    intent: str
    agent: str
    status: AgentStatus
    content: str = ""
    data: Dict[str, Any] = field(default_factory=dict)
    artifacts: List[Artifact] = field(default_factory=list)
    suggestions: List[str] = field(default_factory=list)
    context_update: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    # 扩展字段：路由诊断、来源标注等
    diagnostics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "message_id": self.message_id,
            "intent": self.intent,
            "agent": self.agent,
            "status": self.status.value,
            "content": self.content,
            "data": self.data,
            "artifacts": [
                {"type": a.type, "data": a.data} for a in self.artifacts
            ],
            "suggestions": self.suggestions,
            "context_update": self.context_update,
            "error": self.error,
            "diagnostics": self.diagnostics,
        }

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "AgentResponse":
        return cls(
            conversation_id=payload["conversation_id"],
            message_id=payload["message_id"],
            intent=payload["intent"],
            agent=payload["agent"],
            status=AgentStatus(payload["status"]),
            content=payload.get("content", ""),
            data=payload.get("data") or {},
            artifacts=[
                Artifact(type=a["type"], data=a.get("data") or {})
                for a in payload.get("artifacts") or []
            ],
            suggestions=payload.get("suggestions") or [],
            context_update=payload.get("context_update") or {},
            error=payload.get("error"),
            diagnostics=payload.get("diagnostics") or {},
        )

    @classmethod
    def error_response(
        cls,
        *,
        conversation_id: str,
        message_id: str,
        intent: str,
        agent: str,
        error: str,
        content: str = "",
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> "AgentResponse":
        return cls(
            conversation_id=conversation_id,
            message_id=message_id,
            intent=intent,
            agent=agent,
            status=AgentStatus.FAILED,
            content=content or error,
            error=error,
            diagnostics=diagnostics or {},
        )

    @classmethod
    def clarify_response(
        cls,
        *,
        conversation_id: str,
        message_id: str,
        question: str,
        intent: str = "clarify",
        agent: str = "router",
        context_update: Optional[Dict[str, Any]] = None,
    ) -> "AgentResponse":
        return cls(
            conversation_id=conversation_id,
            message_id=message_id,
            intent=intent,
            agent=agent,
            status=AgentStatus.WAITING_FOR_INPUT,
            content=question,
            artifacts=[Artifact(type=Artifact.CLARIFICATION, data={"question": question})],
            context_update=context_update or {},
        )
