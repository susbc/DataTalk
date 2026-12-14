"""OIDC/JWT 验证与受限身份委派；不将 Agent Card 当作授权凭证。"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import jwt

from core.mcp_tools.errors import AUTH_REQUIRED, ToolFailure


class A2AAuthenticationError(PermissionError):
    pass


@dataclass(frozen=True)
class DelegationIdentity:
    user_subject: str
    service_subject: str
    tenant_id: str
    scopes: frozenset[str]
    task_id: str
    run_id: str
    jti: str
    expires_at: int
    audience: str
    issuer: str
    allowed_databases: frozenset[str] = field(default_factory=frozenset)
    allowed_tables: frozenset[str] = field(default_factory=frozenset)
    allowed_datasources: frozenset[str] = field(default_factory=frozenset)
    allow_global_graph_stats: bool = False

    @property
    def owner(self) -> str:
        """同一运行中的有效委派。令牌刷新和操作 ID 到远端 Task ID 的切换不改变所有者。"""
        binding = [
            "datatalk-delegation-v1", self.issuer, self.audience, self.tenant_id,
            self.user_subject, self.service_subject, self.run_id, sorted(self.scopes),
            sorted(self.allowed_databases), sorted(self.allowed_tables),
            sorted(self.allowed_datasources), self.allow_global_graph_stats,
        ]
        return hashlib.sha256(json.dumps(binding, separators=(",", ":")).encode()).hexdigest()


# 仅在线程上下文内传递当前令牌；不进入 Message、Task、Checkpoint 或日志。
_current_delegation_token: ContextVar[str | None] = ContextVar("datatalk_a2a_delegation", default=None)


def delegation_token_scope(token: str):
    """返回可复位的 ContextVar Token，供中间件使用。"""
    return _current_delegation_token, _current_delegation_token.set(token)


def reset_delegation_token(scope) -> None:
    var, token = scope
    var.reset(token)


def current_delegation_token() -> str:
    token = _current_delegation_token.get()
    if not token:
        raise ToolFailure(AUTH_REQUIRED, "MCP 调用缺少当前请求的受限委派令牌")
    return token


class RevocationStore:
    """线程安全的进程内撤销接口；生产部署应替换为共享撤销实现。"""

    def __init__(self):
        self._revoked: dict[str, int] = {}
        self._bindings: dict[str, tuple[str, str, int]] = {}
        self._lock = threading.Lock()

    def revoke(self, jti: str, expires_at: int) -> None:
        with self._lock:
            self._revoked[jti] = expires_at

    def is_revoked(self, jti: str) -> bool:
        now = int(time.time())
        with self._lock:
            self._revoked = {key: exp for key, exp in self._revoked.items() if exp > now}
            self._bindings = {
                key: binding for key, binding in self._bindings.items() if binding[2] > now
            }
            return jti in self._revoked

    def check_replay(self, jti: str, task_id: str, run_id: str, expires_at: int) -> bool:
        """同 JTI＋同 Task／Run 可用于断连恢复；跨 Task／Run 重放拒绝。"""
        now = int(time.time())
        with self._lock:
            self._bindings = {
                key: binding for key, binding in self._bindings.items() if binding[2] > now
            }
            previous = self._bindings.get(jti)
            if previous is not None:
                return previous[0] == task_id and previous[1] == run_id
            self._bindings[jti] = (task_id, run_id, expires_at)
            return True


class OIDCVerifier:
    """使用 OIDC Discovery/JWKS 验证真实签名、Issuer、Audience 和委派约束。"""

    def __init__(
        self, *, issuer: str, audience: str,
        jwks_provider: Callable[[], Mapping[str, Any]],
        required_scope: str = "metadata:read",
        revocation_store: RevocationStore | None = None,
        replay_store: RevocationStore | None = None,
        leeway_seconds: int = 5,
    ):
        self.issuer = issuer
        self.audience = audience
        self.required_scope = required_scope
        self._jwks_provider = jwks_provider
        self._revocations = revocation_store or RevocationStore()
        self._replay = replay_store or RevocationStore()
        self.leeway_seconds = leeway_seconds

    def revoke(self, identity: DelegationIdentity) -> None:
        self._revocations.revoke(identity.jti, identity.expires_at)

    def _key(self, token: str):
        try:
            kid = jwt.get_unverified_header(token).get("kid")
            keys = self._jwks_provider().get("keys") or []
            matches = [key for key in keys if key.get("kid") == kid]
            if len(matches) != 1:
                raise A2AAuthenticationError("JWKS 中没有唯一的签名密钥")
            return jwt.PyJWK.from_dict(matches[0]).key
        except A2AAuthenticationError:
            raise
        except Exception as exc:
            raise A2AAuthenticationError("OIDC 签名密钥解析失败") from exc

    def verify(self, token: str, *, task_id: str | None = None) -> DelegationIdentity:
        try:
            claims = jwt.decode(
                token, key=self._key(token), algorithms=["RS256", "ES256"],
                audience=self.audience, issuer=self.issuer,
                leeway=self.leeway_seconds,
                options={
                    "verify_signature": True, "verify_exp": True, "verify_iat": True,
                    "require": ["sub", "iss", "aud", "exp", "iat", "jti", "tenant_id", "task_id", "run_id", "act"],
                },
            )
        except jwt.PyJWTError as exc:
            raise A2AAuthenticationError(f"OIDC 令牌验证失败：{type(exc).__name__}") from exc
        actor = claims.get("act")
        if not isinstance(actor, dict) or not actor.get("sub"):
            raise A2AAuthenticationError("委派令牌缺少服务主体 act.sub")
        scopes = frozenset(str(claims.get("scope") or "").split())
        if self.required_scope not in scopes:
            raise A2AAuthenticationError("委派令牌缺少 Metadata QA 最小 Scope")
        values = [claims.get(name) for name in ("sub", "tenant_id", "task_id", "run_id", "jti")]
        if any(not isinstance(value, str) or not value or len(value) > 191 for value in values):
            raise A2AAuthenticationError("委派令牌的主体、租户、任务或 JTI 无效")
        if task_id is not None and claims["task_id"] != task_id:
            raise A2AAuthenticationError("委派令牌与 A2A Task 不匹配")
        if self._revocations.is_revoked(claims["jti"]):
            raise A2AAuthenticationError("委派令牌已撤销")
        if not self._replay.check_replay(
            claims["jti"], claims["task_id"], claims["run_id"], int(claims["exp"])
        ):
            raise A2AAuthenticationError("同一 JTI 不得跨 Task 或 Run 重放")
        def string_set(name: str) -> frozenset[str]:
            value = claims.get(name) or []
            if not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value):
                raise A2AAuthenticationError(f"委派声明 {name} 必须是字符串数组")
            return frozenset(value)

        return DelegationIdentity(
            user_subject=claims["sub"], service_subject=actor["sub"],
            tenant_id=claims["tenant_id"], scopes=scopes,
            task_id=claims["task_id"], run_id=claims["run_id"], jti=claims["jti"],
            expires_at=int(claims["exp"]), audience=self.audience, issuer=self.issuer,
            allowed_databases=string_set("allowed_databases"),
            allowed_tables=string_set("allowed_tables"),
            allowed_datasources=string_set("allowed_datasources"),
            allow_global_graph_stats=claims.get("allow_global_graph_stats") is True,
        )


def bearer_token(authorization: str) -> str:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise A2AAuthenticationError("缺少 Bearer 委派令牌")
    return token


class HTTPXJWKSProvider:
    """生产可配置的 OIDC Discovery/JWKS 提供器；仅允许 HTTPS。"""

    def __init__(self, issuer: str, *, timeout_seconds: float = 5.0):
        parsed = urlsplit(issuer)
        if parsed.scheme != "https":
            raise ValueError("生产 OIDC Issuer 必须使用 HTTPS")
        self.issuer = issuer.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def __call__(self):
        import httpx
        with httpx.Client(timeout=self.timeout_seconds, follow_redirects=False) as client:
            discovery = client.get(f"{self.issuer}/.well-known/openid-configuration")
            discovery.raise_for_status()
            metadata = discovery.json()
            if metadata.get("issuer") != self.issuer:
                raise A2AAuthenticationError("OIDC Discovery Issuer 不一致")
            jwks_uri = metadata.get("jwks_uri")
            if urlsplit(jwks_uri or "").scheme != "https":
                raise A2AAuthenticationError("OIDC JWKS URI 必须使用 HTTPS")
            response = client.get(jwks_uri)
            response.raise_for_status()
            return response.json()
