"""LangGraph 内部 Metadata Node 到远程 A2A Agent 的适配器。"""
from __future__ import annotations

from core.agents.base import BaseAgent
from core.agents.metadata_qa import MetadataQAAgent
from core.agents.response import AgentResponse


class RemoteMetadataQAAgent(BaseAgent):
    name = "metadata_qa_agent"
    supported_intents = ("metadata_qa",)

    def __init__(self, context, client, *, fallback_enabled: bool = False):
        super().__init__(context)
        self.client = client
        self.fallback_enabled = fallback_enabled

    def execute(self, agent_input) -> AgentResponse:
        workflow = agent_input.context.get("_workflow") or {}
        run_id = workflow.get("run_id") or agent_input.message_id
        try:
            return self.client.execute(agent_input, run_id=run_id)
        except Exception as exc:
            if not self.fallback_enabled:
                return self._error(
                    agent_input, "A2A_REMOTE_METADATA_UNAVAILABLE",
                    content="远程元数据服务暂时不可用；未自动切换执行路径。",
                    diagnostics={"a2a_error_type": type(exc).__name__, "fallback_used": False},
                )
            # 只有显式配置才回退；结果必须带审计标记，禁止静默降级。
            response = MetadataQAAgent(self.context).execute(agent_input)
            response.diagnostics = dict(response.diagnostics)
            response.diagnostics["a2a_fallback"] = {
                "used": True, "remote_error_type": type(exc).__name__,
                "reason": "explicit_fallback_enabled",
            }
            return response
