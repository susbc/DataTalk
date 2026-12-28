"""DataTalk 多 Agent 统一入口服务。

整合 Router、Orchestrator、ConversationContextManager 与各专业 Agent，
对外提供单一 handle_message() 接口，供 UI / API 调用。
"""
from __future__ import annotations

import uuid
from collections.abc import Mapping
from contextlib import nullcontext
from typing import Any, Dict, Optional

from core.conversation.context_manager import TaskState
from core.conversation.messages import current_topic, include_in_memory
from core.database_id import same_database_id
from core.live_db import LiveDbError, parse_live_target
from core.utils.deadline import deadline_after
from core.utils.log_sanitizer import log_safe_exception

from .base import AgentContext
from .orchestrator import Orchestrator, OrchestratorConfig
from .registry import AgentRegistry
from .response import AgentResponse
from .router import RouterAgent, RouterConfig
from .turn_context import complete_question, finish_turn, start_topic


class _TargetChanged(Exception):
    """会话绑定已失效，不能把本轮问题或答复写入会话。"""


_TARGET_CHANGED = "会话或目标数据库已更改，请核对后重新提问。"
_LIVE_CHANGED = "活体数据库连接已更改，请新建会话。"
_LIVE_UNAVAILABLE = "所选活体数据库不可用，请检查连接配置或重新选择数据库。"


def _matches_target(meta: dict, target: str | int, revision: str | None) -> bool:
    """用户问题、助手回复和重试时恢复的 SQL 使用相同的来源判断。"""
    source = meta.get("database_connection_id", meta.get("db_target"))
    return (
        same_database_id(source, target)
        and (meta.get("db_target") is None or same_database_id(meta["db_target"], target))
        and meta.get("target_revision") == revision
    )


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

    def _conversation_binding(
        self, conversation_id: str,
    ) -> tuple[str | int, str | None, float | None] | None:
        """读取工作台会话的持久化绑定。独立调用方可以没有会话存储或记录。"""
        getter = getattr(self.conversation_store, "get_conversation", None)
        try:
            row = getter(conversation_id) if callable(getter) else None
        except Exception as exc:
            log_safe_exception("conversation_binding", exc, level="warning")
            raise _TargetChanged("暂时无法核对会话的目标数据库，请稍后重试。") from exc
        if not isinstance(row, Mapping):
            if getattr(self.context_manager, "requires_conversation", False) is True:
                raise _TargetChanged(_TARGET_CHANGED)
            return None
        target = row.get("database_id")
        if (row.get("database_id_ambiguous") or type(target) not in (int, str)
                or (isinstance(target, str) and not target.strip())):
            raise _TargetChanged("会话尚未绑定有效的数据库，请先选择目标。")
        revision = row.get("target_revision")
        if parse_live_target(target) and (not isinstance(revision, str) or not revision.strip()):
            if row.get("message_count"):
                raise _TargetChanged("无法核对原活体连接版本，请新建会话。")
            raise _TargetChanged("请先重新选择活体数据库。")
        return target, revision, row.get("updated_at")

    def handle_message(
        self,
        *,
        user_query: str,
        conversation_id: str,
        session_id: Optional[str] = None,
        conversation_context: str = "",
        message_id: Optional[str] = None,
        target_database_id: str | int | None = None,
        target_revision: str | None = None,
        target_dialect: str | None = None,
        before_message_id: int | None = None,
        defer_context_update: bool = False,
    ) -> AgentResponse:
        """处理一条用户消息：路由 → 调度 → 上下文更新。"""
        message_id = message_id or uuid.uuid4().hex
        try:
            binding = self._conversation_binding(conversation_id)
            if binding is not None:
                bound_id, bound_revision, _ = binding
                if target_database_id is not None and not same_database_id(
                    target_database_id, bound_id
                ):
                    raise _TargetChanged(_TARGET_CHANGED)
                if target_revision is not None and target_revision != bound_revision:
                    raise _TargetChanged(_TARGET_CHANGED)
                target_database_id, target_revision = bound_id, bound_revision

            live_target = parse_live_target(target_database_id)
            manager = None
            pin = nullcontext()
            if isinstance(target_database_id, str) and target_database_id.startswith("live:"):
                manager = getattr(getattr(self.orchestrator, "context", None), "live_manager", None)
                if not live_target or manager is None:
                    raise _TargetChanged(_LIVE_UNAVAILABLE)
                target_dialect = live_target[0]
                if target_revision is not None:
                    if not callable(getattr(manager, "target_revision", None)) or not callable(
                        getattr(manager, "pin_target", None)
                    ):
                        raise _TargetChanged(_LIVE_UNAVAILABLE)
                    if manager.target_revision(target_database_id) != target_revision:
                        raise _TargetChanged(_LIVE_CHANGED)
                    pin = manager.pin_target(target_database_id, target_revision)
                elif not manager.is_legacy_target_configured(target_database_id):
                    raise _TargetChanged(_LIVE_UNAVAILABLE)

            def check_binding() -> None:
                if binding is not None and self._conversation_binding(conversation_id) != binding:
                    raise _TargetChanged(_TARGET_CHANGED)

            with pin, deadline_after(self.orchestrator.config.request_timeout_seconds):
                context_snapshot, target_task_reset, recent_messages = self._prepare_context(
                    conversation_id, before_message_id, target_database_id, target_dialect,
                    target_revision,
                )
                if target_database_id is not None and (
                    live_target or target_task_reset or not conversation_context
                ):
                    conversation_context = recent_messages
                check_binding()
                task = context_snapshot.get("current_task") or {}
                pending = task.get("pending_parameters") or {}
                question = complete_question(pending, user_query) if pending else user_query
                try:
                    route = self.router.route(
                        user_query=question,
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

                # 路由也可能调用模型，等待期间会话可能已被其他窗口删除或更改。
                check_binding()
                if (manager is not None and target_revision is not None
                        and manager.target_revision(target_database_id) != target_revision):
                    raise _TargetChanged(_LIVE_CHANGED)
                if route.diagnostics.get("new_topic") is True:
                    context_snapshot = start_topic(context_snapshot)
                    conversation_context = ""
                response = self.orchestrator.execute(
                    route,
                    user_query=question,
                    conversation_id=conversation_id,
                    context_snapshot=context_snapshot,
                    message_id=message_id,
                    session_id=session_id,
                    conversation_context=conversation_context,
                )

            # pin_target 正常退出才表示连接版本仍一致，之后才能提交任务状态。
            check_binding()
        except (LiveDbError, _TargetChanged) as exc:
            return AgentResponse.error_response(
                conversation_id=conversation_id, message_id=message_id, intent="clarify", agent="router",
                error=str(exc) if isinstance(exc, _TargetChanged) else _LIVE_UNAVAILABLE,
                diagnostics={"target_mismatch": True},
            )

        finish_turn(route, response, question, task)
        if target_task_reset:
            response.context_update["reset_topic"] = True
            response.context_update["task"] = {
                **target_task_reset, **(response.context_update.get("task") or {}),
            }
        # 工作台在确认问答已入库后提交上下文。
        if not defer_context_update:
            self.save_response_context(
                conversation_id, response, expected_version=context_snapshot.get("version")
            )
        return response

    def _prepare_context(
        self, conversation_id: str, before_message_id: int | None,
        target_database_id: str | int | None, target_dialect: str | None, target_revision: str | None,
    ) -> tuple[dict, dict, str]:
        # 重试不能继承本轮已修改过的 SQL；消息窗口和结构化任务使用相同的时间边界。
        context_snapshot = (
            self._context_before(conversation_id, before_message_id, target_database_id, target_revision)
            if before_message_id is not None else self._load_context(conversation_id)
        )
        target_task_reset = {}
        if target_database_id is not None:
            task = context_snapshot.get("current_task") or {}
            previous_database_id = task.get("database_connection_id")
            if not same_database_id(previous_database_id, target_database_id):
                context_snapshot = {**context_snapshot, "recent_message_ids": []}
                target_task_reset = TaskState(
                    database_connection_id=target_database_id, dialect=target_dialect,
                ).to_dict()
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
            target_revision=target_revision,
        )
        return context_snapshot, target_task_reset, recent_messages

    def _context_before(
        self, conversation_id: str, before_id: int, target_database_id: str | int | None,
        target_revision: str | None = None,
    ) -> Dict[str, Any]:
        """从原问题前的同库回复恢复任务，不重复持久化 SQL 或整份提示词。"""
        if self.conversation_store is None or target_database_id is None:
            return {}
        cursor = before_id
        discussion_sql = None
        latest = True
        while messages := self.conversation_store.get_messages(
            conversation_id, limit=20, before_id=cursor,
        ):
            for msg in reversed(messages):
                meta = msg.get("meta") or {}
                if not _matches_target(meta, target_database_id, target_revision):
                    return {}
                if msg.get("role") != "assistant":
                    continue
                diagnostics = meta.get("diagnostics") or {}
                if latest and diagnostics.get("pending_parameters") and include_in_memory(msg):
                    return {"conversation_id": conversation_id, "current_task": {
                        "database_connection_id": target_database_id,
                        "pending_parameters": diagnostics["pending_parameters"],
                    }}
                latest = False
                if not include_in_memory(msg):
                    if diagnostics.get("reset_topic"):
                        return {}
                    continue
                # 仅有报告的调优轮次没有执行卡片。恢复报告中的原查询，
                # 同时继续寻找上一条已核验的 SQL，二者不能相互替代。
                if not discussion_sql and not msg.get("sql") and meta.get("intent") == "sql_optimize":
                    discussion_sql = next((
                        (artifact.get("data") or {}).get("original_sql")
                        for artifact in meta.get("artifacts") or []
                        if artifact.get("type") == "optimization_report"
                    ), None)
                if msg.get("sql") and not meta.get("history_preview"):
                    return {
                        "conversation_id": conversation_id,
                        "current_task": {
                            "database_connection_id": target_database_id, "dialect": meta.get("dialect"),
                            "intent": meta.get("intent"), "agent": meta.get("agent"),
                            "sql": msg["sql"], "requirement": meta.get("user_query"),
                            "discussion_sql": discussion_sql,
                            "tables": meta.get("task_tables") or [],
                        },
                    }
                if diagnostics.get("reset_topic"):
                    return {"conversation_id": conversation_id, "current_task": {
                        "database_connection_id": target_database_id, "discussion_sql": discussion_sql,
                    }}
            cursor = messages[0]["id"]
        if discussion_sql:
            return {"conversation_id": conversation_id, "current_task": {
                "database_connection_id": target_database_id, "discussion_sql": discussion_sql,
                "intent": "sql_optimize",
            }}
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
        before_id: int | None = None, target_revision: str | None = None,
    ) -> str:
        if self.conversation_store is None:
            return ""
        try:
            options = {"before_id": before_id} if before_id is not None else {}
            messages = self.conversation_store.get_messages(conversation_id, limit=limit, **options)
            lines = []
            for msg in current_topic(messages[-limit:]):
                if not include_in_memory(msg):
                    continue
                if target_database_id is not None:
                    meta = msg.get("meta") or {}
                    if not _matches_target(meta, target_database_id, target_revision):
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
