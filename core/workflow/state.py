"""E1 LangGraph 可序列化状态契约。"""
from __future__ import annotations

import uuid
from typing import Any, TypedDict


WORKFLOW_STATE_VERSION = "e1.v1"


class DataTalkWorkflowState(TypedDict, total=False):
    """Checkpoint 中保存的图执行状态，不作为业务权威状态副本。"""

    state_version: str
    tenant_id: str
    thread_id: str
    run_id: str
    task_id: str
    conversation_id: str
    message_id: str
    session_id: str | None
    user_query: str
    conversation_context: str
    context_snapshot: dict[str, Any]
    recent_messages: str
    route: dict[str, Any] | None
    response: dict[str, Any] | None
    current_response: dict[str, Any] | None
    pending_subtasks: list[dict[str, Any]]
    completed_subtasks: list[dict[str, Any]]
    upstream_artifacts: list[dict[str, Any]]
    agent_calls: int
    execution_depth: int
    attempt_no: int
    workflow_status: str
    cancel_requested: bool
    approval_id: str | None
    business_version: int
    latest_checkpoint_id: str | None
    error: dict[str, Any] | None


def build_initial_state(
    *,
    user_query: str,
    conversation_id: str,
    tenant_id: str,
    thread_id: str,
    run_id: str | None = None,
    task_id: str | None = None,
    message_id: str | None = None,
    session_id: str | None = None,
    conversation_context: str = "",
    context_snapshot: dict[str, Any] | None = None,
    recent_messages: str = "",
) -> DataTalkWorkflowState:
    """创建一次图调用的输入；身份调用方必须先验证 tenant 归属。"""
    values = {
        "tenant_id": tenant_id,
        "thread_id": thread_id,
        "conversation_id": conversation_id,
        "user_query": user_query,
    }
    missing = [key for key, value in values.items() if not str(value or "").strip()]
    if missing:
        raise ValueError(f"缺少工作流必填字段：{', '.join(missing)}")
    run_id = run_id or uuid.uuid4().hex
    return DataTalkWorkflowState(
        state_version=WORKFLOW_STATE_VERSION,
        tenant_id=tenant_id,
        thread_id=thread_id,
        run_id=run_id,
        task_id=task_id or f"task-{run_id}",
        conversation_id=conversation_id,
        message_id=message_id or uuid.uuid4().hex,
        session_id=session_id,
        user_query=user_query,
        conversation_context=conversation_context,
        context_snapshot=dict(context_snapshot or {}),
        recent_messages=recent_messages,
        route=None,
        response=None,
        current_response=None,
        pending_subtasks=[],
        completed_subtasks=[],
        upstream_artifacts=[],
        agent_calls=0,
        execution_depth=0,
        attempt_no=1,
        workflow_status="queued",
        cancel_requested=False,
        approval_id=None,
        business_version=0,
        latest_checkpoint_id=None,
        error=None,
    )
