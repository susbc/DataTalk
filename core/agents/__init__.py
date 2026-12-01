"""DataTalk 多 Agent 架构。"""

from .response import AgentResponse, Artifact, AgentStatus
from .base import BaseAgent, AgentContext, AgentInput
from .registry import AgentRegistry
from .router import RouterAgent, RouterConfig, RouteResult
from .orchestrator import Orchestrator, OrchestratorConfig
from .service import DataTalkAgentService, build_default_agent_service
from .sql_optimizer import SQLOptimizationAgent
from .dialect_converter import DialectConversionAgent
from .dialect_registry import DialectCapabilityRegistry, DialectCapability

__all__ = [
    "AgentResponse",
    "Artifact",
    "AgentStatus",
    "BaseAgent",
    "AgentContext",
    "AgentInput",
    "AgentRegistry",
    "RouterAgent",
    "RouterConfig",
    "RouteResult",
    "Orchestrator",
    "OrchestratorConfig",
    "DataTalkAgentService",
    "build_default_agent_service",
    "SQLOptimizationAgent",
    "DialectConversionAgent",
    "DialectCapabilityRegistry",
    "DialectCapability",
]
