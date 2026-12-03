"""E1 业务状态、审批、取消、幂等与外部操作网关。"""
from __future__ import annotations

import hashlib
import http.client
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, Protocol

from psycopg import sql
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from core.live_db.execution_binding import (
    MANAGED_SQL_OPERATION, ConnectionVersionBinding, ExecutionBindingError,
)


def sha256_json(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class RetryableOperationError(RuntimeError):
    """外部系统明确拒绝执行且允许有限重试。"""


class ExternalResultUnknown(RuntimeError):
    """外部结果未知；恢复时只能查询原操作，不能盲目重放。"""


class ExternalOperationGateway(Protocol):
    def execute(
        self, *, operation: str, idempotency_key: str,
        request_payload: dict[str, Any], request_payload_sha256: str,
    ) -> dict[str, Any]: ...

    def query(self, *, operation: str, idempotency_key: str) -> dict[str, Any] | None: ...


class HttpExternalOperationGateway:
    """通用 HTTP 幂等操作客户端，不是 A2A 客户端或 SQL 执行服务。"""

    def __init__(self, base_url: str, *, timeout_seconds: float = 5.0):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def execute(self, *, operation: str, idempotency_key: str,
                request_payload: dict[str, Any], request_payload_sha256: str) -> dict[str, Any]:
        body = json.dumps({
            "operation": operation,
            "idempotency_key": idempotency_key,
            "request_payload": request_payload,
            "request_payload_sha256": request_payload_sha256,
        }).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/execute", data=body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 503:
                raise RetryableOperationError("外部服务明确拒绝本次执行，可有限重试") from exc
            if exc.code == 409:
                raise ValueError("外部幂等键已绑定不同请求摘要") from exc
            raise ExternalResultUnknown(f"外部 HTTP 状态未知：{exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout,
                http.client.RemoteDisconnected, ConnectionError) as exc:
            raise ExternalResultUnknown("外部操作结果未知") from exc

    def query(self, *, operation: str, idempotency_key: str) -> dict[str, Any] | None:
        url = (
            f"{self.base_url}/operations/{urllib.parse.quote(operation, safe='')}/"
            f"{urllib.parse.quote(idempotency_key, safe='')}"
        )
        try:
            with urllib.request.urlopen(url, timeout=self.timeout_seconds) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise ExternalResultUnknown(f"外部操作查询失败：{exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as exc:
            raise ExternalResultUnknown("外部操作查询失败") from exc


class BusinessStateStore:
    """所有方法均在实际 Application Runtime Role 的租户事务中运行。"""

    def __init__(
        self, pool: ConnectionPool, *,
        resolve_connection_binding: Callable[[str, str], ConnectionVersionBinding] | None = None,
    ):
        self.pool = pool
        self._resolve_connection_binding = resolve_connection_binding

    def _transaction(self, tenant_id: str):
        return _TenantTransaction(self.pool, tenant_id)

    def current_connection_binding(
        self, tenant_id: str, database_connection_id: str,
    ) -> ConnectionVersionBinding:
        if self._resolve_connection_binding is None:
            raise ExecutionBindingError("CONNECTION_BINDING_UNAVAILABLE")
        binding = self._resolve_connection_binding(tenant_id, database_connection_id)
        if (binding.tenant_id, binding.database_connection_id) != (tenant_id, database_connection_id):
            raise ExecutionBindingError("CONNECTION_BINDING_SCOPE_DENIED")
        return binding

    def _context_binding(
        self, tenant_id: str, execution_context: dict[str, Any] | None,
    ) -> ConnectionVersionBinding:
        if (
            not isinstance(execution_context, dict)
            or type(execution_context.get("approval_required")) is not bool
            or not isinstance(execution_context.get("requested_by"), str)
            or not execution_context["requested_by"].strip()
        ):
            raise ExecutionBindingError("CONNECTION_BINDING_REQUIRED")
        binding = ConnectionVersionBinding.from_dict(execution_context.get("connection_binding"))
        if binding != self.current_connection_binding(tenant_id, binding.database_connection_id):
            raise ExecutionBindingError("CONNECTION_BINDING_STALE")
        return binding

    @staticmethod
    def _read_execution_context(
        conn, *, tenant_id: str, task_id: str, run_id: str, request_payload_sha256: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        # SELECT the row JSON so old, unmigrated runs also fail closed as unbound.
        row = conn.execute(
            """SELECT to_jsonb(r)->'execution_context' AS execution_context,
                      i.request_payload_sha256, i.idempotency_key
               FROM task_run r
               JOIN business_task t ON (t.tenant_id, t.task_id) = (r.tenant_id, r.task_id)
               JOIN idempotency_record i ON (i.tenant_id, i.task_id, i.idempotency_key)
                   = (t.tenant_id, t.task_id, t.idempotency_key)
               WHERE r.tenant_id=%s AND r.task_id=%s AND r.run_id=%s AND i.operation=%s""",
            (tenant_id, task_id, run_id, MANAGED_SQL_OPERATION),
        ).fetchone()
        if not row or row["execution_context"] is None:
            raise ExecutionBindingError("CONNECTION_BINDING_REQUIRED")
        if (
            row["request_payload_sha256"] != request_payload_sha256
            or (idempotency_key is not None and row["idempotency_key"] != idempotency_key)
        ):
            raise ExecutionBindingError("EXECUTION_CONTEXT_MISMATCH")
        return row["execution_context"]

    @staticmethod
    def _verify_approval_binding(row, binding: ConnectionVersionBinding) -> None:
        if not row or row["action_type"] != MANAGED_SQL_OPERATION or (
            row.get("connection_binding") != binding.to_dict()
        ):
            raise ExecutionBindingError("APPROVAL_BINDING_MISMATCH")

    def verify_execution_context(
        self, *, tenant_id: str, task_id: str, run_id: str, idempotency_key: str,
        request_payload_sha256: str,
        execution_context: dict[str, Any] | None, approval_id: str | None = None,
        dispatch: bool = False,
    ) -> None:
        with self._transaction(tenant_id) as conn:
            stored = self._read_execution_context(
                conn, tenant_id=tenant_id, task_id=task_id, run_id=run_id,
                request_payload_sha256=request_payload_sha256, idempotency_key=idempotency_key,
            )
            if stored != execution_context:
                raise ExecutionBindingError("EXECUTION_CONTEXT_MISMATCH")
            if dispatch and stored.get("approval_required") is True:
                approval = conn.execute(
                    """SELECT * FROM task_approval WHERE approval_id=%s AND tenant_id=%s
                       AND task_id=%s AND run_id=%s AND request_payload_sha256=%s""",
                    (approval_id, tenant_id, task_id, run_id, request_payload_sha256),
                ).fetchone()
                self._verify_approval_binding(
                    approval, ConnectionVersionBinding.from_dict(stored.get("connection_binding")),
                )
                if (
                    approval["status"] != "approved"
                    or approval["consumed_run_id"] != run_id
                    or approval["requested_by"] != stored.get("requested_by")
                ):
                    raise ExecutionBindingError("EXECUTION_APPROVAL_REQUIRED")
                if approval["expires_at"] <= datetime.now(timezone.utc):
                    raise ExecutionBindingError("EXECUTION_APPROVAL_EXPIRED")
            self._context_binding(tenant_id, stored)

    def ensure_operation(
        self, *, tenant_id: str, conversation_id: str, thread_id: str,
        task_id: str, run_id: str, task_type: str, operation: str,
        idempotency_key: str, request_payload: dict[str, Any],
        request_payload_sha256: str, execution_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        managed = operation == MANAGED_SQL_OPERATION
        with self._transaction(tenant_id) as conn:
            if managed:
                self._context_binding(tenant_id, execution_context)
                if request_payload_sha256 != sha256_json(request_payload):
                    raise ExecutionBindingError("EXECUTION_CONTEXT_MISMATCH")
            elif conn.execute(
                """SELECT 1 FROM task_run r
                   WHERE r.tenant_id=%s AND (r.task_id=%s OR r.run_id=%s)
                     AND to_jsonb(r)->>'execution_context' IS NOT NULL LIMIT 1""",
                (tenant_id, task_id, run_id),
            ).fetchone():
                raise ExecutionBindingError("EXECUTION_CONTEXT_MISMATCH")
            conn.execute(
                """INSERT INTO business_task
                   (tenant_id, conversation_id, thread_id, task_id, request_id,
                    task_type, intent, status, idempotency_key, input_payload, deadline_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,'running',%s,%s,now()+interval '3 minutes')
                   ON CONFLICT DO NOTHING""",
                (tenant_id, conversation_id, thread_id, task_id, run_id,
                 task_type, task_type, idempotency_key, Jsonb(request_payload)),
            )
            task = conn.execute(
                "SELECT * FROM business_task WHERE task_id=%s", (task_id,)
            ).fetchone()
            if not task or task["idempotency_key"] != idempotency_key:
                raise ValueError("任务 ID 与幂等键无法核对")
            if managed:
                conn.execute(
                    """INSERT INTO task_run
                       (tenant_id, task_id, thread_id, run_id, attempt_no, status, started_at, execution_context)
                       VALUES (%s,%s,%s,%s,1,'running',now(),%s) ON CONFLICT DO NOTHING""",
                    (tenant_id, task_id, thread_id, run_id, Jsonb(execution_context)),
                )
            else:
                conn.execute(
                    """INSERT INTO task_run (tenant_id, task_id, thread_id, run_id, attempt_no, status, started_at)
                       VALUES (%s,%s,%s,%s,1,'running',now()) ON CONFLICT DO NOTHING""",
                    (tenant_id, task_id, thread_id, run_id),
                )
            conn.execute(
                """INSERT INTO idempotency_record
                   (tenant_id, operation, idempotency_key, task_id, request_payload_sha256,
                    state, expires_at)
                   VALUES (%s,%s,%s,%s,%s,'reserved',now()+interval '30 days')
                   ON CONFLICT DO NOTHING""",
                (tenant_id, operation, idempotency_key, task_id, request_payload_sha256),
            )
            record = conn.execute(
                """SELECT * FROM idempotency_record
                   WHERE operation=%s AND idempotency_key=%s""",
                (operation, idempotency_key),
            ).fetchone()
            if not record or record["task_id"] != task_id or record["request_payload_sha256"] != request_payload_sha256:
                raise ValueError("幂等记录与任务或请求摘要不一致")
            if managed and self._read_execution_context(
                conn, tenant_id=tenant_id, task_id=task_id, run_id=run_id,
                request_payload_sha256=request_payload_sha256, idempotency_key=idempotency_key,
            ) != execution_context:
                raise ExecutionBindingError("EXECUTION_CONTEXT_MISMATCH")
            return dict(record)

    def get_operation(self, *, tenant_id: str, operation: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._transaction(tenant_id) as conn:
            row = conn.execute(
                """SELECT * FROM idempotency_record
                   WHERE operation=%s AND idempotency_key=%s""",
                (operation, idempotency_key),
            ).fetchone()
            return dict(row) if row else None

    def get_task(self, *, tenant_id: str, task_id: str) -> dict[str, Any] | None:
        with self._transaction(tenant_id) as conn:
            row = conn.execute("SELECT * FROM business_task WHERE task_id=%s", (task_id,)).fetchone()
            return dict(row) if row else None

    def request_approval(
        self, *, tenant_id: str, task_id: str, run_id: str, approval_id: str,
        action_type: str, requested_by: str, request_payload_sha256: str,
    ) -> dict[str, Any]:
        with self._transaction(tenant_id) as conn:
            binding = None
            if action_type == MANAGED_SQL_OPERATION:
                context = self._read_execution_context(
                    conn, tenant_id=tenant_id, task_id=task_id, run_id=run_id,
                    request_payload_sha256=request_payload_sha256,
                )
                binding = self._context_binding(tenant_id, context)
                if not context["approval_required"] or context["requested_by"] != requested_by:
                    raise ExecutionBindingError("EXECUTION_CONTEXT_MISMATCH")
            params = (tenant_id, task_id, run_id, approval_id, action_type,
                      requested_by, request_payload_sha256)
            conn.execute(
                sql.SQL("""INSERT INTO task_approval
                   (tenant_id, task_id, run_id, approval_id, action_type, status,
                    requested_by, request_payload_sha256, expires_at{})
                   VALUES (%s,%s,%s,%s,%s,'pending',%s,%s,now()+interval '1 hour'{})
                   ON CONFLICT DO NOTHING""").format(
                    sql.SQL(", connection_binding" if binding else ""),
                    sql.SQL(", %s" if binding else ""),
                ),
                (*params, Jsonb(binding.to_dict())) if binding else params,
            )
            row = conn.execute(
                "SELECT * FROM task_approval WHERE approval_id=%s", (approval_id,)
            ).fetchone()
            if not row or row["request_payload_sha256"] != request_payload_sha256:
                raise ValueError("审批请求摘要不一致")
            if binding is not None:
                self._verify_approval_binding(row, binding)
                if (row["tenant_id"], row["task_id"], row["run_id"], row["requested_by"]) != (
                    tenant_id, task_id, run_id, requested_by,
                ):
                    raise ExecutionBindingError("APPROVAL_BINDING_MISMATCH")
            return dict(row)

    def _require_managed_approval(self, conn, row, *, tenant_id: str) -> None:
        context = self._read_execution_context(
            conn, tenant_id=tenant_id, task_id=row["task_id"], run_id=row["run_id"],
            request_payload_sha256=row["request_payload_sha256"],
        )
        self._verify_approval_binding(row, self._context_binding(tenant_id, context))
        if not context["approval_required"] or context["requested_by"] != row["requested_by"]:
            raise ExecutionBindingError("APPROVAL_BINDING_MISMATCH")
        if row["expires_at"] <= datetime.now(timezone.utc):
            raise ExecutionBindingError("EXECUTION_APPROVAL_EXPIRED")

    def get_approval(self, *, tenant_id: str, approval_id: str) -> dict[str, Any] | None:
        with self._transaction(tenant_id) as conn:
            row = conn.execute("SELECT * FROM task_approval WHERE approval_id=%s", (approval_id,)).fetchone()
            return dict(row) if row else None

    def decide_approval(
        self, *, tenant_id: str, approval_id: str, approved: bool,
        decided_by: str, expected_request_sha256: str | None = None,
    ) -> dict[str, Any]:
        with self._transaction(tenant_id) as conn:
            row = conn.execute(
                "SELECT * FROM task_approval WHERE approval_id=%s FOR UPDATE", (approval_id,)
            ).fetchone()
            if not row:
                raise ValueError("审批不存在或无权访问")
            if expected_request_sha256 and row["request_payload_sha256"] != expected_request_sha256:
                raise ValueError("审批请求摘要已变化")
            if approved and row["action_type"] == MANAGED_SQL_OPERATION:
                self._require_managed_approval(conn, row, tenant_id=tenant_id)
            if row["status"] == "pending":
                if row["expires_at"].timestamp() <= __import__("time").time():
                    conn.execute("UPDATE task_approval SET status='expired' WHERE approval_id=%s", (approval_id,))
                else:
                    conn.execute(
                        """UPDATE task_approval SET status=%s, decided_by=%s, decided_at=now()
                           WHERE approval_id=%s""",
                        ("approved" if approved else "rejected", decided_by, approval_id),
                    )
            return dict(conn.execute("SELECT * FROM task_approval WHERE approval_id=%s", (approval_id,)).fetchone())

    def consume_approval(
        self, *, tenant_id: str, approval_id: str, run_id: str,
        request_payload_sha256: str,
    ) -> dict[str, Any]:
        with self._transaction(tenant_id) as conn:
            row = conn.execute(
                "SELECT * FROM task_approval WHERE approval_id=%s FOR UPDATE", (approval_id,)
            ).fetchone()
            if not row or row["request_payload_sha256"] != request_payload_sha256:
                raise ValueError("审批与请求摘要不匹配")
            if row["action_type"] == MANAGED_SQL_OPERATION:
                if row["run_id"] != run_id:
                    raise ExecutionBindingError("APPROVAL_BINDING_MISMATCH")
                self._require_managed_approval(conn, row, tenant_id=tenant_id)
            if row["status"] == "approved" and row["consumed_at"] is None:
                conn.execute(
                    """UPDATE task_approval SET consumed_at=now(), consumed_run_id=%s
                       WHERE approval_id=%s AND status='approved' AND consumed_at IS NULL""",
                    (run_id, approval_id),
                )
            result = dict(conn.execute("SELECT * FROM task_approval WHERE approval_id=%s", (approval_id,)).fetchone())
            if result["status"] == "approved" and result["consumed_run_id"] not in (None, run_id):
                raise ValueError("审批已被其他运行消费")
            return result

    def request_cancel(self, *, tenant_id: str, task_id: str) -> dict[str, Any] | None:
        with self._transaction(tenant_id) as conn:
            conn.execute(
                """UPDATE business_task SET status='canceled', row_version=row_version+1,
                   finished_at=coalesce(finished_at, now()), updated_at=now()
                   WHERE task_id=%s AND status NOT IN ('completed','canceled')""",
                (task_id,),
            )
            conn.execute(
                """UPDATE task_run SET status='canceled', finished_at=coalesce(finished_at, now()), updated_at=now()
                   WHERE task_id=%s AND status NOT IN ('completed','canceled')""",
                (task_id,),
            )
            conn.execute(
                "UPDATE task_approval SET status='canceled' WHERE task_id=%s AND status='pending'",
                (task_id,),
            )
            row = conn.execute("SELECT * FROM business_task WHERE task_id=%s", (task_id,)).fetchone()
            return dict(row) if row else None

    def is_cancelled(self, *, tenant_id: str, task_id: str) -> bool:
        task = self.get_task(tenant_id=tenant_id, task_id=task_id)
        return bool(task and task["status"] == "canceled")

    def get_artifact(self, *, tenant_id: str, artifact_id: str) -> dict[str, Any] | None:
        with self._transaction(tenant_id) as conn:
            row = conn.execute(
                "SELECT * FROM artifact_ref WHERE artifact_id=%s", (artifact_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_run(self, *, tenant_id: str, run_id: str) -> dict[str, Any] | None:
        with self._transaction(tenant_id) as conn:
            row = conn.execute("SELECT * FROM task_run WHERE run_id=%s", (run_id,)).fetchone()
            return dict(row) if row else None

    def mark_succeeded(
        self, *, tenant_id: str, task_id: str, run_id: str, operation: str,
        idempotency_key: str, external_operation_id: str, result: dict[str, Any],
    ) -> None:
        raw = json.dumps(
            result, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        result_sha256 = hashlib.sha256(raw).hexdigest()
        artifact_id = f"artifact-{task_id}"
        artifact_uri = (
            f"datatalk://tenant/{urllib.parse.quote(tenant_id, safe='')}/tasks/"
            f"{urllib.parse.quote(task_id, safe='')}/result"
        )
        with self._transaction(tenant_id) as conn:
            # Artifact 与业务成功、幂等终态在同一事务提交；重复恢复保持同一 Artifact。
            conn.execute(
                """INSERT INTO artifact_ref
                   (artifact_id, tenant_id, task_id, run_id, artifact_type, uri,
                    sha256, size_bytes, content_type, schema_version, metadata)
                   VALUES (%s,%s,%s,%s,'external_operation_result',%s,%s,%s,
                           'application/json','e1.v1',%s)
                   ON CONFLICT (artifact_id) DO NOTHING""",
                (artifact_id, tenant_id, task_id, run_id, artifact_uri,
                 result_sha256, len(raw), Jsonb({"external_operation_id": external_operation_id})),
            )
            artifact = conn.execute(
                "SELECT * FROM artifact_ref WHERE artifact_id=%s", (artifact_id,)
            ).fetchone()
            expected = (task_id, run_id, artifact_uri, result_sha256, len(raw))
            actual = (
                artifact["task_id"], artifact["run_id"], artifact["uri"],
                artifact["sha256"], artifact["size_bytes"],
            ) if artifact else None
            if actual != expected:
                raise ValueError("恢复结果与已持久化 Artifact 不一致")
            conn.execute(
                """UPDATE idempotency_record SET state='succeeded', external_operation_id=%s,
                   result_sha256=%s, response_artifact_id=%s, updated_at=now()
                   WHERE operation=%s AND idempotency_key=%s AND task_id=%s""",
                (external_operation_id, result_sha256, artifact_id,
                 operation, idempotency_key, task_id),
            )
            conn.execute(
                """UPDATE business_task SET status=CASE WHEN status='canceled' THEN 'canceled' ELSE 'completed' END,
                   row_version=row_version+1, finished_at=coalesce(finished_at,now()), updated_at=now()
                   WHERE task_id=%s""",
                (task_id,),
            )
            conn.execute(
                """UPDATE task_run SET status=CASE WHEN status='canceled' THEN 'canceled' ELSE 'completed' END,
                   finished_at=coalesce(finished_at,now()), updated_at=now() WHERE run_id=%s""",
                (run_id,),
            )

    def mark_unknown(self, *, tenant_id: str, task_id: str, run_id: str,
                     operation: str, idempotency_key: str) -> None:
        self._mark_non_success(tenant_id, task_id, run_id, operation, idempotency_key, "unknown", "unknown")

    def mark_failed(self, *, tenant_id: str, task_id: str, run_id: str,
                    operation: str, idempotency_key: str) -> None:
        self._mark_non_success(tenant_id, task_id, run_id, operation, idempotency_key, "failed_retryable", "failed")

    def _mark_non_success(self, tenant_id, task_id, run_id, operation, idempotency_key, record_state, task_status):
        with self._transaction(tenant_id) as conn:
            conn.execute(
                """UPDATE idempotency_record SET state=%s, updated_at=now()
                   WHERE operation=%s AND idempotency_key=%s AND task_id=%s""",
                (record_state, operation, idempotency_key, task_id),
            )
            conn.execute(
                """UPDATE business_task SET status=%s, row_version=row_version+1,
                   finished_at=coalesce(finished_at,now()), updated_at=now() WHERE task_id=%s""",
                (task_status, task_id),
            )
            conn.execute(
                "UPDATE task_run SET status=%s, finished_at=coalesce(finished_at,now()), updated_at=now() WHERE run_id=%s",
                (task_status, run_id),
            )

    def update_checkpoint(self, *, tenant_id: str, run_id: str,
                          checkpoint_namespace: str, checkpoint_id: str) -> None:
        with self._transaction(tenant_id) as conn:
            conn.execute(
                """UPDATE task_run SET checkpoint_namespace=%s, latest_checkpoint_id=%s, updated_at=now()
                   WHERE run_id=%s""",
                (checkpoint_namespace, checkpoint_id, run_id),
            )


class _TenantTransaction:
    def __init__(self, pool: ConnectionPool, tenant_id: str):
        self.pool = pool
        self.tenant_id = tenant_id
        self._pool_context = None
        self._transaction_context = None
        self.conn = None

    def __enter__(self):
        if not self.tenant_id or not self.tenant_id.strip():
            raise PermissionError("缺少已验证租户身份")
        self._pool_context = self.pool.connection()
        self.conn = self._pool_context.__enter__()
        self._transaction_context = self.conn.transaction()
        self._transaction_context.__enter__()
        self.conn.execute("SELECT set_config('datatalk.tenant_id', %s, true)", (self.tenant_id,))
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        error = None
        try:
            self._transaction_context.__exit__(exc_type, exc, tb)
        except BaseException as caught:
            error = caught
        finally:
            self._pool_context.__exit__(exc_type, exc, tb)
        if error:
            raise error
        return False


__all__ = [
    "BusinessStateStore", "ExternalOperationGateway", "ExternalResultUnknown",
    "HttpExternalOperationGateway", "RetryableOperationError", "sha256_json",
]
