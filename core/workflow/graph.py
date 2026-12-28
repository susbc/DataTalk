"""E1 正式 DataTalk StateGraph：条件路由与现有 Agent 节点适配。"""
from __future__ import annotations

import time
from copy import deepcopy
from typing import Any

from langgraph.graph import END, START, StateGraph

from core.agents.base import AgentInput
from core.agents.orchestrator import OrchestratorConfig
from core.agents.registry import AgentRegistry
from core.agents.response import AgentResponse, AgentStatus
from core.agents.router import RouteResult, RouterAgent
from core.agents.turn_context import complete_question, finish_turn, start_topic
from core.utils.deadline import deadline_after, remaining_seconds

from .state import DataTalkWorkflowState, build_initial_state


def _route_error(state: DataTalkWorkflowState, exc: Exception) -> dict[str, Any]:
    return AgentResponse.error_response(
        conversation_id=state["conversation_id"],
        message_id=state["message_id"],
        intent="clarify",
        agent="router",
        error=f"意图识别失败：{type(exc).__name__}",
        content="我暂时无法理解你的需求，请换个方式描述。",
    ).to_dict()


def _execution_error(
    state: DataTalkWorkflowState,
    route: RouteResult,
    message: str,
    *,
    timeout: bool = False,
) -> dict[str, Any]:
    return AgentResponse.error_response(
        conversation_id=state["conversation_id"],
        message_id=state["message_id"],
        intent=route.intent,
        agent=route.agent,
        error=message,
        content="任务执行暂时不可用，请稍后重试。",
        diagnostics={"route": route.to_dict(), **({"timeout": message} if timeout else {})},
    ).to_dict()


def build_datatalk_workflow(
    *,
    router: RouterAgent,
    registry: AgentRegistry,
    checkpointer: Any,
    limits: OrchestratorConfig | None = None,
):
    """构建进程内工作流，不重写任何领域 Agent。"""
    limits = limits or OrchestratorConfig()

    def route_node(state: DataTalkWorkflowState) -> dict[str, Any]:
        try:
            remaining_seconds()
            snapshot = state.get("context_snapshot") or {}
            pending = (snapshot.get("current_task") or {}).get("pending_parameters") or {}
            question = complete_question(pending, state["user_query"]) if pending else state["user_query"]
            route = router.route(
                user_query=question,
                context_snapshot=snapshot,
                recent_messages=state.get("recent_messages") or "",
            )
            remaining_seconds()
            changes = {}
            if route.diagnostics.get("new_topic") is True:
                changes.update(context_snapshot=start_topic(snapshot), recent_messages="", conversation_context="")
            return {
                **changes, "user_query": question,
                "route": route.to_dict(),
                "pending_subtasks": list(route.sub_tasks),
                "completed_subtasks": [],
                "workflow_status": "routing_completed",
            }
        except TimeoutError:
            return {
                "response": _execution_error(
                    state, RouteResult.clarify(""), "任务执行超时，请简化需求或稍后重试。", timeout=True
                ),
                "workflow_status": "failed",
                "error": {"code": "ROUTER_TIMEOUT"},
            }
        except Exception as exc:
            return {
                "response": _route_error(state, exc),
                "workflow_status": "failed",
                "error": {"code": "ROUTER_ERROR", "type": type(exc).__name__},
            }

    def route_edge(state: DataTalkWorkflowState) -> str:
        if state.get("response") is not None:
            return "response"
        route = state.get("route") or {}
        if route.get("intent") == "clarify" or route.get("need_clarification"):
            return "response"
        return "agent"

    def agent_node(state: DataTalkWorkflowState) -> dict[str, Any]:
        route = RouteResult(**dict(state["route"]))
        pending = list(state.get("pending_subtasks") or [])
        subtask = dict(pending[0]) if pending else None
        if subtask is not None:
            route = route.for_subtask(subtask, len(state.get("completed_subtasks") or []))
            if route.intent == "clarify" or route.need_clarification:
                response = AgentResponse.clarify_response(
                    conversation_id=state["conversation_id"],
                    message_id=state["message_id"],
                    question=route.clarification_question or "请补充说明你的需求。",
                )
                return {"response": response.to_dict(), "workflow_status": response.status.value}
        calls = int(state.get("agent_calls") or 0)
        if calls >= limits.max_agent_calls:
            message = f"子任务数量超过单次请求上限（{limits.max_agent_calls}）" if subtask is not None else f"Agent 调用次数超过上限：{limits.max_agent_calls}"
            return {"response": _execution_error(state, route, message), "workflow_status": "failed"}
        agent = registry.get(route.agent) or registry.get_by_intent(route.intent)
        if agent is None:
            # 与 Legacy._execute_single 保持一致：未找到 Agent 时直接返回该错误协议。
            return {
                "response": AgentResponse.error_response(
                    conversation_id=state["conversation_id"], message_id=state["message_id"],
                    intent=route.intent, agent=route.agent,
                    error=f"未找到可处理意图 {route.intent} 的 Agent（{route.agent}）",
                ).to_dict(),
                "workflow_status": "failed",
                "agent_calls": calls + 1,
            }

        parameters = dict(route.parameters)
        parameters["action"] = route.action
        agent_input = AgentInput(
            user_query=(subtask or {}).get("user_query") or state["user_query"],
            conversation_id=state["conversation_id"],
            message_id=state["message_id"],
            intent=route.intent,
            parameters=parameters,
            context={
                **dict(state.get("context_snapshot") or {}),
                "_workflow": {"run_id": state["run_id"], "thread_id": state["thread_id"]},
            },
            context_reference=route.context_reference,
            upstream_artifacts=list(state.get("upstream_artifacts") or []),
        )
        call_started = time.perf_counter()
        try:
            with deadline_after(limits.agent_timeout_seconds):
                remaining_seconds()
                response = agent.execute(agent_input)
                remaining_seconds()
            latency = time.perf_counter() - call_started
        except TimeoutError as exc:
            return {
                "response": _execution_error(state, route, "任务执行超时，请简化需求或稍后重试。", timeout=True),
                "workflow_status": "failed",
                "agent_calls": calls + 1,
                "error": {"code": "AGENT_TIMEOUT", "type": type(exc).__name__},
            }
        except Exception as exc:
            return {
                "response": _execution_error(state, route, f"任务执行失败：{type(exc).__name__}"),
                "workflow_status": "failed",
                "agent_calls": calls + 1,
                "error": {"code": "AGENT_ERROR", "type": type(exc).__name__},
            }

        response.diagnostics["agent_latency_ms"] = int(latency * 1000)
        calls += 1
        if subtask is None:
            return {
                "response": response.to_dict(),
                "workflow_status": response.status.value,
                "agent_calls": calls,
            }

        completed = list(state.get("completed_subtasks") or [])
        if response.status != AgentStatus.COMPLETED:
            response.diagnostics["completed_tasks"] = completed
            return {
                "response": response.to_dict(),
                "workflow_status": response.status.value,
                "agent_calls": calls,
                "completed_subtasks": completed,
            }
        completed.append({
            "index": len(completed),
            "intent": route.intent,
            "agent": response.agent,
            "status": response.status.value,
        })

        artifacts = list(state.get("upstream_artifacts") or [])
        artifacts.extend({"type": a.type, "data": deepcopy(a.data)} for a in response.artifacts)
        context_snapshot = dict(state.get("context_snapshot") or {})
        if response.context_update:
            current_task = dict(context_snapshot.get("current_task") or {})
            task_update = response.context_update.get("task") or {}
            if "sql" in task_update:
                current_task.pop("discussion_sql", None)
            current_task.update(task_update)
            context_snapshot["current_task"] = current_task
        remaining = pending[1:]
        base = {
            "agent_calls": calls,
            "pending_subtasks": remaining,
            "completed_subtasks": completed,
            "upstream_artifacts": artifacts,
            "context_snapshot": context_snapshot,
            "current_response": response.to_dict(),
        }
        if remaining:
            return {**base, "workflow_status": "running"}

        if len(completed) > 1:
            summary = "；".join(
                f"{task['intent']}({task['status']})" for task in completed
            )
            response.content = (
                f"已按顺序完成 {len(completed)} 个子任务：{summary}。\n\n{response.content}"
            )
            response.data["completed_tasks"] = completed
            response.data["all_artifacts"] = artifacts
        return {
            **base,
            "response": response.to_dict(),
            "workflow_status": response.status.value,
        }

    def agent_edge(state: DataTalkWorkflowState) -> str:
        if state.get("response") is not None:
            return "response"
        if state.get("pending_subtasks"):
            return "agent"
        return "response"

    def response_node(state: DataTalkWorkflowState) -> dict[str, Any]:
        response_payload = state.get("response")
        if response_payload is None:
            route = RouteResult(**dict(state["route"]))
            response = AgentResponse.clarify_response(
                conversation_id=state["conversation_id"],
                message_id=state["message_id"],
                question=route.clarification_question or "请补充说明你的需求。",
                intent="clarify",
                agent="router",
                context_update={"task": {"last_route": route.to_dict()}},
            )
        else:
            response = AgentResponse.from_dict(response_payload)
        route_payload = state.get("route") or {}
        if route_payload:
            task = (state.get("context_snapshot") or {}).get("current_task") or {}
            finish_turn(RouteResult(**route_payload), response, state["user_query"], task)
        response.diagnostics.update({
            "route": route_payload,
            "agent_calls": int(state.get("agent_calls") or 0),
            "workflow_engine": "langgraph",
            "thread_id": state["thread_id"],
            "run_id": state["run_id"],
        })
        return {"response": response.to_dict(), "workflow_status": response.status.value}

    builder = StateGraph(DataTalkWorkflowState)
    builder.add_node("router", route_node)
    builder.add_node("agent", agent_node)
    builder.add_node("response", response_node)
    builder.add_edge(START, "router")
    builder.add_conditional_edges("router", route_edge, {"agent": "agent", "response": "response"})
    builder.add_conditional_edges("agent", agent_edge, {"agent": "agent", "response": "response"})
    builder.add_edge("response", END)
    return builder.compile(checkpointer=checkpointer)


class DataTalkWorkflowRunner:
    """同步工作流执行器，配置与 Legacy 入口保持相同响应协议。"""

    def __init__(
        self,
        *,
        router: RouterAgent,
        registry: AgentRegistry,
        checkpointer: Any,
        limits: OrchestratorConfig | None = None,
    ):
        self.checkpointer = checkpointer
        self.limits = limits or OrchestratorConfig()
        self.graph = build_datatalk_workflow(
            router=router, registry=registry, checkpointer=checkpointer, limits=self.limits
        )

    @staticmethod
    def runnable_config(state: DataTalkWorkflowState) -> dict[str, Any]:
        return {
            "configurable": {
                "thread_id": state["thread_id"],
                "checkpoint_ns": "",
                "run_id": state["run_id"],
                "tenant_id": state["tenant_id"],
                "conversation_id": state["conversation_id"],
            },
            "recursion_limit": 24,
        }

    def invoke(self, state: DataTalkWorkflowState) -> AgentResponse:
        started = time.monotonic()
        with deadline_after(self.limits.request_timeout_seconds):
            result = self.graph.invoke(state, self.runnable_config(state))
        response = AgentResponse.from_dict(result["response"])
        response.diagnostics["orchestrator_latency_ms"] = int((time.monotonic() - started) * 1000)
        return response


__all__ = ["DataTalkWorkflowRunner", "build_datatalk_workflow", "build_initial_state"]
