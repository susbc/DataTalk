"""独立 Metadata QA A2A Server；业务查询仅通过 OIDC 委派访问 E2 MCP。"""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.a2a_agents.deployment import (
    A2A_MCP_URL_ENV, build_mcp_backed_metadata_agent, oidc_verifier_from_environ,
)
from core.a2a_agents.operations import postgres_task_stores
from core.a2a_agents.server import build_metadata_a2a_application, owner_from_context

A2A_POSTGRESQL_DSN_ENV = "DATATALK_A2A_POSTGRESQL_DSN"
A2A_POSTGRESQL_SCHEMA_ENV = "DATATALK_A2A_POSTGRESQL_SCHEMA"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--public-url", default="", help="Agent Card 对外基础 URL")
    parser.add_argument("--timeout-seconds", type=float, default=10.0)
    args = parser.parse_args()
    mcp_url = os.environ.get(A2A_MCP_URL_ENV, "").strip()
    if not mcp_url:
        raise RuntimeError(f"独立 Metadata Agent 必须配置 {A2A_MCP_URL_ENV}")
    public_url = args.public_url.rstrip("/") or f"http://{args.host}:{args.port}"
    dsn = os.environ.get(A2A_POSTGRESQL_DSN_ENV, "").strip()
    loopback = urlsplit(public_url).hostname in {"127.0.0.1", "localhost", "::1"}
    if not loopback and not dsn:
        raise RuntimeError("非本机独立服务必须配置 PostgreSQL TaskStore，禁止以内存存储运行")
    task_store = operation_store = None
    if dsn:
        engine, store_type, operation_store = postgres_task_stores(
            dsn, schema=os.environ.get(A2A_POSTGRESQL_SCHEMA_ENV, "").strip() or None,
        )
        task_store = store_type(
            engine, table_name="datatalk_a2a_tasks", owner_resolver=owner_from_context,
        )
    agent, mcp_client = build_mcp_backed_metadata_agent(
        mcp_url, timeout_seconds=args.timeout_seconds,
    )
    app = build_metadata_a2a_application(
        agent, base_url=public_url, verifier=oidc_verifier_from_environ(),
        task_store=task_store, operation_store=operation_store,
        timeout_seconds=args.timeout_seconds,
    )
    try:
        import uvicorn
        uvicorn.run(app, host=args.host, port=args.port)
    finally:
        mcp_client.close()


if __name__ == "__main__":
    main()
