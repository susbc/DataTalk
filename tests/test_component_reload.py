"""候选组件失败和桌面配置写入失败的可见状态。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from core.app_context import ApplicationContext


def test_failed_reload_keeps_the_entire_component_graph(tmp_path, monkeypatch):
    import core.llm_factory
    import core.workflow.factory

    monkeypatch.setattr(core.llm_factory, "create_llm", lambda **kwargs: Mock())
    ctx = ApplicationContext(
        {
            "llm_provider": "ollama",
            "llm_model": "original",
            "embedding_provider": "ollama",
            "sqlite_path": str(tmp_path / "test.db"),
            "faiss_enabled": False,
            "few_shot_enabled": False,
            "neo4j_enabled": False,
        }
    )
    assert ctx.ensure_initialized()
    try:
        before = (ctx.config, ctx.llm, ctx.sql_generator, ctx.metadata_service, ctx.agent_service)
        monkeypatch.setattr(
            core.workflow.factory,
            "build_feature_flagged_agent_service",
            Mock(side_effect=RuntimeError("agent init failed")),
        )
        with pytest.raises(RuntimeError, match="agent init failed"):
            ctx.reload_llm(llm_model="new")
        after = (ctx.config, ctx.llm, ctx.sql_generator, ctx.metadata_service, ctx.agent_service)
        assert after == before
    finally:
        ctx.shutdown()


def test_configuration_write_error_is_visible(monkeypatch):
    from app import model_config as mc
    from tests.test_model_config_panel import FakeContext, _base_config

    monkeypatch.setattr(mc, "sys", SimpleNamespace(frozen=True))
    monkeypatch.setattr(
        mc, "write_env_config", Mock(side_effect=OSError("simulated write failure"))
    )
    app = AppTest.from_string(
        "from app.model_config import render_model_config_panel\nrender_model_config_panel()"
    )
    app.session_state["app_context"] = FakeContext(
        _base_config(llm_provider="openai", llm_api_key="demo")
    )
    app.run()
    app.button(key="btn_save_llm").click().run()
    assert not app.exception and mc.write_env_config.called
    assert app.warning and not app.success
    assert all("simulated write failure" not in m.value for m in app.warning)
