"""E3 持久 Streamable HTTP 的 Direct／LangGraph／A2A＋MCP 延迟实测。"""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import importlib.metadata
import json
import math
import platform
import statistics
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from langgraph.checkpoint.memory import InMemorySaver

from core.a2a_agents.client import AsyncMetadataA2AClient, SyncMetadataA2AClient
from core.a2a_agents.deployment import (
    build_mcp_backed_metadata_agent, build_oidc_mcp_server, mcp_streamable_http_application,
)
from core.a2a_agents.registry import RemoteAgentRegistration, RemoteAgentRegistry
from core.a2a_agents.remote_agent import RemoteMetadataQAAgent
from core.a2a_agents.server import AGENT_VERSION, build_metadata_a2a_application
from core.agents.base import AgentContext, AgentInput
from core.agents.metadata_qa import MetadataQAAgent
from core.agents.registry import AgentRegistry
from core.agents.router import RouteResult
from core.mcp_tools.services import DomainServices
from core.workflow.graph import DataTalkWorkflowRunner
from core.workflow.state import build_initial_state
from tests.e2.test_e2_2_metadata_graph import FakeMetadata
from tests.e3.helpers import LocalOIDC, running_uvicorn


class StaticRouter:
    def route(self, user_query, context_snapshot=None, recent_messages=""):
        return RouteResult(
            intent="metadata_qa", confidence=1.0, agent="metadata_qa_agent",
            action="table_schema", parameters={"database_id": "db-1", "table_names": ["orders"]},
        )


def percentile(samples: list[float], quantile: float) -> float:
    ordered = sorted(samples)
    return ordered[max(0, math.ceil(len(ordered) * quantile) - 1)]


def summarize(samples: list[float]) -> dict:
    return {
        "samples": len(samples),
        "p50_ms_nearest_rank": round(percentile(samples, 0.50), 3),
        "p95_ms_nearest_rank": round(percentile(samples, 0.95), 3),
        "p99_ms_nearest_rank": round(percentile(samples, 0.99), 3),
        "median_ms": round(statistics.median(samples), 3),
        "mean_ms": round(statistics.fmean(samples), 3),
        "min_ms": round(min(samples), 3),
        "max_ms": round(max(samples), 3),
        "raw_ms": [round(value, 3) for value in samples],
    }


def agent_input(sequence: str) -> AgentInput:
    return AgentInput(
        user_query="orders 表有哪些字段？", conversation_id=f"e3-perf-{sequence}",
        message_id=f"message-{sequence}", intent="metadata_qa",
        parameters={"action": "table_schema", "database_id": "db-1", "table_names": ["orders"]},
    )


def state(sequence: str):
    return build_initial_state(
        user_query="orders 表有哪些字段？", conversation_id=f"e3-perf-{sequence}",
        message_id=f"message-{sequence}", tenant_id="tenant-a",
        thread_id=f"thread-{sequence}", run_id=f"run-{sequence}",
    )


def registry_with(agent) -> AgentRegistry:
    registry = AgentRegistry()
    registry.register(agent)
    return registry


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--output", default=str(ROOT / "docs/e3/performance-comparison.json"))
    args = parser.parse_args()
    if args.samples < 10 or args.warmup < 1:
        raise SystemExit("samples 至少为 10，warmup 至少为 1")

    oidc = LocalOIDC()
    domain = FakeMetadata()
    direct_agent = MetadataQAAgent(AgentContext(metadata_service=domain))
    local_runner = DataTalkWorkflowRunner(
        router=StaticRouter(), registry=registry_with(direct_agent), checkpointer=InMemorySaver(),
    )
    mcp_server = build_oidc_mcp_server(
        DomainServices(metadata_service=domain), oidc.verifier(),
        host="127.0.0.1", port=0,
    )
    remote_agent = None
    a2a_client = None
    mcp_client = None
    try:
        with running_uvicorn(mcp_streamable_http_application(mcp_server)) as (mcp_base, mcp_http):
            remote_agent, mcp_client = build_mcp_backed_metadata_agent(f"{mcp_base}/mcp")
            a2a_app = build_metadata_a2a_application(
                remote_agent, base_url="http://127.0.0.1", verifier=oidc.verifier(),
            )
            with running_uvicorn(a2a_app) as (a2a_base, a2a_http):
                a2a_app.state.agent_card.supported_interfaces[0].url = f"{a2a_base}/rpc"
                discovery = RemoteAgentRegistry({
                    "metadata_qa_agent": RemoteAgentRegistration(
                        "metadata_qa_agent", a2a_base, AGENT_VERSION,
                    )
                })
                a2a_client = SyncMetadataA2AClient(AsyncMetadataA2AClient(
                    discovery, lambda task, run: oidc.issue(task, run), recovery_timeout_seconds=3,
                ))
                remote_runner = DataTalkWorkflowRunner(
                    router=StaticRouter(),
                    registry=registry_with(RemoteMetadataQAAgent(AgentContext(), a2a_client)),
                    checkpointer=InMemorySaver(),
                )

                def invoke(path: str, sequence: str):
                    started = time.perf_counter()
                    if path == "direct_agent":
                        response = direct_agent.execute(agent_input(sequence))
                    elif path == "langgraph_local":
                        response = local_runner.invoke(state(sequence))
                    else:
                        response = remote_runner.invoke(state(sequence))
                    elapsed = (time.perf_counter() - started) * 1000
                    assert response.status.value == "completed", response.to_dict()
                    assert response.data["columns"][0]["name"] == "amount"
                    if path == "a2a_mcp_http":
                        assert response.diagnostics["a2a"]["transport"] == "JSONRPC"
                    return elapsed

                paths = ("direct_agent", "langgraph_local", "a2a_mcp_http")
                for path in paths:
                    for index in range(args.warmup):
                        invoke(path, f"warmup-{path}-{index}-{uuid.uuid4().hex}")
                measurements = {path: [] for path in paths}
                for index in range(args.samples):
                    # 轮换测量顺序，降低固定执行顺序造成的温漂偏差。
                    order = paths[index % len(paths):] + paths[:index % len(paths)]
                    for path in order:
                        measurements[path].append(
                            invoke(path, f"sample-{path}-{index}-{uuid.uuid4().hex}")
                        )
                    assert mcp_http.started and not mcp_http.should_exit
                    assert a2a_http.started and not a2a_http.should_exit

                report = {
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "unit": "ms", "warmup_per_path": args.warmup,
                    "timed_samples_per_path": args.samples,
                    "measurement": "本机同步串行墙钟时间；P50/P95/P99 均使用 nearest-rank；各路径按样本轮换执行顺序",
                    "scope": "确定性 Metadata 领域夹具；隔离 Agent、LangGraph、A2A 和 MCP 协议开销；不含 LLM、真实 Neo4j／PostgreSQL 网络或 PostgreSQL Checkpoint",
                    "deployment": {
                        "mcp_transport": "streamable-http",
                        "mcp_persistent_server": True,
                        "a2a_transport": "JSONRPC + SSE",
                        "a2a_persistent_server": True,
                        "new_server_process_per_sample": False,
                        "new_mcp_session_and_initialize_per_sample": True,
                        "a2a_http_client_reused": True,
                        "checkpoint": "InMemorySaver",
                        "note": "两个服务由同一测试进程中的独立持续 HTTP Server 承载；不是生产集群或独立容器性能验收",
                    },
                    "versions": {
                        "python": platform.python_version(),
                        "platform": platform.platform(),
                        "a2a-sdk": importlib.metadata.version("a2a-sdk"),
                        "mcp": importlib.metadata.version("mcp"),
                        "langgraph": importlib.metadata.version("langgraph"),
                    },
                    "paths": {path: summarize(measurements[path]) for path in paths},
                }
                baseline = report["paths"]["direct_agent"]
                local = report["paths"]["langgraph_local"]
                for name, current in (("langgraph_local", local), ("a2a_mcp_http", report["paths"]["a2a_mcp_http"])):
                    current["delta_vs_direct_agent"] = {
                        metric: round(current[metric] - baseline[metric], 3)
                        for metric in ("p50_ms_nearest_rank", "p95_ms_nearest_rank", "p99_ms_nearest_rank")
                    }
                report["paths"]["a2a_mcp_http"]["delta_vs_langgraph_local"] = {
                    metric: round(report["paths"]["a2a_mcp_http"][metric] - local[metric], 3)
                    for metric in ("p50_ms_nearest_rank", "p95_ms_nearest_rank", "p99_ms_nearest_rank")
                }
                output = Path(args.output)
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(json.dumps({
                    "output": str(output),
                    "paths": {
                        name: {key: value for key, value in values.items() if key != "raw_ms"}
                        for name, values in report["paths"].items()
                    },
                }, ensure_ascii=False))
                return 0
    finally:
        if a2a_client is not None:
            a2a_client.close()
        if mcp_client is not None:
            mcp_client.close()


if __name__ == "__main__":
    raise SystemExit(main())
