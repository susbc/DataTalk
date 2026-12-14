"""DataTalk 多 Agent 统一入口服务。

整合 Router、Orchestrator、ConversationContextManager 与各专业 Agent，
对外提供单一 handle_message() 接口，供 UI / API 调用。
"""
from __future__ import annotations

import uuid
from typing import Any, Dict, Optional

from core.conversation.messages import include_in_memory
from core.live_db import parse_live_target
from core.utils.log_sanitizer import log_safe_exception

from .base import AgentContext
from .orchestrator import Orchestrator, OrchestratorConfig
from .registry import AgentRegistry
from .response import AgentResponse
from .router import RouterAgent, RouterConfig


class DataTalkAgentService:
    """多 Agent 系统统一门面。"""

    def __init__(
        self,
        *,
        router: RouterAgent,
        orchestrator: Orchestrator,
        context_manager: Any = None,
        conversation_store: Any = None,
    ):
        self.router = router
        self.orchestrator = orchestrator
        self.context_manager = context_manager
        self.conversation_store = conversation_store

    def handle_message(
        self,
        *,
        user_query: str,
        conversation_id: str,
        session_id: Optional[str] = None,
        conversation_context: str = "",
        message_id: Optional[str] = None,
        target_database_id: str | int | None = None,
        target_dialect: str | None = None,
        before_message_id: int | None = None,
        defer_context_update: bool = False,
    ) -> AgentResponse:
        """处理一条用户消息：路由 → 调度 → 上下文更新。"""
        message_id = message_id or uuid.uuid4().hex
        # 重试不能继承本轮已修改过的 SQL；消息窗口和结构化任务使用相同的时间边界。
        context_snapshot = (
            self._context_before(conversation_id, before_message_id, target_database_id)
            if before_message_id is not None else self._load_context(conversation_id)
        )
        target_task_reset = {}
        live_target = None
        if target_database_id is not None:
            live_target = parse_live_target(target_database_id)
            if isinstance(target_database_id, str) and target_database_id.startswith("live:"):
                manager = self.orchestrator.context.live_manager
                if not live_target or not manager or not manager.is_legacy_target_configured(target_database_id):
                    return AgentResponse.error_response(
                        conversation_id=conversation_id, message_id=message_id,
                        intent="clarify", agent="router",
                        error="所选活体数据库不可用，请检查连接配置或重新选择数据库。",
                    )
                target_dialect = live_target[0]

            task = context_snapshot.get("current_task") or {}
            previous_database_id = task.get("database_connection_id")
            if previous_database_id is None or str(previous_database_id) != str(target_database_id):
                target_task_reset = {
                    "intent": None, "agent": None, "sql": None, "requirement": None,
                    "database_connection_id": target_database_id, "dialect": target_dialect,
                    "database_name": None, "tables": [], "columns": [], "pending_parameters": {},
                    "last_metadata_object": None, "last_execution_result": None, "last_route": None,
                }
                task = target_task_reset
            context_snapshot = {
                **context_snapshot,
                "target_database_id": target_database_id,
                "target_dialect": target_dialect,
                "current_task": task,
                "recent_tables": task.get("tables") or [],
                "recent_columns": task.get("columns") or [],
                "has_recent_sql": bool(task.get("sql")),
            }
        recent_messages = self._load_recent_messages(
            conversation_id, target_database_id=target_database_id, before_id=before_message_id,
        )
        if target_database_id is not None and (live_target or target_task_reset or not conversation_context):
            # Unscoped memory may include SQL and factual summaries from the previous database.
            conversation_context = recent_messages

        try:
            route = self.router.route(
                user_query=user_query,
                context_snapshot=context_snapshot,
                recent_messages=recent_messages,
            )
        except Exception as exc:
            log_safe_exception("router", exc)
            return AgentResponse.error_response(
                conversation_id=conversation_id,
                message_id=message_id,
                intent="clarify",
                agent="router",
                error=f"意图识别失败：{type(exc).__name__}",
                content="我暂时无法理解你的需求，请换个方式描述。",
            )

        response = self.orchestrator.execute(
            route,
            user_query=user_query,
            conversation_id=conversation_id,
            context_snapshot=context_snapshot,
            message_id=message_id,
            session_id=session_id,
            conversation_context=conversation_context,
        )

        # 持久化上下文（失败不影响主链路）
        if target_task_reset:
            response.context_update["task"] = {
                **target_task_reset, **(response.context_update.get("task") or {}),
            }
        # 工作台在确认问答已入库后提交上下文。
        if not defer_context_update:
            self.save_response_context(
                conversation_id, response, expected_version=context_snapshot.get("version")
            )

        return response

    def _context_before(
        self, conversation_id: str, before_id: int, target_database_id: str | int | None,
    ) -> Dict[str, Any]:
        """从原问题前的同库回复恢复任务，不重复持久化 SQL 或整份提示词。"""
        if self.conversation_store is None or target_database_id is None:
            return {}
        cursor = before_id
        while messages := self.conversation_store.get_messages(
            conversation_id, limit=20, before_id=cursor,
        ):
            for msg in reversed(messages):
                meta = msg.get("meta") or {}
                source = meta.get("database_connection_id", meta.get("db_target"))
                if source is None or str(source) != str(target_database_id):
                    return {}
                if msg.get("role") != "assistant" or not include_in_memory(msg):
                    continue
                if msg.get("sql") and not meta.get("history_preview"):
                    return {
                        "conversation_id": conversation_id,
                        "current_task": {
                            "database_connection_id": source, "dialect": meta.get("dialect"),
                            "intent": meta.get("intent"), "agent": meta.get("agent"),
                            "sql": msg["sql"], "requirement": meta.get("user_query"),
                            "tables": meta.get("task_tables") or [],
                        },
                    }
            cursor = messages[0]["id"]
        return {}

    def _load_context(self, conversation_id: str) -> Dict[str, Any]:
        if self.context_manager is None:
            return {}
        try:
            return self.context_manager.get_prompt_context(conversation_id)
        except Exception as exc:
            log_safe_exception("conversation_context_load", exc, level="warning")
            return {}

    def _load_recent_messages(
        self, conversation_id: str, limit: int = 10, *, target_database_id: str | int | None = None,
        before_id: int | None = None,
    ) -> str:
        if self.conversation_store is None:
            return ""
        try:
            options = {"before_id": before_id} if before_id is not None else {}
            messages = self.conversation_store.get_messages(conversation_id, limit=limit, **options)
            lines = []
            for msg in messages[-limit:]:
                if not include_in_memory(msg):
                    continue
                if target_database_id is not None:
                    meta = msg.get("meta") or {}
                    origin = meta.get("database_connection_id", meta.get("db_target"))
                    if origin is None or str(origin) != str(target_database_id):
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
            log_safe_exception("conversation_recent_messages", exc, level="warning")
            return ""

    def save_response_context(
        self, conversation_id: str, response: AgentResponse, *,
        expected_reply_id: int | None = None, expected_version: int | None = None,
    ) -> None:
        if self.context_manager is None:
            return
        try:
            self.context_manager.apply_response(
                conversation_id, response, expected_version=expected_version,
                expected_reply_id=expected_reply_id,
            )
        except Exception as exc:
            # 版本冲突等异常仅记录日志，不影响用户响应
            log_safe_exception("conversation_context_save", exc, level="warning")


def build_default_agent_service(
    context: AgentContext,
    *,
    router_config: Optional[RouterConfig] = None,
    orchestrator_config: Optional[OrchestratorConfig] = None,
) -> DataTalkAgentService:
    """按默认配置装配多 Agent 服务（便于 ApplicationContext 调用）。"""
    from .dialect_converter import DialectConversionAgent
    from .fallback import FallbackAgent
    from .metadata_qa import MetadataQAAgent
    from .sql_generation import SQLGenerationAgent
    from .sql_optimizer import SQLOptimizationAgent

    registry = AgentRegistry()
    registry.register(MetadataQAAgent(context))
    registry.register(SQLGenerationAgent(context))
    registry.register(SQLOptimizationAgent(context))
    registry.register(DialectConversionAgent(context))
    registry.register(FallbackAgent(context))

    router = RouterAgent(llm=context.llm, config=router_config)
    orchestrator = Orchestrator(
        registry=registry,
        context=context,
        config=orchestrator_config,
    )
    return DataTalkAgentService(
        router=router,
        orchestrator=orchestrator,
        context_manager=context.context_manager,
        conversation_store=context.conversation_store,
    )
