"""E1 Legacy／LangGraph 同场景真实 Agent 延迟对比；不包含外部 LLM 网络耗时。"""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import importlib.metadata
import json
import math
import os
import statistics
import sys
import time
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents.base import AgentContext
from core.agents.dialect_converter import DialectConversionAgent
from core.agents.fallback import FallbackAgent
from core.agents.metadata_qa import MetadataQAAgent
from core.agents.orchestrator import Orchestrator
from core.agents.registry import AgentRegistry
from core.agents.router import RouterAgent
from core.agents.service import DataTalkAgentService
from core.agents.sql_generation import SQLGenerationAgent
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.conversation.context_manager import ConversationContextManager
from core.metadata.service import MetadataService
from core.workflow.postgres import AuthorizedPostgresSaver, WorkflowThreadStore, make_runtime_pool
from core.workflow.service import LangGraphAgentService
from scripts.e1.fault_worker import role_dsn
from scripts.e1.run_fault_injection import prepare_schema
from tests.e1.test_e1_2 import FakeNeo4jClient

SCENARIOS = [
    ("metadata_qa", "当前数据库有多少张表？"),
    ("sql_generation", "查询最近 7 天订单数量"),
    ("sql_optimization", "帮我优化这段 SQL：SELECT * FROM users"),
    ("dialect_conversion", "把这段 Hive SQL 转换成 MySQL：SELECT id FROM users"),
]
SQL_RESULT = {
    "sql": "SELECT COUNT(*) FROM orders", "status": "success",
    "validation": {"valid": True}, "allowed_tables": ["orders"], "history_id": 1,
}


def make_components(directory: Path):
    manager = ConversationContextManager(str(directory / "context.db"))
    generator = Mock()
    generator.generate_sql.side_effect = lambda *args, **kwargs: deepcopy(SQL_RESULT)
    generator.sql_chain.dialect = "mysql"
    neo4j = FakeNeo4jClient()
    context = AgentContext(
        llm=None, neo4j_client=neo4j, metadata_service=MetadataService(neo4j_client=neo4j),
        sql_generator=generator, context_manager=manager,
    )
    registry = AgentRegistry()
    for agent in (
        MetadataQAAgent(context), SQLGenerationAgent(context), SQLOptimizationAgent(context),
        DialectConversionAgent(context), FallbackAgent(context),
    ):
        registry.register(agent)
    return context, registry, manager


def percentile95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * 0.95) - 1)]


def metrics(samples: list[float]) -> dict:
    return {
        "samples": len(samples), "median_ms": statistics.median(samples),
        "p95_ms": percentile95(samples), "mean_ms": statistics.fmean(samples),
        "min_ms": min(samples), "max_ms": max(samples),
    }


def compare(legacy: dict, langgraph: dict) -> dict:
    result = {}
    for metric in ("median_ms", "p95_ms", "mean_ms"):
        absolute = langgraph[metric] - legacy[metric]
        result[f"{metric}_absolute_change"] = absolute
        result[f"{metric}_relative_change_percent"] = (
            absolute / legacy[metric] * 100 if legacy[metric] else None
        )
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dsn", default=os.environ.get("E1_POSTGRESQL_DSN", ""))
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--output", default=str(ROOT / "docs/e1/performance-comparison.json"))
    args = parser.parse_args()
    if not args.dsn:
        raise SystemExit("需要 --dsn 或 E1_POSTGRESQL_DSN")
    if args.samples < 5 or args.warmup < 1:
        raise SystemExit("samples 至少为 5，warmup 至少为 1")

    schema = f"e1_perf_{uuid.uuid4().hex[:10]}"
    prepare_schema(args.dsn, schema)
    admin = psycopg.connect(args.dsn, autocommit=True)
    app_pool = make_runtime_pool(role_dsn(args.dsn, "datatalk_e1_app"), schema=schema)
    saver = AuthorizedPostgresSaver.from_dsn(
        role_dsn(args.dsn, "datatalk_e1_checkpoint"), schema=schema
    )
    work_dir = ROOT / ".tmp" / "e1-performance" / uuid.uuid4().hex
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        legacy_context, legacy_registry, legacy_manager = make_components(work_dir / "legacy")
        lang_context, lang_registry, lang_manager = make_components(work_dir / "langgraph")
        legacy = DataTalkAgentService(
            router=RouterAgent(llm=None),
            orchestrator=Orchestrator(registry=legacy_registry, context=legacy_context),
            context_manager=legacy_manager,
        )
        langgraph = LangGraphAgentService(
            router=RouterAgent(llm=None), registry=lang_registry, checkpointer=saver,
            context_manager=lang_manager, thread_store=WorkflowThreadStore(app_pool),
        )
        measurements = {
            name: {"legacy": [], "langgraph": []} for name, _ in SCENARIOS
        }
        response_statuses = {name: {"legacy": set(), "langgraph": set()} for name, _ in SCENARIOS}

        def invoke(engine: str, name: str, query: str, sequence: str):
            conversation_id = f"perf-{engine}-{name}-{sequence}-{uuid.uuid4().hex}"
            kwargs = dict(
                user_query=query, conversation_id=conversation_id,
                message_id=f"message-{uuid.uuid4().hex}", session_id="performance",
            )
            started = time.perf_counter()
            if engine == "legacy":
                response = legacy.handle_message(**kwargs)
            else:
                response = langgraph.handle_message(**kwargs, tenant_id="tenant-performance")
            elapsed_ms = (time.perf_counter() - started) * 1000
            response_statuses[name][engine].add(response.status.value)
            assert response.status.value == "completed", response.to_dict()
            return elapsed_ms

        for name, query in SCENARIOS:
            for index in range(args.warmup):
                invoke("legacy", name, query, f"warmup-{index}")
                invoke("langgraph", name, query, f"warmup-{index}")
            for index in range(args.samples):
                order = ("legacy", "langgraph") if index % 2 == 0 else ("langgraph", "legacy")
                for engine in order:
                    measurements[name][engine].append(invoke(engine, name, query, f"sample-{index}"))

        scenario_results = []
        for name, _ in SCENARIOS:
            legacy_metrics = metrics(measurements[name]["legacy"])
            langgraph_metrics = metrics(measurements[name]["langgraph"])
            scenario_results.append({
                "scenario": name, "legacy": legacy_metrics, "langgraph": langgraph_metrics,
                "change": compare(legacy_metrics, langgraph_metrics),
                "legacy_statuses": sorted(response_statuses[name]["legacy"]),
                "langgraph_statuses": sorted(response_statuses[name]["langgraph"]),
            })
        all_legacy = [v for name, _ in SCENARIOS for v in measurements[name]["legacy"]]
        all_langgraph = [v for name, _ in SCENARIOS for v in measurements[name]["langgraph"]]
        overall_legacy = metrics(all_legacy)
        overall_langgraph = metrics(all_langgraph)
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "method": "同一进程、相同真实 Agent 类型和输入；独立会话、ContextManager、Agent 实例；奇偶样本交替执行顺序",
            "scope": "测量进程内编排与真实 PostgreSQL Checkpoint 开销。SQLGenerator 使用确定性 Mock，不包含 LLM／外部网络耗时；Metadata QA、SQL Optimization、Dialect Conversion 使用现有领域模块",
            "checkpoint": "AuthorizedPostgresSaver + 真实 PostgreSQL + 独立应用／Checkpoint 运行角色 + 每次操作 tenant 归属校验",
            "warmup_per_engine_scenario": args.warmup, "timed_samples_per_engine_scenario": args.samples,
            "versions": {
                "python": os.sys.version.split()[0],
                "langgraph": importlib.metadata.version("langgraph"),
                "langgraph-checkpoint-postgres": importlib.metadata.version("langgraph-checkpoint-postgres"),
            },
            "overall": {
                "legacy": overall_legacy, "langgraph": overall_langgraph,
                "change": compare(overall_legacy, overall_langgraph),
            },
            "scenarios": scenario_results,
            "raw_measurements_ms": measurements,
        }
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"output": str(output), "overall": report["overall"]}, ensure_ascii=False))
        return 0
    finally:
        saver.close()
        app_pool.close()
        admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        admin.close()


if __name__ == "__main__":
    raise SystemExit(main())
