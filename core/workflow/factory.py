"""E1.4 显式 Feature Flag、安全装配与快速回滚入口。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from core.agents.base import AgentContext
from core.agents.service import DataTalkAgentService, build_default_agent_service

ENGINE_ENV = "DATATALK_WORKFLOW_ENGINE"
APP_DSN_ENV = "DATATALK_E1_APP_DSN"
CHECKPOINT_DSN_ENV = "DATATALK_E1_CHECKPOINT_DSN"
SCHEMA_ENV = "DATATALK_E1_POSTGRESQL_SCHEMA"


class WorkflowConfigurationError(RuntimeError):
    """工作流引擎配置不安全或不完整；禁止静默降级。"""


@dataclass(frozen=True)
class WorkflowFeatureConfig:
    engine: str = "legacy"
    app_dsn: str | None = None
    checkpoint_dsn: str | None = None
    schema: str | None = None

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None) -> "WorkflowFeatureConfig":
        env = os.environ if environ is None else environ
        engine = env.get(ENGINE_ENV, "legacy").strip().lower()
        if engine not in {"legacy", "langgraph"}:
            raise WorkflowConfigurationError(
                f"{ENGINE_ENV} 仅支持 legacy 或 langgraph，不能自动猜测引擎"
            )
        config = cls(
            engine=engine,
            app_dsn=env.get(APP_DSN_ENV, "").strip() or None,
            checkpoint_dsn=env.get(CHECKPOINT_DSN_ENV, "").strip() or None,
            schema=env.get(SCHEMA_ENV, "").strip() or None,
        )
        if engine == "langgraph":
            config.validate()
        return config

    def validate(self) -> None:
        missing = [
            name for name, value in (
                (APP_DSN_ENV, self.app_dsn),
                (CHECKPOINT_DSN_ENV, self.checkpoint_dsn),
                (SCHEMA_ENV, self.schema),
            ) if not value
        ]
        if missing:
            raise WorkflowConfigurationError(
                "LangGraph 显式启用但配置不完整：" + "、".join(missing)
            )
        app = urlsplit(self.app_dsn or "")
        checkpoint = urlsplit(self.checkpoint_dsn or "")
        if app.scheme not in {"postgres", "postgresql"} or checkpoint.scheme not in {"postgres", "postgresql"}:
            raise WorkflowConfigurationError("E1 运行 DSN 必须明确使用 PostgreSQL")
        if not app.username or not checkpoint.username:
            raise WorkflowConfigurationError("E1 运行 DSN 必须明确指定独立运行角色")
        if app.username == checkpoint.username:
            raise WorkflowConfigurationError("应用与 Checkpoint 不得共用同一个数据库运行角色")


class VerifiedIdentityAgentService:
    """只从服务端身份解析器注入 tenant_id，不接受调用方覆盖。"""

    engine = "langgraph"

    def __init__(self, delegate: Any, identity_resolver: Callable[[], str],
                 *, app_pool, checkpointer, mcp_client=None, a2a_client=None):
        if not callable(identity_resolver):
            raise WorkflowConfigurationError("LangGraph 需要服务端已验证身份解析器")
        self.delegate = delegate
        self.identity_resolver = identity_resolver
        self._app_pool = app_pool
        self._checkpointer = checkpointer
        self._mcp_client = mcp_client
        self._a2a_client = a2a_client

    def handle_message(self, **kwargs):
        if "tenant_id" in kwargs:
            raise PermissionError("tenant_id 只能由服务端身份上下文注入")
        tenant_id = self.identity_resolver()
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise PermissionError("服务端身份上下文缺少已验证 tenant_id")
        return self.delegate.handle_message(**kwargs, tenant_id=tenant_id.strip())

    def close(self) -> None:
        try:
            if self._a2a_client is not None:
                self._a2a_client.close()
        finally:
            try:
                if self._mcp_client is not None:
                    self._mcp_client.close()
            finally:
                self._checkpointer.close()
                self._app_pool.close()


def build_feature_flagged_agent_service(
    context: AgentContext, *, environ: Mapping[str, str] | None = None,
    identity_resolver: Callable[[], str] | None = None,
    router_config=None, orchestrator_config=None,
    mcp_client_factory: Callable[[Any], Any] | None = None,
    a2a_client_factory: Callable[[Any, Any], Any] | None = None,
    delegation_token_factory: Callable[[str, str], str] | None = None,
) -> DataTalkAgentService | VerifiedIdentityAgentService:
    """默认构造 Legacy；MCP／A2A 默认关闭，只有完整显式配置才启用。"""
    config = WorkflowFeatureConfig.from_environ(environ)
    legacy = build_default_agent_service(
        context, router_config=router_config, orchestrator_config=orchestrator_config
    )
    if config.engine == "legacy":
        return legacy
    if not callable(identity_resolver):
        raise WorkflowConfigurationError("LangGraph 需要服务端已验证身份解析器，当前 UI 不提供默认租户")

    # 可选依赖仅在显式启用时导入，Legacy 主环境无需安装 Checkpointer／MCP／A2A。
    from .a2a import A2AFeatureConfig, build_a2a_agent_registry, build_a2a_sync_client
    from .mcp import MCPFeatureConfig, build_mcp_agent_registry, build_mcp_sync_client
    from .postgres import AuthorizedPostgresSaver, WorkflowThreadStore, make_runtime_pool
    from .service import LangGraphAgentService

    app_pool = None
    checkpointer = None
    mcp_client = None
    a2a_client = None
    try:
        app_pool = make_runtime_pool(config.app_dsn or "", schema=config.schema or "")
        checkpointer = AuthorizedPostgresSaver.from_dsn(
            config.checkpoint_dsn or "", schema=config.schema or ""
        )
        registry = legacy.orchestrator.registry
        mcp_config = MCPFeatureConfig.from_environ(environ)
        a2a_config = A2AFeatureConfig.from_environ(environ)
        if mcp_config.enabled and a2a_config.enabled:
            raise WorkflowConfigurationError("同一 Metadata Node 不得同时启用本地 MCP 与远程 A2A 适配器")
        if a2a_config.enabled and delegation_token_factory is None and a2a_client_factory is None:
            raise WorkflowConfigurationError("A2A 显式启用时必须提供服务端受限委派令牌工厂")
        if mcp_config.enabled:
            mcp_client = (
                mcp_client_factory(mcp_config) if mcp_client_factory is not None
                else build_mcp_sync_client(mcp_config)
            )
            registry = build_mcp_agent_registry(context, registry, mcp_client)
        elif a2a_config.enabled:
            a2a_client = (
                a2a_client_factory(a2a_config, delegation_token_factory)
                if a2a_client_factory is not None
                else build_a2a_sync_client(a2a_config, delegation_token_factory)
            )
            registry = build_a2a_agent_registry(
                context, registry, a2a_client, fallback_enabled=a2a_config.fallback_enabled,
            )
        delegate = LangGraphAgentService(
            router=legacy.router,
            registry=registry,
            checkpointer=checkpointer,
            context_manager=context.context_manager,
            conversation_store=context.conversation_store,
            limits=orchestrator_config,
            thread_store=WorkflowThreadStore(app_pool),
        )
        return VerifiedIdentityAgentService(
            delegate, identity_resolver, app_pool=app_pool, checkpointer=checkpointer,
            mcp_client=mcp_client, a2a_client=a2a_client,
        )
    except Exception:
        if a2a_client is not None:
            a2a_client.close()
        if mcp_client is not None:
            mcp_client.close()
        if checkpointer is not None:
            checkpointer.close()
        if app_pool is not None:
            app_pool.close()
        raise


__all__ = [
    "APP_DSN_ENV", "CHECKPOINT_DSN_ENV", "ENGINE_ENV", "SCHEMA_ENV",
    "VerifiedIdentityAgentService", "WorkflowConfigurationError",
    "WorkflowFeatureConfig", "build_feature_flagged_agent_service",
]
