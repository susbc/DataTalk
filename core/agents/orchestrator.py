"""Agent Orchestrator：任务分发、多任务编排与执行约束。"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from loguru import logger

from .base import AgentContext, AgentInput
from .registry import AgentRegistry
from .response import AgentResponse, AgentStatus
from .router import RouteResult


@dataclass
class OrchestratorConfig:
    """Orchestrator 执行约束配置。"""

    # 单次用户请求允许的最大 Agent 调用次数（含多子任务）
    max_agent_calls: int = 5
    # 最大执行深度：防止 Agent 之间无限递归调用
    max_execution_depth: int = 3
    # 单个 Agent 执行超时（秒）
    agent_timeout_seconds: int = 60
    # 整个请求最大耗时（秒）
    request_timeout_seconds: int = 180
    # 是否允许多子任务并行（当前实现为顺序执行，预留开关）
    allow_parallel_subtasks: bool = False


class Orchestrator:
    """多 Agent 调度器。

    安全约束：
    - 限制单次请求的 Agent 调用次数。
    - 限制执行深度，禁止无限递归。
    - 每个 Agent 调用记录耗时，超时时抛出异常（由外层降级）。
    - 多任务按依赖顺序执行，上游产物注入下游输入。
    """

    def __init__(
        self,
        registry: AgentRegistry,
        context: AgentContext,
        config: Optional[OrchestratorConfig] = None,
    ):
        self.registry = registry
        self.context = context
        self.config = config or OrchestratorConfig()

    # ==================== 公共入口 ====================

    def execute(
        self,
        route: RouteResult,
        *,
        user_query: str,
        conversation_id: str,
        context_snapshot: Optional[Dict[str, Any]] = None,
        message_id: Optional[str] = None,
        session_id: Optional[str] = None,
        conversation_context: str = "",
    ) -> AgentResponse:
        """根据路由结果执行一个或多个 Agent。"""
        started = time.time()
        message_id = message_id or uuid.uuid4().hex
        context_snapshot = context_snapshot or {}
        context_snapshot.setdefault("session_id", session_id)
        context_snapshot.setdefault("conversation_context", conversation_context)

        # 执行计数与深度跟踪
        execution_state = {
            "calls": 0,
            "depth": 0,
            "started_at": started,
            "message_id": message_id,
        }

        try:
            if route.intent == "clarify" or route.need_clarification:
                return AgentResponse.clarify_response(
                    conversation_id=conversation_id,
                    message_id=message_id,
                    question=route.clarification_question
                    or "请补充说明你的需求。",
                    intent="clarify",
                    agent="router",
                    context_update={
                        "task": {
                            "last_route": route.to_dict(),
                        }
                    },
                )

            if route.sub_tasks:
                response = self._execute_subtasks(
                    route,
                    user_query=user_query,
                    conversation_id=conversation_id,
                    context_snapshot=context_snapshot,
                    execution_state=execution_state,
                )
            else:
                response = self._execute_single(
                    route,
                    user_query=user_query,
                    conversation_id=conversation_id,
                    context_snapshot=context_snapshot,
                    execution_state=execution_state,
                    upstream_artifacts=[],
                )

            # 附加路由诊断
            response.diagnostics.update(
                {
                    "route": route.to_dict(),
                    "agent_calls": execution_state["calls"],
                    "orchestrator_latency_ms": int((time.time() - started) * 1000),
                }
            )
            return response

        except TimeoutError as exc:
            logger.warning(f"Orchestrator 执行超时：{exc}")
            return AgentResponse.error_response(
                conversation_id=conversation_id,
                message_id=message_id,
                intent=route.intent,
                agent=route.agent,
                error="任务执行超时，请简化需求或稍后重试。",
                diagnostics={"route": route.to_dict(), "timeout": str(exc)},
            )
        except Exception as exc:
            logger.exception("Orchestrator 执行失败")
            return AgentResponse.error_response(
                conversation_id=conversation_id,
                message_id=message_id,
                intent=route.intent,
                agent=route.agent,
                error=f"任务执行失败：{type(exc).__name__}",
                content="任务执行暂时不可用，请稍后重试。",
                diagnostics={"route": route.to_dict()},
            )

    # ==================== 单任务执行 ====================

    def _execute_single(
        self,
        route: RouteResult,
        *,
        user_query: str,
        conversation_id: str,
        context_snapshot: Dict[str, Any],
        execution_state: Dict[str, Any],
        upstream_artifacts: List[Dict[str, Any]],
        intent_override: Optional[str] = None,
        agent_override: Optional[str] = None,
        parameters_override: Optional[Dict[str, Any]] = None,
    ) -> AgentResponse:
        self._check_execution_limits(execution_state)

        intent = intent_override or route.intent
        agent_name = agent_override or route.agent
        parameters = dict(route.parameters)
        if parameters_override:
            parameters.update(parameters_override)
        parameters["action"] = route.action
        target_database_id = context_snapshot.get("target_database_id")
        if target_database_id is not None and intent in {"metadata_qa", "sql_generate", "sql_optimize"}:
            parameters["database_connection"] = target_database_id
            parameters["database_id"] = target_database_id
            target_dialect = context_snapshot.get("target_dialect")
            if target_dialect:
                parameters["source_dialect"] = target_dialect
                parameters["dialect"] = target_dialect

        agent = self.registry.get(agent_name) or self.registry.get_by_intent(intent)
        if agent is None:
            return AgentResponse.error_response(
                conversation_id=conversation_id,
                message_id=execution_state["message_id"],
                intent=intent,
                agent=agent_name,
                error=f"未找到可处理意图 {intent} 的 Agent（{agent_name}）",
            )

        agent_input = AgentInput(
            user_query=user_query,
            conversation_id=conversation_id,
            message_id=execution_state["message_id"],
            intent=intent,
            parameters=parameters,
            context=context_snapshot,
            context_reference=route.context_reference,
            upstream_artifacts=upstream_artifacts,
        )

        execution_state["calls"] += 1
        execution_state["depth"] += 1
        call_started = time.time()
        try:
            logger.info(
                f"Orchestrator 分发任务：intent={intent}, agent={agent.name}, "
                f"call={execution_state['calls']}, depth={execution_state['depth']}"
            )
            response = agent.execute(agent_input)
            latency = time.time() - call_started
            if latency > self.config.agent_timeout_seconds:
                # 注意：当前为同步调用，无法强制中断已运行的 Agent；
                # 此处检测并标记超时，外层可据此降级。
                raise TimeoutError(
                    f"Agent {agent.name} 执行耗时 {latency:.1f}s，"
                    f"超过限制 {self.config.agent_timeout_seconds}s"
                )
            response.diagnostics["agent_latency_ms"] = int(latency * 1000)
            return response
        finally:
            execution_state["depth"] -= 1

    # ==================== 多任务执行 ====================

    def _execute_subtasks(
        self,
        route: RouteResult,
        *,
        user_query: str,
        conversation_id: str,
        context_snapshot: Dict[str, Any],
        execution_state: Dict[str, Any],
    ) -> AgentResponse:
        """按依赖顺序执行子任务，并将上游产物注入下游。"""
        upstream_artifacts: List[Dict[str, Any]] = []
        last_response: Optional[AgentResponse] = None
        completed_tasks: List[Dict[str, Any]] = []

        for index, subtask in enumerate(route.sub_tasks):
            if execution_state["calls"] >= self.config.max_agent_calls:
                return AgentResponse.error_response(
                    conversation_id=conversation_id,
                    message_id=execution_state["message_id"],
                    intent=route.intent,
                    agent=route.agent,
                    error=f"子任务数量超过单次请求上限（{self.config.max_agent_calls}）",
                )

            sub_intent = subtask.get("intent") or route.intent
            sub_agent = subtask.get("agent")
            sub_params = subtask.get("parameters") or {}
            sub_action = subtask.get("action") or route.action

            sub_route = RouteResult(
                intent=sub_intent,
                confidence=float(subtask.get("confidence") or route.confidence),
                agent=sub_agent or route.agent,
                action=sub_action,
                parameters=sub_params,
                context_reference=subtask.get("context_reference") or route.context_reference,
                reason=subtask.get("reason") or f"子任务 {index + 1}",
            )

            last_response = self._execute_single(
                sub_route,
                user_query=subtask.get("user_query") or user_query,
                conversation_id=conversation_id,
                context_snapshot=context_snapshot,
                execution_state=execution_state,
                upstream_artifacts=upstream_artifacts,
            )

            completed_tasks.append(
                {
                    "index": index,
                    "intent": sub_intent,
                    "agent": last_response.agent,
                    "status": last_response.status.value,
                }
            )

            if last_response.status == AgentStatus.FAILED:
                last_response.diagnostics["completed_tasks"] = completed_tasks
                return last_response

            # 收集上游产物
            upstream_artifacts.extend(
                [{"type": a.type, "data": a.data} for a in last_response.artifacts]
            )

            # 将当前任务产物更新到上下文快照，供后续子任务继承
            if last_response.context_update:
                task_update = last_response.context_update.get("task") or {}
                current_task = context_snapshot.setdefault("current_task", {})
                current_task.update(task_update)

        # 聚合最终响应：保留最后一个 Agent 的 artifacts，content 做简要汇总
        assert last_response is not None
        if len(completed_tasks) > 1:
            summary = "；".join(
                f"{task['intent']}({task['status']})" for task in completed_tasks
            )
            last_response.content = (
                f"已按顺序完成 {len(completed_tasks)} 个子任务：{summary}。\n\n"
                f"{last_response.content}"
            )
            last_response.data["completed_tasks"] = completed_tasks
            last_response.data["all_artifacts"] = upstream_artifacts
        return last_response

    # ==================== 执行约束 ====================

    def _check_execution_limits(self, execution_state: Dict[str, Any]) -> None:
        if execution_state["calls"] >= self.config.max_agent_calls:
            raise RuntimeError(
                f"Agent 调用次数超过上限：{self.config.max_agent_calls}"
            )
        if execution_state["depth"] >= self.config.max_execution_depth:
            raise RuntimeError(
                f"Agent 执行深度超过上限：{self.config.max_execution_depth}，禁止递归调用"
            )
        elapsed = time.time() - execution_state["started_at"]
        if elapsed > self.config.request_timeout_seconds:
            raise TimeoutError(
                f"请求总耗时 {elapsed:.1f}s 超过限制 {self.config.request_timeout_seconds}s"
            )
