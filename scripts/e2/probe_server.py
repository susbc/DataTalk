"""E2.1 真实传输探针；不属于默认业务工具清单。"""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.mcp_tools.runtime import AsyncToolGateway, ToolGateway
from core.mcp_tools.security import Principal, RequestIdentity, StaticAuthorizationPolicy, TestTokenIdentityResolver
from core.mcp_tools.server import DataTalkMCPServer
from core.mcp_tools.spec import DomainResult, ToolRegistry, ToolSpec


def identity() -> RequestIdentity:
    common = dict(
        tenant_id="tenant-e2-probe", scopes=frozenset({"probe:read"}),
        allowed_databases=frozenset({"*"}), allowed_tables=frozenset({"*"}),
        allowed_datasources=frozenset({"*"}),
    )
    return RequestIdentity(
        user=Principal(subject="probe-user", kind="user", **common),
        service=Principal(subject="probe-service", kind="service", **common),
    )


def probe(arguments, request_identity):
    value = arguments["value"]
    if value == "slow":
        time.sleep(0.2)
    return DomainResult(
        data={
            "value": value, "tenant_id": request_identity.tenant_id,
            "user_subject": request_identity.user.subject,
            "service_subject": request_identity.service.subject,
        },
        source="probe", updated_at=1700000000.0, is_complete=True,
        snapshot_id="probe-v1",
    )


def build_server(transport: str, port: int) -> DataTalkMCPServer:
    spec = ToolSpec(
        name="contract_probe", domain="test", description="E2 契约探针", scope="probe:read",
        input_schema={
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object", "additionalProperties": False,
            "properties": {"value": {"type": "string", "minLength": 1, "maxLength": 100}},
            "required": ["value"],
        },
        data_schema={
            "type": "object", "additionalProperties": False,
            "properties": {
                "value": {"type": "string"}, "tenant_id": {"type": "string"},
                "user_subject": {"type": "string"}, "service_subject": {"type": "string"},
            },
            "required": ["value", "tenant_id", "user_subject", "service_subject"],
        },
        handler=probe, timeout_seconds=0.05, max_concurrency=1,
    )
    registry = ToolRegistry([spec], enabled_tools={"contract_probe"})
    token = os.environ.get("E2_TEST_TOKEN", "e2-test-only-token")
    resolver = TestTokenIdentityResolver({token: identity()})
    return DataTalkMCPServer(
        AsyncToolGateway(ToolGateway(registry, StaticAuthorizationPolicy())),
        resolver, port=port,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    build_server(args.transport, args.port).run(args.transport)
