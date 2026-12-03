"""E3 测试专用独立 A2A 进程：真实 PostgreSQL TaskStore 与 SIGKILL 故障注入。

严禁用作生产入口；领域数据使用确定性测试夹具，OIDC 只接收测试公钥 JWKS。
"""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.a2a_agents.operations import postgres_task_stores
from core.a2a_agents.security import OIDCVerifier
from core.a2a_agents.server import build_metadata_a2a_application, owner_from_context
from core.agents.base import AgentContext
from core.agents.metadata_qa import MetadataQAAgent
from tests.e2.test_e2_2_metadata_graph import FakeMetadata


class FaultMetadataAgent(MetadataQAAgent):
    def execute(self, agent_input):
        marker = os.environ.get("E3_TEST_DOMAIN_MARKER", "")
        if marker:
            Path(marker).write_text(str(os.getpid()), encoding="utf-8")
        time.sleep(float(os.environ.get("E3_TEST_DOMAIN_DELAY", "5")))
        return super().execute(agent_input)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--schema", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    jwks = json.loads(os.environ["E3_TEST_JWKS"])
    issuer = os.environ.get("E3_TEST_ISSUER", "https://oidc.datatalk.test")
    verifier = OIDCVerifier(
        issuer=issuer, audience="metadata_qa_agent", jwks_provider=lambda: jwks,
    )
    engine, store_type, operations = postgres_task_stores(args.dsn, schema=args.schema)
    tasks = store_type(
        engine, table_name="datatalk_a2a_tasks", owner_resolver=owner_from_context,
    )
    agent = FaultMetadataAgent(AgentContext(metadata_service=FakeMetadata()))
    app = build_metadata_a2a_application(
        agent, base_url=f"http://127.0.0.1:{args.port}", verifier=verifier,
        task_store=tasks, operation_store=operations, timeout_seconds=30,
    )
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
