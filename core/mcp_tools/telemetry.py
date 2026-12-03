"""可选 OpenTelemetry 基础 Trace；无 SDK 时仍保留稳定的 32 位 trace_id。"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any


@contextmanager
def mcp_tool_span(tool: str, trace_id: str, span_id: str, attributes: dict[str, Any]):
    """将 MCP 调用挂到调用方 Trace 下；不在 Span 属性记录 SQL 或凭据。"""
    try:
        from opentelemetry import context, trace
        parent_context = trace.SpanContext(
            trace_id=int(trace_id, 16), span_id=int(span_id, 16), is_remote=True,
            trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED),
        )
        parent = trace.set_span_in_context(trace.NonRecordingSpan(parent_context), context.Context())
        tracer = trace.get_tracer("datatalk.mcp", "1.0")
    except (ImportError, ValueError):
        # 无 OTel 依赖或非法 Trace 时，由统一网关继续执行契约校验并返回稳定错误码。
        yield None
        return
    # 只处理 Trace 建立失败；Span 体内的领域异常必须原样交给统一网关。
    with tracer.start_as_current_span(
        f"mcp.tool.{tool}", context=parent,
        attributes={"datatalk.tool": tool, **attributes},
    ) as span:
        yield span


def new_span_id() -> str:
    import secrets
    return secrets.token_hex(8)
