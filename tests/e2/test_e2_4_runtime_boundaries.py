"""取消、遥测异常与不可信非有限数值的精确边界回归。"""
from __future__ import annotations

import asyncio
import time

import pytest

from core.mcp_tools.errors import CONCURRENCY_LIMITED, UNTRUSTED_CONTENT_REJECTED, ToolFailure
from core.mcp_tools.runtime import AsyncToolGateway, ToolGateway, sanitize_untrusted
from core.mcp_tools.security import StaticAuthorizationPolicy
from core.mcp_tools.spec import DomainResult, ToolRegistry, ToolSpec
from core.mcp_tools.telemetry import mcp_tool_span
from tests.e2.helpers import make_identity


def test_cancellation_releases_permit_only_after_worker_finishes():
    def handler(arguments, identity):
        if arguments["value"] == "slow":
            time.sleep(0.12)
        return DomainResult(data={"value": arguments["value"]}, source="test", updated_at=1.0, is_complete=True)

    spec = ToolSpec(
        "cancel_probe", "metadata", "取消边界测试", "metadata:read",
        input_schema={"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
        data_schema={"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
        handler=handler, timeout_seconds=1, max_concurrency=1,
    )
    gateway = ToolGateway(ToolRegistry([spec], enabled_tools={spec.name}), StaticAuthorizationPolicy())

    async def scenario():
        async_gateway = AsyncToolGateway(gateway, max_workers=2)
        try:
            task = asyncio.create_task(async_gateway.invoke(spec.name, {"value": "slow"}, make_identity()))
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            limited = await async_gateway.invoke(spec.name, {"value": "fast"}, make_identity())
            assert limited["error"]["code"] == CONCURRENCY_LIMITED
            await asyncio.sleep(0.15)
            recovered = await async_gateway.invoke(spec.name, {"value": "fast"}, make_identity())
            assert recovered["ok"] is True
        finally:
            async_gateway.close()

    asyncio.run(scenario())


def test_business_exception_inside_otel_span_propagates_unchanged():
    with pytest.raises(ValueError, match="domain-error"):
        with mcp_tool_span("parse_sql", "ab" * 16, "cd" * 8, {}):
            raise ValueError("domain-error")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_float_is_rejected_as_untrusted_data(value):
    with pytest.raises(ToolFailure) as error:
        sanitize_untrusted({"value": value})
    assert error.value.code == UNTRUSTED_CONTENT_REJECTED
