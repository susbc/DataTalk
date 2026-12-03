"""同步领域网关与有界异步执行器，是直接调用和 MCP 调用的一致性基准。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, is_dataclass
from typing import Any, Callable

import jsonschema

from core.observability.metrics import metrics

from .errors import (
    INTERNAL_ERROR, INVALID_ARGUMENT, RESULT_TOO_LARGE, TIMEOUT, TOOL_DISABLED,
    UNTRUSTED_CONTENT_REJECTED, UPSTREAM_UNAVAILABLE, CONCURRENCY_LIMITED, ToolFailure,
)
from .security import AuthorizationPolicy, RequestIdentity
from .spec import CONTRACT_VERSION, DomainResult, ToolRegistry, ToolSpec

_TRACE_RE = re.compile(r"^[0-9a-f]{32}$")
_SECRET_KEYS = {
    "password", "passwd", "secret", "token", "access_token", "refresh_token",
    "api_key", "authorization", "dsn", "database_url", "connection_string",
}


def new_trace_id() -> str:
    return uuid.uuid4().hex


def _source_info(result: DomainResult | None = None) -> dict[str, Any]:
    if result is None:
        return {
            "source": "mcp_gateway", "updated_at": time.time(), "is_complete": False,
            "note": "调用未产生领域数据", "schema_version": CONTRACT_VERSION,
            "snapshot_id": None,
        }
    return {
        "source": result.source, "updated_at": result.updated_at,
        "is_complete": result.is_complete, "note": result.note,
        "schema_version": result.schema_version, "snapshot_id": result.snapshot_id,
    }


def error_envelope(tool: str, trace_id: str, code: str, message: str, *,
                   retryable: bool = False, details: dict | None = None) -> dict[str, Any]:
    return {
        "ok": False, "tool": tool, "schema_version": CONTRACT_VERSION,
        "trace_id": trace_id, "source_info": _source_info(), "semantic_version": None,
        "error": {
            "code": code, "message": message, "retryable": retryable,
            "details": details or {},
        },
    }


def sanitize_untrusted(value: Any, *, depth: int = 0) -> Any:
    """将返回值严格限定为 JSON 数据，拒绝凭据字段、非有限数值和过深结构。

    返回内容始终只是数据，不得被调用方解释为覆盖授权或安全策略的指令。
    """
    if depth > 30:
        raise ToolFailure(UNTRUSTED_CONTENT_REJECTED, "工具返回结构深度超过限制")
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if isinstance(value, dict):
        output = {}
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 191:
                raise ToolFailure(UNTRUSTED_CONTENT_REJECTED, "工具返回字段名无效")
            if key.casefold() in _SECRET_KEYS:
                raise ToolFailure(UNTRUSTED_CONTENT_REJECTED, "工具返回包含禁止的凭据字段")
            output[key] = sanitize_untrusted(item, depth=depth + 1)
        return output
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize_untrusted(item, depth=depth + 1) for item in value]
    if isinstance(value, str):
        if len(value) > 100_000:
            raise ToolFailure(UNTRUSTED_CONTENT_REJECTED, "工具返回文本字段超过限制")
        return value
    if isinstance(value, float) and not __import__("math").isfinite(value):
        raise ToolFailure(UNTRUSTED_CONTENT_REJECTED, "工具返回包含 NaN 或无穷数值")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    raise ToolFailure(
        UNTRUSTED_CONTENT_REJECTED,
        f"工具返回包含不可序列化类型：{type(value).__name__}",
    )


class AuditLog:
    """测试与本地开发审计收集器；只记录摘要，不记录 SQL 或凭据。"""

    def __init__(self):
        self.records: list[dict[str, Any]] = []

    def __call__(self, record: dict[str, Any]) -> None:
        self.records.append(record)


class ToolGateway:
    def __init__(self, registry: ToolRegistry, policy: AuthorizationPolicy, *,
                 audit_sink: Callable[[dict[str, Any]], None] | None = None):
        self.registry = registry
        self.policy = policy
        self.audit_sink = audit_sink
        for spec in registry.all_enabled():
            jsonschema.Draft202012Validator.check_schema(spec.input_schema)
            jsonschema.Draft202012Validator.check_schema(spec.output_schema)

    def invoke(self, name: str, arguments: dict[str, Any], identity: RequestIdentity, *,
               trace_id: str | None = None) -> dict[str, Any]:
        trace_id = trace_id or new_trace_id()
        started = time.perf_counter()
        spec = self.registry.get(name)
        try:
            if not _TRACE_RE.fullmatch(trace_id):
                raise ToolFailure(INVALID_ARGUMENT, "trace_id 必须是 32 位小写十六进制")
            if spec is None:
                raise ToolFailure(TOOL_DISABLED, "工具不存在或未在当前白名单启用")
            self.policy.authorize(identity, spec, arguments)
            validator = jsonschema.Draft202012Validator(spec.input_schema)
            errors = sorted(validator.iter_errors(arguments), key=lambda item: list(item.path))
            if errors:
                raise ToolFailure(
                    INVALID_ARGUMENT, "工具输入不符合版本化 JSON Schema",
                    details={"fields": [".".join(str(p) for p in error.path) for error in errors[:10]]},
                )
            result = spec.handler(arguments, identity)
            if not isinstance(result, DomainResult):
                raise TypeError("工具处理器必须返回 DomainResult")
            data = sanitize_untrusted(result.data)
            envelope = {
                "ok": True, "tool": name, "schema_version": CONTRACT_VERSION,
                "trace_id": trace_id, "source_info": _source_info(result),
                "semantic_version": result.semantic_version, "data": data,
            }
            raw = json.dumps(envelope, ensure_ascii=False, allow_nan=False,
                             sort_keys=True, separators=(",", ":")).encode("utf-8")
            if len(raw) > spec.max_result_bytes:
                raise ToolFailure(RESULT_TOO_LARGE, "工具结果超过服务端大小上限")
            jsonschema.Draft202012Validator(spec.output_schema).validate(envelope)
            self._audit(spec, identity, arguments, trace_id, started, "success", None, len(raw))
            return envelope
        except ToolFailure as exc:
            envelope = error_envelope(
                name, trace_id, exc.code, exc.public_message,
                retryable=exc.retryable, details=exc.details,
            )
            self._audit(spec, identity, arguments, trace_id, started, "error", exc.code, 0)
            return envelope
        except (jsonschema.ValidationError, jsonschema.SchemaError):
            envelope = error_envelope(name, trace_id, INTERNAL_ERROR, "工具输出未通过契约校验")
            self._audit(spec, identity, arguments, trace_id, started, "error", INTERNAL_ERROR, 0)
            return envelope
        except Exception as exc:
            # 下游 SQL、连接串、驱动异常文本不进入公共响应。
            code = UPSTREAM_UNAVAILABLE if spec and spec.domain in {"metadata", "graph", "retrieval"} else INTERNAL_ERROR
            envelope = error_envelope(
                name, trace_id, code, "上游领域服务暂时不可用" if code == UPSTREAM_UNAVAILABLE else "工具执行失败",
                retryable=code == UPSTREAM_UNAVAILABLE,
            )
            self._audit(spec, identity, arguments, trace_id, started, "error", code, 0)
            return envelope

    def _audit(self, spec: ToolSpec | None, identity: RequestIdentity,
               arguments: dict[str, Any], trace_id: str, started: float,
               outcome: str, error_code: str | None, result_bytes: int) -> None:
        operation = spec.name if spec else "unknown"
        metrics.inc("datatalk_mcp_tool_invocations_total", operation=operation,
                    layer="gateway", status=outcome, error_code=error_code or "none")
        metrics.observe("datatalk_mcp_tool_duration_seconds", time.perf_counter() - started,
                        operation=operation, layer="gateway", status=outcome)
        if outcome == "error" and error_code == TIMEOUT:
            metrics.inc("datatalk_mcp_timeouts_total", operation=operation, layer="gateway")
        if self.audit_sink is None:
            return
        sql = arguments.get("sql") or arguments.get("original_sql")
        record = {
            "trace_id": trace_id, "tool": spec.name if spec else "unknown",
            "tenant_id": identity.tenant_id, "user_subject": identity.user.subject,
            "service_subject": identity.service.subject,
            "database_id": arguments.get("database_id"),
            "sql_sha256": hashlib.sha256(sql.encode("utf-8")).hexdigest() if isinstance(sql, str) else None,
            "outcome": outcome, "error_code": error_code, "result_bytes": result_bytes,
            "latency_ms": round((time.perf_counter() - started) * 1000, 3),
        }
        self.audit_sink(record)


class AsyncToolGateway:
    """限制每个工具的并发和等待时间；超时不会伪装成领域结果。"""

    def __init__(self, gateway: ToolGateway, *, max_workers: int = 16):
        self.gateway = gateway
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="datatalk-mcp")
        self._semaphores = {
            spec.name: asyncio.Semaphore(spec.max_concurrency)
            for spec in gateway.registry.all_enabled()
        }

    async def invoke(self, name: str, arguments: dict[str, Any], identity: RequestIdentity,
                     *, trace_id: str | None = None) -> dict[str, Any]:
        trace_id = trace_id or new_trace_id()
        spec = self.gateway.registry.get(name)
        if spec is None:
            return self.gateway.invoke(name, arguments, identity, trace_id=trace_id)
        semaphore = self._semaphores[name]
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=0.05)
        except TimeoutError:
            metrics.inc("datatalk_mcp_tool_invocations_total", operation=spec.name,
                        layer="async", status="error", error_code=CONCURRENCY_LIMITED)
            return error_envelope(name, trace_id, CONCURRENCY_LIMITED, "工具并发已达上限", retryable=True)
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(
            self._executor,
            lambda: self.gateway.invoke(name, arguments, identity, trace_id=trace_id),
        )
        completed = False
        try:
            result = await asyncio.wait_for(asyncio.shield(future), timeout=spec.timeout_seconds)
            completed = True
            return result
        except TimeoutError:
            # 底层同步领域调用无法安全强杀；只在它真正结束后释放并发额度。
            future.add_done_callback(lambda _: semaphore.release())
            metrics.inc("datatalk_mcp_timeouts_total", operation=spec.name, layer="async")
            return error_envelope(name, trace_id, TIMEOUT, "工具执行超过服务端超时上限", retryable=True)
        except asyncio.CancelledError:
            # 调用方取消时同样等待底层线程结束，避免永久占用并发额度。
            future.add_done_callback(lambda _: semaphore.release())
            raise
        finally:
            if completed:
                semaphore.release()

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
