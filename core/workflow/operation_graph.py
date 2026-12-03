"""E1 可审批、可取消、可恢复的通用外部副作用工作流。"""
from __future__ import annotations

import json
import os
import signal
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from core.live_db.execution_binding import (
    MANAGED_SQL_OPERATION, ConnectionVersionBinding, ExecutionBindingError,
)

from .reliability import (
    BusinessStateStore, ExternalOperationGateway, ExternalResultUnknown,
    RetryableOperationError, sha256_json,
)


class ReliableOperationState(TypedDict, total=False):
    tenant_id: str
    conversation_id: str
    thread_id: str
    task_id: str
    run_id: str
    task_type: str
    operation: str
    idempotency_key: str
    request_payload: dict[str, Any]
    request_payload_sha256: str
    database_connection_id: str
    execution_context: dict[str, Any] | None
    requested_by: str
    approval_required: bool
    approval_id: str
    operation_status: str
    external_operation_id: str | None
    receipt: dict[str, Any] | None
    response: dict[str, Any] | None
    error: dict[str, Any] | None
    started_at: float
    deadline_seconds: float


@dataclass
class OperationResult:
    status: str
    state: dict[str, Any]
    interrupt: dict[str, Any] | None = None

    @property
    def response(self) -> dict[str, Any] | None:
        return self.state.get("response")


def build_operation_state(
    *, tenant_id: str, conversation_id: str, thread_id: str,
    operation: str, request_payload: dict[str, Any], requested_by: str,
    idempotency_key: str | None = None, task_id: str | None = None,
    run_id: str | None = None, task_type: str = "sql_generate",
    approval_required: bool = True, deadline_seconds: float = 180.0,
    database_connection_id: str | None = None,
) -> ReliableOperationState:
    run_id = run_id or uuid.uuid4().hex
    state = ReliableOperationState(
        tenant_id=tenant_id, conversation_id=conversation_id, thread_id=thread_id,
        task_id=task_id or f"task-{run_id}", run_id=run_id, task_type=task_type,
        operation=operation, request_payload=dict(request_payload),
        request_payload_sha256=sha256_json(request_payload),
        idempotency_key=idempotency_key or f"idem-{run_id}", requested_by=requested_by,
        approval_required=approval_required,
        approval_id=f"approval-{run_id}", operation_status="queued",
        external_operation_id=None, receipt=None, response=None, error=None,
        started_at=time.time(), deadline_seconds=deadline_seconds,
    )
    if database_connection_id is not None:
        state["database_connection_id"] = database_connection_id
    return state


class ReliableOperationRunner:
    """真实 PostgreSQL 业务状态 + LangGraph Checkpoint 的恢复执行器。"""

    def __init__(
        self, *, checkpointer: Any, business_store: BusinessStateStore,
        gateway: ExternalOperationGateway, thread_store: Any = None,
        max_retries: int = 2, retry_delay_seconds: float = 0.05,
    ):
        if max_retries < 0 or max_retries > 5:
            raise ValueError("重试次数必须限制在 0–5")
        self.checkpointer = checkpointer
        self.business_store = business_store
        self.gateway = gateway
        self.thread_store = thread_store
        self.max_retries = max_retries
        self.retry_delay_seconds = retry_delay_seconds
        self.graph = self._build_graph()

    @staticmethod
    def config(state: ReliableOperationState) -> dict[str, Any]:
        return {
            "configurable": {
                "thread_id": state["thread_id"], "checkpoint_ns": "",
                "run_id": state["run_id"], "tenant_id": state["tenant_id"],
                "conversation_id": state["conversation_id"],
            },
            "recursion_limit": 16,
        }

    def _identity_context(self, state: ReliableOperationState):
        bind = getattr(self.checkpointer, "bind_identity", None)
        return (
            bind(tenant_id=state["tenant_id"], conversation_id=state["conversation_id"])
            if callable(bind) else nullcontext()
        )

    def _ensure_thread(self, state: ReliableOperationState) -> None:
        if self.thread_store is not None:
            self.thread_store.ensure_thread(
                tenant_id=state["tenant_id"], conversation_id=state["conversation_id"],
                thread_id=state["thread_id"],
            )

    def _ensure_operation(self, state: ReliableOperationState) -> None:
        context = state.get("execution_context")
        self.business_store.ensure_operation(
            tenant_id=state["tenant_id"], conversation_id=state["conversation_id"],
            thread_id=state["thread_id"], task_id=state["task_id"], run_id=state["run_id"],
            task_type=state["task_type"], operation=state["operation"],
            idempotency_key=state["idempotency_key"], request_payload=state["request_payload"],
            request_payload_sha256=state["request_payload_sha256"],
            **({"execution_context": context} if context is not None else {}),
        )

    def bind_execution_context(self, state: ReliableOperationState) -> ReliableOperationState:
        """Persist a managed request before approval or dispatch, using only server-side versions."""
        if state["operation"] != MANAGED_SQL_OPERATION or not state.get("database_connection_id"):
            raise ExecutionBindingError("CONNECTION_BINDING_REQUIRED")
        if "execution_context" in state:
            self._check_execution_context(state)
            return state
        binding = self.business_store.current_connection_binding(
            state["tenant_id"], state["database_connection_id"],
        )
        bound = ReliableOperationState(state)
        bound["execution_context"] = {
            "connection_binding": binding.to_dict(),
            "approval_required": state["approval_required"],
            "requested_by": state["requested_by"],
        }
        self._ensure_thread(bound)
        self._ensure_operation(bound)
        return bound

    def _check_execution_context(self, state: ReliableOperationState, *, dispatch: bool = False) -> None:
        context = state.get("execution_context")
        if state["operation"] != MANAGED_SQL_OPERATION:
            if context is not None:
                raise ExecutionBindingError("EXECUTION_CONTEXT_MISMATCH")
            return
        if not isinstance(context, dict):
            raise ExecutionBindingError("CONNECTION_BINDING_REQUIRED")
        binding = ConnectionVersionBinding.from_dict(context.get("connection_binding"))
        if (
            binding.database_connection_id != state.get("database_connection_id")
            or context.get("approval_required") is not state.get("approval_required")
            or context.get("requested_by") != state.get("requested_by")
            or sha256_json(state["request_payload"]) != state["request_payload_sha256"]
        ):
            raise ExecutionBindingError("EXECUTION_CONTEXT_MISMATCH")
        self.business_store.verify_execution_context(
            tenant_id=state["tenant_id"], task_id=state["task_id"], run_id=state["run_id"],
            idempotency_key=state["idempotency_key"],
            request_payload_sha256=state["request_payload_sha256"], execution_context=context,
            approval_id=state.get("approval_id"), dispatch=dispatch,
        )

    def start(self, state: ReliableOperationState) -> OperationResult:
        self._ensure_thread(state)
        with self._identity_context(state):
            result = self.graph.invoke(
                {**state, "execution_context": state.get("execution_context")}, self.config(state),
            )
            return self._finish(state, result)

    def resume(self, state: ReliableOperationState, *, approval_id: str) -> OperationResult:
        if approval_id != state["approval_id"]:
            raise ValueError("恢复审批 ID 与原任务不一致")
        self._crash("AFTER_APPROVAL_BEFORE_RESUME")
        with self._identity_context(state):
            result = self.graph.invoke(
                Command(resume={"approval_id": approval_id}), self.config(state)
            )
            return self._finish(state, result)

    def recover(self, state: ReliableOperationState) -> OperationResult:
        with self._identity_context(state):
            result = self.graph.invoke(None, self.config(state))
            return self._finish(state, result)

    def cancel(self, state: ReliableOperationState) -> dict[str, Any] | None:
        return self.business_store.request_cancel(
            tenant_id=state["tenant_id"], task_id=state["task_id"]
        )

    def _finish(self, state: ReliableOperationState, result: dict[str, Any]) -> OperationResult:
        interrupts = result.get("__interrupt__") or []
        interrupt_value = dict(interrupts[0].value) if interrupts else None
        self._sync_checkpoint(state)
        if interrupt_value is not None:
            return OperationResult("waiting_for_approval", dict(result), interrupt_value)
        status = (result.get("response") or {}).get("status") or result.get("operation_status") or "completed"
        return OperationResult(status, dict(result))

    def _sync_checkpoint(self, state: ReliableOperationState) -> None:
        latest = self.checkpointer.get_tuple(self.config(state))
        if latest is not None:
            self.business_store.update_checkpoint(
                tenant_id=state["tenant_id"], run_id=state["run_id"],
                checkpoint_namespace=latest.config["configurable"].get("checkpoint_ns", ""),
                checkpoint_id=latest.config["configurable"]["checkpoint_id"],
            )

    @staticmethod
    def _crash(point: str) -> None:
        """仅测试进程可启用的确定性强杀点；生产环境默认完全关闭。"""
        if os.environ.get("DATATALK_E1_TEST_MODE") != "1":
            return
        if os.environ.get("E1_CRASH_POINT") != point:
            return
        marker = os.environ.get("E1_CRASH_MARKER")
        if marker:
            Path(marker).write_text(json.dumps({
                "point": point, "pid": os.getpid(), "time": time.time(),
            }), encoding="utf-8")
        os.kill(os.getpid(), signal.SIGKILL)

    def _build_graph(self):
        def response_payload(status: str, state: ReliableOperationState,
                             receipt: dict[str, Any] | None = None,
                             error: dict[str, Any] | None = None) -> dict[str, Any]:
            return {
                "status": status, "task_id": state["task_id"], "run_id": state["run_id"],
                "thread_id": state["thread_id"], "approval_id": state.get("approval_id"),
                "receipt": receipt, "error": error,
            }

        def denied(state: ReliableOperationState, error: ExecutionBindingError) -> dict[str, Any]:
            return {
                "operation_status": "security_denied",
                "response": response_payload("security_denied", state, error={"code": error.code}),
            }

        def prepare(state: ReliableOperationState) -> dict[str, Any]:
            try:
                self._check_execution_context(state)
                if state["operation"] != MANAGED_SQL_OPERATION:
                    self._ensure_operation(state)
            except ExecutionBindingError as exc:
                return denied(state, exc)
            if self.business_store.is_cancelled(tenant_id=state["tenant_id"], task_id=state["task_id"]):
                return {"response": response_payload("canceled", state), "operation_status": "canceled"}
            record = self.business_store.get_operation(
                tenant_id=state["tenant_id"], operation=state["operation"],
                idempotency_key=state["idempotency_key"],
            )
            if record and record["state"] == "succeeded":
                return {"operation_status": "reconciling"}
            if not state.get("approval_required"):
                return {"operation_status": "approved"}

            action_type = (
                MANAGED_SQL_OPERATION if state["operation"] == MANAGED_SQL_OPERATION
                else "external_side_effect"
            )
            try:
                approval = self.business_store.request_approval(
                    tenant_id=state["tenant_id"], task_id=state["task_id"], run_id=state["run_id"],
                    approval_id=state["approval_id"], action_type=action_type,
                    requested_by=state["requested_by"],
                    request_payload_sha256=state["request_payload_sha256"],
                )
            except ExecutionBindingError as exc:
                return denied(state, exc)
            if approval["status"] in {"rejected", "expired", "canceled"}:
                return {"response": response_payload(approval["status"], state), "operation_status": approval["status"]}
            if approval["consumed_at"] is None:
                approval_request = {
                    "type": f"{action_type}_approval",
                    "approval_id": state["approval_id"], "task_id": state["task_id"],
                    "run_id": state["run_id"], "request_payload_sha256": state["request_payload_sha256"],
                }
                if action_type == MANAGED_SQL_OPERATION:
                    approval_request["connection_binding"] = approval["connection_binding"]
                resumed = interrupt(approval_request)
                if not isinstance(resumed, dict) or resumed.get("approval_id") != state["approval_id"]:
                    raise ValueError("审批恢复参数无效")
            try:
                approval = self.business_store.consume_approval(
                    tenant_id=state["tenant_id"], approval_id=state["approval_id"],
                    run_id=state["run_id"], request_payload_sha256=state["request_payload_sha256"],
                )
            except ExecutionBindingError as exc:
                return denied(state, exc)
            if approval["status"] != "approved":
                return {"response": response_payload(approval["status"], state), "operation_status": approval["status"]}
            return {"operation_status": "approved", "approval_id": state["approval_id"]}

        def prepare_edge(state: ReliableOperationState) -> str:
            return "respond" if state.get("response") is not None else "external"

        def complete_with_receipt(state: ReliableOperationState, receipt: dict[str, Any]) -> dict[str, Any]:
            external_id = str(receipt.get("external_operation_id") or "")
            if not external_id or receipt.get("request_payload_sha256") != state["request_payload_sha256"]:
                raise ValueError("外部回执或请求摘要无法核对")
            self.business_store.mark_succeeded(
                tenant_id=state["tenant_id"], task_id=state["task_id"], run_id=state["run_id"],
                operation=state["operation"], idempotency_key=state["idempotency_key"],
                external_operation_id=external_id,
                result=receipt.get("result") or {},
            )
            self._crash("AFTER_BUSINESS_BEFORE_CHECKPOINT")
            return {
                "receipt": receipt, "external_operation_id": external_id,
                "operation_status": "completed",
                "response": response_payload("completed", state, receipt),
            }

        def external(state: ReliableOperationState) -> dict[str, Any]:
            try:
                self._check_execution_context(state, dispatch=True)
            except ExecutionBindingError as exc:
                return denied(state, exc)
            if self.business_store.is_cancelled(tenant_id=state["tenant_id"], task_id=state["task_id"]):
                return {"response": response_payload("canceled", state), "operation_status": "canceled"}
            if time.time() - state["started_at"] > state["deadline_seconds"]:
                self.business_store.mark_failed(
                    tenant_id=state["tenant_id"], task_id=state["task_id"], run_id=state["run_id"],
                    operation=state["operation"], idempotency_key=state["idempotency_key"],
                )
                return {"response": response_payload("failed", state, error={"code": "DEADLINE_EXCEEDED"}), "operation_status": "failed"}
            record = self.business_store.get_operation(
                tenant_id=state["tenant_id"], operation=state["operation"],
                idempotency_key=state["idempotency_key"],
            )
            try:
                receipt = self.gateway.query(
                    operation=state["operation"], idempotency_key=state["idempotency_key"]
                )
            except ExternalResultUnknown as exc:
                self.business_store.mark_unknown(
                    tenant_id=state["tenant_id"], task_id=state["task_id"], run_id=state["run_id"],
                    operation=state["operation"], idempotency_key=state["idempotency_key"],
                )
                return {"response": response_payload("unknown", state, error={"code": type(exc).__name__}), "operation_status": "unknown"}
            if receipt is not None:
                return complete_with_receipt(state, receipt)
            if record and record["state"] in {"succeeded", "unknown"}:
                self.business_store.mark_unknown(
                    tenant_id=state["tenant_id"], task_id=state["task_id"], run_id=state["run_id"],
                    operation=state["operation"], idempotency_key=state["idempotency_key"],
                )
                return {"response": response_payload("unknown", state, error={"code": "RECEIPT_NOT_CONFIRMED"}), "operation_status": "unknown"}
            if record and record["state"] == "failed_retryable":
                return {"response": response_payload("failed", state, error={"code": "RETRY_BUDGET_EXHAUSTED"}), "operation_status": "failed"}

            for attempt in range(self.max_retries + 1):
                if self.business_store.is_cancelled(tenant_id=state["tenant_id"], task_id=state["task_id"]):
                    return {"response": response_payload("canceled", state), "operation_status": "canceled"}
                try:
                    self._check_execution_context(state, dispatch=True)
                    receipt = self.gateway.execute(
                        operation=state["operation"], idempotency_key=state["idempotency_key"],
                        request_payload=state["request_payload"],
                        request_payload_sha256=state["request_payload_sha256"],
                    )
                    self._crash("AFTER_EXTERNAL_BEFORE_BUSINESS")
                    return complete_with_receipt(state, receipt)
                except RetryableOperationError:
                    if attempt >= self.max_retries:
                        self.business_store.mark_failed(
                            tenant_id=state["tenant_id"], task_id=state["task_id"], run_id=state["run_id"],
                            operation=state["operation"], idempotency_key=state["idempotency_key"],
                        )
                        return {"response": response_payload("failed", state, error={"code": "RETRY_BUDGET_EXHAUSTED"}), "operation_status": "failed"}
                    time.sleep(self.retry_delay_seconds)
                    try:
                        self._check_execution_context(state, dispatch=True)
                        existing = self.gateway.query(
                            operation=state["operation"], idempotency_key=state["idempotency_key"]
                        )
                    except ExternalResultUnknown:
                        existing = None
                    except ExecutionBindingError as exc:
                        return denied(state, exc)
                    if existing is not None:
                        return complete_with_receipt(state, existing)
                except ExecutionBindingError as exc:
                    return denied(state, exc)
                except ExternalResultUnknown as exc:
                    self.business_store.mark_unknown(
                        tenant_id=state["tenant_id"], task_id=state["task_id"], run_id=state["run_id"],
                        operation=state["operation"], idempotency_key=state["idempotency_key"],
                    )
                    self._crash("AFTER_UNKNOWN_BEFORE_CHECKPOINT")
                    return {"response": response_payload("unknown", state, error={"code": type(exc).__name__}), "operation_status": "unknown"}
                except Exception as exc:
                    self.business_store.mark_unknown(
                        tenant_id=state["tenant_id"], task_id=state["task_id"], run_id=state["run_id"],
                        operation=state["operation"], idempotency_key=state["idempotency_key"],
                    )
                    return {"response": response_payload("unknown", state, error={"code": type(exc).__name__}), "operation_status": "unknown"}
            raise RuntimeError("不可达重试分支")

        def respond(state: ReliableOperationState) -> dict[str, Any]:
            return {"response": state["response"], "operation_status": state["operation_status"]}

        builder = StateGraph(ReliableOperationState)
        builder.add_node("prepare", prepare)
        builder.add_node("external", external)
        builder.add_node("respond", respond)
        builder.add_edge(START, "prepare")
        builder.add_conditional_edges("prepare", prepare_edge, {"external": "external", "respond": "respond"})
        builder.add_edge("external", "respond")
        builder.add_edge("respond", END)
        return builder.compile(checkpointer=self.checkpointer)


__all__ = ["OperationResult", "ReliableOperationRunner", "ReliableOperationState", "build_operation_state"]
