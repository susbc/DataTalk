"""MCP 身份、最小权限与测试令牌解析。

这里仅提供可测试的身份边界，不是企业 OIDC 或生产身份委派实现。
令牌只用于在服务端查找预置身份；客户端不能自行声明租户、权限或主体。
"""
from __future__ import annotations

import hmac
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol

from core.live_db.registry import is_remote_metadata_target_allowed

from .errors import AUTH_REQUIRED, DATABASE_SCOPE_REQUIRED, PERMISSION_DENIED, ToolFailure


@dataclass(frozen=True)
class Principal:
    subject: str
    kind: str
    tenant_id: str
    scopes: frozenset[str] = field(default_factory=frozenset)
    allowed_databases: frozenset[str] = field(default_factory=frozenset)
    allowed_tables: frozenset[str] = field(default_factory=frozenset)
    allowed_datasources: frozenset[str] = field(default_factory=frozenset)
    allow_global_graph_stats: bool = False

    def __post_init__(self) -> None:
        if self.kind not in {"user", "service"}:
            raise ValueError("主体类型必须是 user 或 service")
        for value in (self.subject, self.tenant_id):
            if not isinstance(value, str) or not value.strip() or len(value) > 191:
                raise ValueError("主体与租户必须是非空受限字符串")

    def permits(self, scope: str) -> bool:
        return scope in self.scopes

    def permits_database(self, database_id: str) -> bool:
        return "*" in self.allowed_databases or database_id in self.allowed_databases

    def permits_table(self, table: str) -> bool:
        return "*" in self.allowed_tables or table in self.allowed_tables

    def permits_datasource(self, datasource: str) -> bool:
        return "*" in self.allowed_datasources or datasource in self.allowed_datasources


@dataclass(frozen=True)
class RequestIdentity:
    """每次调用同时包含已验证用户和服务身份，二者不可互相替代。"""

    user: Principal
    service: Principal

    def __post_init__(self) -> None:
        if self.user.kind != "user" or self.service.kind != "service":
            raise ValueError("用户和服务身份顺序或类型错误")
        if self.user.tenant_id != self.service.tenant_id:
            raise ValueError("用户与服务身份租户不一致")

    @property
    def tenant_id(self) -> str:
        return self.user.tenant_id


class IdentityResolver(Protocol):
    def resolve(self, request_context: Any, *, transport: str) -> RequestIdentity: ...


class AuthorizationPolicy(Protocol):
    def authorize(self, identity: RequestIdentity, spec: Any, arguments: Mapping[str, Any]) -> None: ...


class StaticAuthorizationPolicy:
    """确定性最小权限策略；具体表和数据源权限仍在领域适配层再次过滤。"""

    @staticmethod
    def allows_discovery(identity: RequestIdentity, spec: Any) -> bool:
        return identity.user.permits(spec.scope) and identity.service.permits(spec.scope)

    DATABASE_SCOPED_TOOLS = frozenset({
        "list_tables", "get_table_schema", "search_columns",
    })

    def authorize(self, identity: RequestIdentity, spec: Any, arguments: Mapping[str, Any]) -> None:
        if not identity.user.permits(spec.scope) or not identity.service.permits(spec.scope):
            raise ToolFailure(PERMISSION_DENIED, "用户或服务身份缺少该工具权限")
        database_id = arguments.get("database_id")
        graph_query = spec.name in {"get_table_relations", "get_lineage"}
        if graph_query and "database_id" not in arguments:
            # 兼容原有全局查询，但仅限用户和服务双方都有全库授权。
            if not all("*" in principal.allowed_databases for principal in (identity.user, identity.service)):
                raise ToolFailure(DATABASE_SCOPE_REQUIRED, "查询图谱关系必须指定授权知识库")
        elif spec.name in self.DATABASE_SCOPED_TOOLS or graph_query:
            if not isinstance(database_id, str) or not database_id.strip():
                raise ToolFailure(DATABASE_SCOPE_REQUIRED, "MCP 元数据调用必须显式指定逻辑数据库连接")
            if graph_query and database_id.strip().lower().startswith("live:"):
                raise ToolFailure(PERMISSION_DENIED, "活体数据库不支持图谱关系查询")
            if not is_remote_metadata_target_allowed(database_id, column_search=spec.name == "search_columns"):
                raise ToolFailure(PERMISSION_DENIED, "此活体数据库操作仅支持本地 SQL 对话")
            if not identity.user.permits_database(database_id) or not identity.service.permits_database(database_id):
                raise ToolFailure(PERMISSION_DENIED, "逻辑数据库连接不在授权范围内")
        if spec.name in {"get_semantic_snapshot", "search_few_shot", "search_business_terms"}:
            datasource = arguments.get("datasource")
            if not isinstance(datasource, str) or not datasource:
                raise ToolFailure(PERMISSION_DENIED, "检索或语义调用必须指定授权数据源")
            if not identity.user.permits_datasource(datasource) or not identity.service.permits_datasource(datasource):
                raise ToolFailure(PERMISSION_DENIED, "语义数据源不在授权范围内")
        if spec.name == "get_graph_stats" and not (
            identity.user.allow_global_graph_stats and identity.service.allow_global_graph_stats
        ):
            raise ToolFailure(PERMISSION_DENIED, "未授权访问全局图谱统计")


class TestTokenIdentityResolver:
    __test__ = False  # 避免 pytest 将领域类误判为测试容器。

    """服务端预置测试令牌解析器，仅用于开发／自动化测试。

    Stdio 令牌位于 JSON-RPC `_meta`，HTTP 令牌只从 Authorization 头读取。
    请求中的 subject、tenant_id、scopes 等自声明字段一律忽略。
    """

    def __init__(self, identities_by_token: Mapping[str, RequestIdentity]):
        self._identities = dict(identities_by_token)
        if not self._identities or any(not token for token in self._identities):
            raise ValueError("测试身份解析器至少需要一个非空测试令牌")

    @staticmethod
    def _datatalk_meta(request_context: Any) -> dict[str, Any]:
        meta = getattr(request_context, "meta", None)
        if meta is None:
            return {}
        raw = meta.model_dump(by_alias=True, exclude_none=True) if hasattr(meta, "model_dump") else dict(meta)
        value = raw.get("datatalk") or {}
        return value if isinstance(value, dict) else {}

    def resolve(self, request_context: Any, *, transport: str) -> RequestIdentity:
        if request_context is None:
            raise ToolFailure(AUTH_REQUIRED, "缺少 MCP 请求身份上下文")
        if transport == "streamable-http":
            request = getattr(request_context, "request", None)
            headers = getattr(request, "headers", {}) or {}
            authorization = headers.get("authorization", "")
            scheme, _, token = authorization.partition(" ")
            if scheme.lower() != "bearer" or not token:
                raise ToolFailure(AUTH_REQUIRED, "缺少 Bearer 身份凭据")
        elif transport == "stdio":
            token = self._datatalk_meta(request_context).get("access_token", "")
        else:
            raise ToolFailure(AUTH_REQUIRED, "未知 MCP 传输无法解析身份")
        if not isinstance(token, str):
            raise ToolFailure(AUTH_REQUIRED, "身份凭据格式无效")
        for expected, identity in self._identities.items():
            if hmac.compare_digest(token, expected):
                return identity
        raise ToolFailure(AUTH_REQUIRED, "身份凭据无效")


def trace_from_context(request_context: Any) -> str | None:
    """从请求 `_meta` 读取 Trace；身份字段与 Trace 字段严格分离。"""
    try:
        value = TestTokenIdentityResolver._datatalk_meta(request_context).get("trace_id")
    except (AttributeError, TypeError, ValueError):
        return None
    return value if isinstance(value, str) else None


def span_from_context(request_context: Any) -> str | None:
    try:
        value = TestTokenIdentityResolver._datatalk_meta(request_context).get("span_id")
    except (AttributeError, TypeError, ValueError):
        return None
    return value if isinstance(value, str) else None
