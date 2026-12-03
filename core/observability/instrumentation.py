"""统一入口插桩装饰器；标签只包含静态操作名与结果分类。"""
from __future__ import annotations

import functools
import inspect
import time
from typing import Any, Callable

from .metrics import metrics


def sql_status(result: Any) -> str:
    if not isinstance(result, dict):
        return "error"
    if result.get("status") == "success":
        return "success"
    if result.get("status") == "error" or result.get("error"):
        return "error"
    return "success" if result.get("sql") else "error"


def measure_sql(metric_base: str, operation: str):
    def decorator(function: Callable):
        def record(started: float, status: str) -> None:
            metrics.inc(f"{metric_base}_requests_total", operation=operation, status=status)
            metrics.observe(f"{metric_base}_duration_seconds", time.perf_counter() - started,
                            operation=operation, status=status)

        if inspect.iscoroutinefunction(function):
            @functools.wraps(function)
            async def async_wrapper(*args, **kwargs):
                started = time.perf_counter()
                try:
                    result = await function(*args, **kwargs)
                except Exception:
                    record(started, "error")
                    raise
                record(started, sql_status(result))
                return result
            return async_wrapper

        @functools.wraps(function)
        def wrapper(*args, **kwargs):
            started = time.perf_counter()
            try:
                result = function(*args, **kwargs)
            except Exception:
                record(started, "error")
                raise
            record(started, sql_status(result))
            return result
        return wrapper
    return decorator


def measure_metadata(function: Callable):
    operation = function.__name__

    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        started = time.perf_counter()
        source = "unknown"
        status = "error"
        try:
            result = function(*args, **kwargs)
            info = getattr(result, "source_info", None)
            source_value = getattr(info, "source", None)
            source = getattr(source_value, "value", None) or str(source_value or "unknown")
            status = "unavailable" if source == "unknown" else "success"
            return result
        finally:
            metrics.inc("datatalk_metadata_queries_total", operation=operation,
                        source=source, status=status)
            metrics.observe("datatalk_metadata_query_duration_seconds",
                            time.perf_counter() - started, operation=operation,
                            source=source, status=status)
    return wrapper


def measure_metadata_methods(*names: str):
    """显式选择公共入口，避免 count_tables 调用 list_tables 时双计数。"""
    def decorate_class(cls):
        for name in names:
            setattr(cls, name, measure_metadata(getattr(cls, name)))
        return cls
    return decorate_class


def measure_a2a(function: Callable):
    """正式 A2A Client 请求指标；异常类型只映射到固定低基数错误码。"""
    @functools.wraps(function)
    async def wrapper(*args, **kwargs):
        started = time.perf_counter()
        status = "success"
        error_code = "none"
        try:
            result = await function(*args, **kwargs)
            response_status = getattr(getattr(result, "status", None), "value", "completed")
            status = "success" if response_status == "completed" else "error"
            error_code = "none" if status == "success" else "agent_error"
            return result
        except Exception as exc:
            status = "error"
            error_code = "timeout" if "timeout" in type(exc).__name__.lower() else "internal"
            if "timeout" in str(exc).lower() or "disconnect" in type(exc).__name__.lower():
                error_code = "timeout" if error_code == "timeout" else "transport"
            raise
        finally:
            metrics.inc("datatalk_a2a_requests_total", operation="metadata_execute",
                        transport="jsonrpc", status=status, error_code=error_code)
            metrics.observe("datatalk_a2a_request_duration_seconds", time.perf_counter() - started,
                            operation="metadata_execute", transport="jsonrpc", status=status)
            if error_code == "timeout":
                metrics.inc("datatalk_a2a_timeouts_total", operation="metadata_execute",
                            transport="jsonrpc")
    return wrapper


def measure_join_learning(function: Callable):
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        started = time.perf_counter()
        status = "error"
        try:
            result = function(*args, **kwargs)
            status = "duplicate" if result.get("duplicate") else "success"
            return result
        finally:
            metrics.inc("datatalk_join_learning_total", operation="rebalance", status=status)
            metrics.observe("datatalk_join_learning_duration_seconds",
                            time.perf_counter() - started, operation="rebalance", status=status)
            if status == "duplicate":
                metrics.inc("datatalk_join_learning_duplicates_total", operation="rebalance")
    return wrapper


def measure_graph_pipeline(function: Callable):
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        started = time.perf_counter()
        status = "error"
        try:
            result = function(*args, **kwargs)
            status = "success"
            return result
        finally:
            metrics.inc("datatalk_graph_builds_total", operation="load", layer="pipeline", status=status)
            metrics.observe("datatalk_graph_build_duration_seconds",
                            time.perf_counter() - started, operation="load",
                            layer="pipeline", status=status)
    return wrapper
