"""E1 LangGraph AgentService 适配入口。"""
from __future__ import annotations

import hashlib
import uuid
from contextlib import nullcontext
from typing import Any

from loguru import logger

from core.agents.orchestrator import OrchestratorConfig
from core.agents.registry import AgentRegistry
from core.agents.response import AgentResponse
from core.agents.router import RouterAgent
from core.conversation.messages import current_topic, include_in_memory

from .graph import DataTalkWorkflowRunner
from .state import build_initial_state


class LangGraphAgentService:
    """与 DataTalkAgentService 对齐的门面；E1.3 由授权工厂装配。

    tenant_id 必须来自服务端已验证身份上下文，不能从 UI 请求体自由覆盖。
    """

    def __init__(
        self,
        *,
        router: RouterAgent,
        registry: AgentRegistry,
        checkpointer: Any,
        context_manager: Any = None,
        conversation_store: Any = None,
        limits: OrchestratorConfig | None = None,
        thread_store: Any = None,
    ):
        self.router = router
        self.registry = registry
        self.context_manager = context_manager
        self.conversation_store = conversation_store
        self.thread_store = thread_store
        self.runner = DataTalkWorkflowRunner(
            router=router, registry=registry, checkpointer=checkpointer, limits=limits
        )

    def handle_message(
        self,
        *,
        user_query: str,
        conversation_id: str,
        session_id: str | None = None,
        conversation_context: str = "",
        message_id: str | None = None,
        tenant_id: str | None = None,
        thread_id: str | None = None,
        run_id: str | None = None,
    ) -> AgentResponse:
        if not tenant_id or not str(tenant_id).strip():
            raise ValueError("LangGraph 工作流需要服务端已验证的 tenant_id")
        message_id = message_id or uuid.uuid4().hex
        run_id = run_id or uuid.uuid4().hex
        thread_id = thread_id or self.derive_thread_id(tenant_id, conversation_id)
        if self.thread_store is not None:
            self.thread_store.ensure_thread(
                tenant_id=tenant_id, conversation_id=conversation_id, thread_id=thread_id
            )
        context_snapshot = self._load_context(conversation_id)
        context_snapshot["session_id"] = session_id
        context_snapshot["conversation_context"] = conversation_context
        state = build_initial_state(
            user_query=user_query,
            conversation_id=conversation_id,
            tenant_id=tenant_id,
            thread_id=thread_id,
            run_id=run_id,
            message_id=message_id,
            session_id=session_id,
            conversation_context=conversation_context,
            context_snapshot=context_snapshot,
            recent_messages=self._load_recent_messages(conversation_id),
        )
        bind = getattr(self.runner.checkpointer, "bind_identity", None)
        identity_context = (
            bind(tenant_id=tenant_id, conversation_id=conversation_id)
            if callable(bind) else nullcontext()
        )
        with identity_context:
            response = self.runner.invoke(state)
        self._save_context_safe(conversation_id, response)
        return response

    @staticmethod
    def derive_thread_id(tenant_id: str, conversation_id: str) -> str:
        digest = hashlib.sha256(f"{tenant_id}\0{conversation_id}".encode("utf-8")).hexdigest()
        return f"wf-{digest[:32]}"

    def _load_context(self, conversation_id: str) -> dict[str, Any]:
        if self.context_manager is None:
            return {}
        try:
            return self.context_manager.get_prompt_context(conversation_id)
        except Exception as exc:
            logger.warning(f"加载对话上下文失败：{exc}")
            return {}

    def _load_recent_messages(self, conversation_id: str, limit: int = 10) -> str:
        if self.conversation_store is None:
            return ""
        try:
            messages = self.conversation_store.get_messages(conversation_id, limit=limit)
            lines = []
            for msg in current_topic(messages[-limit:]):
                if not include_in_memory(msg):
                    continue
                role = "用户" if msg.get("role") == "user" else "助手"
                content = (msg.get("content") or "").strip()
                sql = (msg.get("sql") or "").strip()
                if role == "助手" and sql:
                    content = f"{content}\nSQL: {sql[:300]}"
                if content:
                    lines.append(f"{role}：{content}")
            return "\n".join(lines)
        except Exception as exc:
            logger.warning(f"加载最近对话失败：{exc}")
            return ""

    def _save_context_safe(self, conversation_id: str, response: AgentResponse) -> None:
        if self.context_manager is None:
            return
        try:
            self.context_manager.apply_response(conversation_id, response)
        except Exception as exc:
            logger.warning(f"保存对话上下文失败：{type(exc).__name__}: {exc}")


__all__ = ["LangGraphAgentService"]
