"""E2 测试身份与装配工具；不代表生产认证。"""
from __future__ import annotations

from core.mcp_tools.runtime import ToolGateway
from core.mcp_tools.security import Principal, RequestIdentity, StaticAuthorizationPolicy

ALL_SCOPES = frozenset({"metadata:read", "graph:read", "sql:validate", "retrieval:read"})


def make_identity(*, scopes=ALL_SCOPES, databases=frozenset({"*"}),
                  tables=frozenset({"*"}), datasources=frozenset({"*"}),
                  tenant="tenant-e2", global_stats=True) -> RequestIdentity:
    common = dict(
        tenant_id=tenant, scopes=frozenset(scopes), allowed_databases=frozenset(databases),
        allowed_tables=frozenset(tables), allowed_datasources=frozenset(datasources),
        allow_global_graph_stats=global_stats,
    )
    return RequestIdentity(
        user=Principal("e2-user", "user", **common),
        service=Principal("e2-service", "service", **common),
    )


def make_gateway(specs, *, enabled=None, identity_policy=None):
    from core.mcp_tools.spec import ToolRegistry
    enabled = {spec.name for spec in specs} if enabled is None else set(enabled)
    return ToolGateway(
        ToolRegistry(specs, enabled_tools=enabled), identity_policy or StaticAuthorizationPolicy()
    )
