"""E3 本地 OIDC 与真实 HTTP 服务测试工具；不代表企业 IdP 已接入。"""
from __future__ import annotations

import json
import socket
import threading
import time
import uuid
from contextlib import contextmanager

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from core.a2a_agents.security import OIDCVerifier


class LocalOIDC:
    def __init__(self):
        self.issuer = "https://oidc.datatalk.test"
        self.audience = "metadata_qa_agent"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "e3-local-key-1"
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        public.update({"kid": self.kid, "use": "sig", "alg": "RS256"})
        self.jwks = {"keys": [public]}

    def verifier(self, **kwargs) -> OIDCVerifier:
        return OIDCVerifier(
            issuer=self.issuer, audience=self.audience,
            jwks_provider=lambda: self.jwks, **kwargs,
        )

    def issue(
        self, task_id: str, run_id: str, *, tenant="tenant-a", user="user-a",
        service="langgraph-metadata-node", scope="metadata:read", expires_in=120,
        audience=None, issuer=None, jti=None, databases=None, tables=None,
        datasources=None, global_stats=False,
    ) -> str:
        now = int(time.time())
        return jwt.encode({
            "iss": issuer or self.issuer, "aud": audience or self.audience,
            "sub": user, "act": {"sub": service}, "tenant_id": tenant,
            "scope": scope, "task_id": task_id, "run_id": run_id,
            "allowed_databases": list(databases if databases is not None else {"db-1"}),
            "allowed_tables": list(tables if tables is not None else {"*"}),
            "allowed_datasources": list(datasources if datasources is not None else set()),
            "allow_global_graph_stats": global_stats,
            "iat": now, "nbf": now - 1, "exp": now + expires_in,
            "jti": jti or uuid.uuid4().hex,
        }, self.key, algorithm="RS256", headers={"kid": self.kid})


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def running_uvicorn(app, *, port: int | None = None):
    import uvicorn

    port = port or free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10
    try:
        while time.monotonic() < deadline:
            if not thread.is_alive():
                raise RuntimeError("A2A HTTP Server 未保持运行")
            try:
                if httpx.get(f"{base_url}/health", timeout=0.2).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        else:
            raise RuntimeError("A2A HTTP Server 健康检查超时")
        yield base_url, server
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        if thread.is_alive():
            raise RuntimeError("A2A HTTP Server 未能停止")
