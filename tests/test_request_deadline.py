"""同一问题的路由、模型调用与重试只能使用余下的时间。"""
import asyncio
from threading import Event
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock

import pytest

from core.agents.base import AgentContext
from core.agents.service import build_default_agent_service
from core.chain.sql_chain import SQLGenerationChain
from core.llm_factory import create_llm
from core.utils.deadline import (
    DeadlineCapacityError,
    DeadlineRunner,
    ainvoke_model,
    current_deadline,
    deadline_after,
    invoke_model,
    remaining_seconds,
)


def test_router_and_orchestrator_use_same_deadline():
    seen = []

    def record_deadline(*args, **kwargs):
        seen.append(current_deadline())
        return DEFAULT

    service = build_default_agent_service(AgentContext())
    service.orchestrator.config.request_timeout_seconds = 10
    service.router.route = Mock(wraps=service.router.route, side_effect=record_deadline)
    service.orchestrator.execute = Mock(wraps=service.orchestrator.execute, side_effect=record_deadline)
    response = service.handle_message(user_query="查订单", conversation_id="example", defer_context_update=True)
    assert response.intent == "clarify"
    assert seen[0] is not None and seen[0] == seen[1]
    assert current_deadline() is None


def test_deadline_is_inherited_by_worker_and_restored_even_on_timeout():
    model = Mock()
    model.invoke.side_effect = lambda _: current_deadline()
    with deadline_after(3) as end:
        with deadline_after(10):
            assert invoke_model(model, []) == end
        with deadline_after(0), pytest.raises(TimeoutError):
            invoke_model(model, [])
        assert current_deadline() == end
    assert remaining_seconds() is None
    model.invoke.assert_called_once()


def test_blocked_worker_retains_its_slot_until_it_exits():
    runner = DeadlineRunner("limited-worker", 1)
    release, cancelled = Event(), Event()

    def blocking(stop):
        if stop.wait(2):
            cancelled.set()
        release.wait(2)

    try:
        with pytest.raises(TimeoutError):
            runner.run(blocking, 0.05)
        assert cancelled.wait(1)
        with pytest.raises(DeadlineCapacityError):
            runner.run(lambda _: None, 1)
    finally:
        release.set()


@pytest.mark.parametrize("kind", ["openai-chat", "azure-openai-chat", "anthropic-chat", "ollama-chat"])
def test_provider_timeout_is_set_without_mutating_shared_model(kind):
    model = Mock(_llm_type=kind, timeout=60, request_timeout=60)
    with deadline_after(2):
        invoke_model(model, ["query"])
    if kind == "ollama-chat":
        timeout = model.model_copy.call_args.kwargs["update"]["timeout"]
        model.model_copy.return_value.invoke.assert_called_once_with(["query"])
    else:
        timeout = model.bind.call_args.kwargs["timeout"]
        model.bind.return_value.invoke.assert_called_once_with(["query"])
    assert 0 < timeout <= 2
    assert model.timeout == model.request_timeout == 60


def test_model_is_not_retried_beyond_remaining_time():
    model = Mock()
    model.invoke.side_effect = OSError
    chain = SQLGenerationChain(model)
    with deadline_after(0.5), pytest.raises(TimeoutError):
        chain._invoke_llm_with_retry([])
    model.invoke.assert_called_once()


def test_cloud_model_disables_nested_sdk_retries(monkeypatch):
    constructor = Mock()
    monkeypatch.setattr("langchain_openai.ChatOpenAI", constructor)
    create_llm(provider="deepseek", api_key="dummy")
    assert constructor.call_args.kwargs["max_retries"] == 0
    create_llm(provider="openai", api_key="dummy", max_retries=1)
    assert constructor.call_args.kwargs["max_retries"] == 1


def test_async_model_is_cancelled_at_deadline():
    stopped = Event()

    async def hanging(messages):
        try:
            await asyncio.sleep(3)
        finally:
            stopped.set()

    async def request():
        with deadline_after(0.05), pytest.raises(TimeoutError):
            await ainvoke_model(SimpleNamespace(ainvoke=hanging), [])

    asyncio.run(request())
    assert stopped.is_set()
