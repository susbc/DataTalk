"""E1.1 最小 Router → Agent → Response LangGraph 闭环。"""
from __future__ import annotations

import time
from typing import Any

from langgraph.graph import END, START, StateGraph

from core.agents.base import AgentInput
from core.agents.registry import AgentRegistry
from core.agents.response import AgentResponse
from core.agents.router import RouteResult, RouterAgent

from .state import DataTalkWorkflowState, build_initial_state


def _error_response(state: DataTalkWorkflowState, message: str, *, agent: str = "router") -> dict[str, Any]:
    route = state.get("route") or {}
    return AgentResponse.error_response(
        conversation_id=state["conversation_id"],
        message_id=state["message_id"],
        intent=route.get("intent") or "clarify",
        agent=route.get("agent") or agent,
        error=message,
        content="任务执行暂时不可用，请稍后重试。" if agent != "router" else "我暂时无法理解你的需求，请换个方式描述。",
        diagnostics={"route": route} if route else {},
    ).to_dict()


def build_minimal_workflow(
    *,
    router: RouterAgent,
    registry: AgentRegistry,
    checkpointer: Any,
):
    """构建最小真实 StateGraph；现有 Router 和 Agent 实例原样复用。"""

    def route_node(state: DataTalkWorkflowState) -> dict[str, Any]:
        try:
            route = router.route(
                user_query=state["user_query"],
                context_snapshot=state.get("context_snapshot") or {},
                recent_messages=state.get("recent_messages") or "",
            )
            return {"route": route.to_dict(), "workflow_status": "routing_completed"}
        except Exception as exc:
            return {
                "response": _error_response(state, f"意图识别失败：{type(exc).__name__}"),
                "workflow_status": "failed",
                "error": {"code": "ROUTER_ERROR", "type": type(exc).__name__},
            }

    def route_edge(state: DataTalkWorkflowState) -> str:
        route = state.get("route") or {}
        if state.get("response") is not None:
            return "response"
        if route.get("intent") == "clarify" or route.get("need_clarification"):
            return "response"
        return "agent"

    def agent_node(state: DataTalkWorkflowState) -> dict[str, Any]:
        route = RouteResult(**dict(state["route"]))
        agent = registry.get(route.agent) or registry.get_by_intent(route.intent)
        if agent is None:
            return {
                "response": _error_response(
                    state,
                    f"未找到可处理意图 {route.intent} 的 Agent（{route.agent}）",
                    agent=route.agent,
                ),
                "workflow_status": "failed",
                "agent_calls": 1,
            }
        parameters = dict(route.parameters)
        parameters["action"] = route.action
        agent_input = AgentInput(
            user_query=state["user_query"],
            conversation_id=state["conversation_id"],
            message_id=state["message_id"],
            intent=route.intent,
            parameters=parameters,
            context=dict(state.get("context_snapshot") or {}),
            context_reference=route.context_reference,
            upstream_artifacts=list(state.get("upstream_artifacts") or []),
        )
        started = time.perf_counter()
        try:
            response = agent.execute(agent_input)
            response.diagnostics.update({
                "route": route.to_dict(),
                "agent_calls": 1,
                "agent_latency_ms": int((time.perf_counter() - started) * 1000),
                "workflow_engine": "langgraph",
                "thread_id": state["thread_id"],
                "run_id": state["run_id"],
            })
            return {
                "response": response.to_dict(),
                "workflow_status": response.status.value,
                "agent_calls": 1,
            }
        except Exception as exc:
            return {
                "response": _error_response(
                    state,
                    f"任务执行失败：{type(exc).__name__}",
                    agent=route.agent,
                ),
                "workflow_status": "failed",
                "agent_calls": 1,
                "error": {"code": "AGENT_ERROR", "type": type(exc).__name__},
            }

    def response_node(state: DataTalkWorkflowState) -> dict[str, Any]:
        if state.get("response") is not None:
            return {"response": state["response"]}
        route = RouteResult(**dict(state["route"]))
        response = AgentResponse.clarify_response(
            conversation_id=state["conversation_id"],
            message_id=state["message_id"],
            question=route.clarification_question or "请补充说明你的需求。",
            intent="clarify",
            agent="router",
            context_update={"task": {"last_route": route.to_dict()}},
        )
        response.diagnostics.update({
            "route": route.to_dict(),
            "agent_calls": 0,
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
    builder.add_edge("agent", "response")
    builder.add_edge("response", END)
    return builder.compile(checkpointer=checkpointer)


class MinimalWorkflowRunner:
    """E1.1 验证入口；不负责创建线程或业务状态，授权适配在 E1.3 加入。"""

    def __init__(self, *, router: RouterAgent, registry: AgentRegistry, checkpointer: Any):
        self.checkpointer = checkpointer
        self.graph = build_minimal_workflow(
            router=router, registry=registry, checkpointer=checkpointer
        )

    def invoke(self, state: DataTalkWorkflowState) -> AgentResponse:
        config = {
            "configurable": {
                "thread_id": state["thread_id"],
                "checkpoint_ns": "",
                "run_id": state["run_id"],
                "tenant_id": state["tenant_id"],
            },
            "recursion_limit": 8,
        }
        result = self.graph.invoke(state, config)
        return AgentResponse.from_dict(result["response"])


__all__ = [
    "DataTalkWorkflowState",
    "MinimalWorkflowRunner",
    "build_initial_state",
    "build_minimal_workflow",
]
