"""请求、Agent 与模型调用共用单调时钟。阻塞调用的超时只结束等待，不杀线程。"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from threading import BoundedSemaphore, Event, Thread
from time import monotonic
from typing import Any, TypeVar

_T = TypeVar("_T")
_deadline: ContextVar[float | None] = ContextVar("request_deadline", default=None)


def current_deadline() -> float | None:
    return _deadline.get()


@contextmanager
def deadline_after(seconds: float) -> Iterator[float]:
    """嵌套调用只能缩短外层的剩余预算。"""
    outer = current_deadline()
    end = monotonic() + seconds
    if outer is not None:
        end = min(end, outer)
    token = _deadline.set(end)
    try:
        yield end
    finally:
        _deadline.reset(token)


def remaining_seconds() -> float | None:
    end = current_deadline()
    if end is None:
        return None
    remaining = end - monotonic()
    if remaining <= 0:
        raise TimeoutError("请求已超时")
    return remaining


class DeadlineCapacityError(TimeoutError):
    """上限内的工作线程仍在等待驱动或模型返回。"""


class DeadlineRunner:
    """各类外部调用独立限流。迟到的操作自行释放资源，不交回结果。"""

    def __init__(self, name: str, capacity: int):
        self._name = name
        self._slots = BoundedSemaphore(capacity)

    def _acquire(self, end: float, wait_cancel: Event | None) -> None:
        # 默认满载即返回。显式允许等待的后台请求随名额释放唤醒，分段等待以响应取消。
        if wait_cancel is None:
            if not self._slots.acquire(blocking=False):
                raise DeadlineCapacityError("服务繁忙，请稍后重试")
            return
        while not wait_cancel.is_set():
            remaining = end - monotonic()
            if remaining <= 0:
                raise DeadlineCapacityError("服务繁忙，请稍后重试")
            if self._slots.acquire(timeout=min(0.05, remaining)):
                return
        raise TimeoutError("请求已取消")

    def run(self, operation: Callable[[Event], _T], seconds: float, *,
            wait_cancel: Event | None = None, cleanup_timeout: float = 0) -> _T:
        if seconds <= 0:
            raise TimeoutError("请求已超时")
        end = monotonic() + seconds
        self._acquire(end, wait_cancel)
        cancelled = Event()
        result: Future[_T] = Future()
        context = copy_context()

        def invoke() -> _T:
            try:
                if cancelled.is_set() or (wait_cancel is not None and wait_cancel.is_set()) or monotonic() >= end:
                    raise TimeoutError("请求已超时")
                return context.run(operation, cancelled)
            finally:
                # 先归还名额，再唤醒调用方，避免下一批请求看到已结束的任务仍占用名额。
                self._slots.release()

        def worker() -> None:
            try:
                result.set_result(invoke())
            except BaseException as exc:
                result.set_exception(exc)

        try:
            thread = Thread(target=worker, name=self._name, daemon=True)
            thread.start()
        except BaseException:
            self._slots.release()
            raise
        try:
            value = result.result(timeout=max(0, end - monotonic()))
            if monotonic() >= end:
                raise TimeoutError("请求已超时")
            return value
        except TimeoutError:
            cancelled.set()
            if cleanup_timeout > 0:
                # 仅供可主动终止的子进程收尾，不能延长操作本身的截止时间。
                thread.join(timeout=cleanup_timeout)
            raise


_model_calls = DeadlineRunner("datatalk-model-deadline", 8)


def _bounded_model(model: Any, seconds: float) -> Any:
    """只改本次调用，不在并发请求之间共享可变的超时设置。"""
    kind = getattr(model, "_llm_type", None)
    if kind == "ollama-chat":
        # ChatOllama 会把 invoke 的额外参数放入模型 options，HTTP 超时必须在实例上设置。
        configured = model.timeout
        timeout = min(seconds, configured) if configured else seconds
        clone = getattr(model, "model_copy", None) or model.copy
        return clone(update={"timeout": timeout})
    if kind in ("openai-chat", "azure-openai-chat", "anthropic-chat"):
        configured = getattr(model, "request_timeout", None)
        if isinstance(configured, (int, float)) and configured > 0:
            seconds = min(seconds, configured)
        return model.bind(timeout=seconds)
    return model


def invoke_model(model: Any, messages: Any) -> Any:
    seconds = remaining_seconds()
    if seconds is None:
        return model.invoke(messages)
    # 只隔离模型 I/O。写历史、保存上下文等副作用仍由调用方同步完成。
    return _model_calls.run(
        lambda _: _bounded_model(model, remaining_seconds() or seconds).invoke(messages), seconds
    )


async def ainvoke_model(model: Any, messages: Any) -> Any:
    seconds = remaining_seconds()
    if seconds is None:
        return await model.ainvoke(messages)
    async with asyncio.timeout(seconds):
        return await _bounded_model(model, seconds).ainvoke(messages)
