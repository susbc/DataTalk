"""把已验证 OIDC 委派映射为 E2 MCP 的用户／服务双身份。"""
from __future__ import annotations

from core.mcp_tools.errors import AUTH_REQUIRED, ToolFailure
from core.mcp_tools.security import Principal, RequestIdentity, TestTokenIdentityResolver

from .security import A2AAuthenticationError, OIDCVerifier, bearer_token


class OIDCIdentityResolver:
    """MCP 服务端重新验签和授权，不信任 A2A 传入的自报身份字段。"""

    def __init__(self, verifier: OIDCVerifier):
        self.verifier = verifier

    def resolve(self, request_context, *, transport: str) -> RequestIdentity:
        try:
            if transport == "streamable-http":
                request = getattr(request_context, "request", None)
                headers = getattr(request, "headers", {}) or {}
                token = bearer_token(headers.get("authorization", ""))
            elif transport == "stdio":
                token = TestTokenIdentityResolver._datatalk_meta(request_context).get("access_token", "")
                if not token:
                    raise A2AAuthenticationError("缺少 Stdio 委派令牌")
            else:
                raise A2AAuthenticationError("未知 MCP 传输")
            identity = self.verifier.verify(token)
        except A2AAuthenticationError as exc:
            raise ToolFailure(AUTH_REQUIRED, "MCP OIDC 委派验证失败") from exc
        common = dict(
            tenant_id=identity.tenant_id, scopes=identity.scopes,
            allowed_databases=identity.allowed_databases,
            allowed_tables=identity.allowed_tables,
            allowed_datasources=identity.allowed_datasources,
            allow_global_graph_stats=identity.allow_global_graph_stats,
        )
        return RequestIdentity(
            user=Principal(identity.user_subject, "user", **common),
            service=Principal(identity.service_subject, "service", **common),
        )
