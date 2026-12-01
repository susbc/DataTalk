"""对真实 PostgreSQL 目标库执行只读方言转换与优化联调。

用法：
    TARGET_DATABASE_URL='postgresql://...' .venv/bin/python \
        scripts/verify_postgresql_live.py --output docs/postgresql-live-results.json

安全约束：
- 连接串仅从环境变量读取，不写入结果文件。
- 会话强制只读，并设置语句/锁/空闲事务超时。
- 不创建表、不写入数据；性能数据来自 generate_series 临时结果集。
- 每个转换候选先经第二阶段 Agent 静态检查，再执行 EXPLAIN 和只读查询。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List

import psycopg2

sys.path.insert(0, str(Path(__file__).parents[1]))

from core.agents.base import AgentContext, AgentInput
from core.agents.dialect_converter import DialectConversionAgent
from core.agents.sql_optimizer import SQLOptimizationAgent


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return str(value)


def _safe_error(exc: Exception, secret: str) -> str:
    text = str(exc).replace(secret, "<redacted-database-url>")
    return re.sub(r"postgres(?:ql)?://[^\s@]+@", "postgresql://<redacted>@", text)


def _rows(cursor, sql: str, max_rows: int = 30) -> List[Dict[str, Any]]:
    cursor.execute(sql)
    columns = [item.name for item in cursor.description or []]
    return [
        {key: _jsonable(value) for key, value in zip(columns, row)}
        for row in cursor.fetchmany(max_rows)
    ]


def _explain(cursor, sql: str, *, analyze: bool = False) -> Dict[str, Any]:
    options = ["COSTS TRUE", "FORMAT JSON"]
    if analyze:
        options.extend(["ANALYZE TRUE", "TIMING OFF"])
    cursor.execute(f"EXPLAIN ({', '.join(options)}) {sql}")
    payload = cursor.fetchone()[0]
    document = payload[0]
    plan = document["Plan"]
    return {
        "node_type": plan.get("Node Type"),
        "planned_rows": plan.get("Plan Rows"),
        "actual_rows": plan.get("Actual Rows"),
        "planning_time_ms": document.get("Planning Time"),
        "execution_time_ms": document.get("Execution Time"),
        "shared_hit_blocks": plan.get("Shared Hit Blocks"),
        "shared_read_blocks": plan.get("Shared Read Blocks"),
    }


def _conversion_cases() -> List[Dict[str, Any]]:
    return [
        {
            "name": "mysql_ifnull_to_postgresql",
            "source": "mysql",
            "sql": "SELECT IFNULL(NULL, 0) AS fallback_value",
            "expected": [{"fallback_value": 0}],
        },
        {
            "name": "hive_date_format_to_postgresql",
            "source": "hive",
            "sql": "SELECT DATE_FORMAT('2026-11-30 12:34:56', 'yyyy-MM-dd') AS day",
            "expected": [{"day": "2026-11-30"}],
        },
        {
            "name": "hive_explode_to_postgresql",
            "source": "hive",
            "sql": "SELECT EXPLODE(ARRAY(1, 2, 3)) AS item",
            "expected": [{"item": 1}, {"item": 2}, {"item": 3}],
        },
        {
            "name": "mysql_date_add_to_postgresql",
            "source": "mysql",
            "sql": "SELECT DATE_ADD('2026-11-30', INTERVAL 1 DAY) AS next_day",
            "expected": [{"next_day": "2026-12-01T00:00:00"}],
        },
    ]


def _run_conversions(cursor) -> List[Dict[str, Any]]:
    agent = DialectConversionAgent(AgentContext())
    results = []
    for case in _conversion_cases():
        response = agent.execute(AgentInput(
            user_query=case["sql"],
            conversation_id=f"live-{case['name']}",
            message_id="live-validation",
            intent="sql_convert",
            parameters={
                "sql": case["sql"],
                "source_dialect": case["source"],
                "target_dialect": "postgresql",
            },
        ))
        report = response.data
        converted_sql = report.get("converted_sql")
        static_passed = bool(
            response.status.value == "completed"
            and report.get("conversion_status") == "converted"
            and report.get("validation", {}).get("valid")
            and report.get("semantic_check", {}).get("signature_consistent")
            and not report.get("compatibility_issues")
        )
        item = {
            "name": case["name"],
            "source_dialect": case["source"],
            "target_dialect": "postgresql",
            "source_sql": case["sql"],
            "converted_sql": converted_sql,
            "conversion_status": report.get("conversion_status"),
            "static_passed": static_passed,
            "compatibility_issues": report.get("compatibility_issues") or [],
            "semantic_signature_consistent": report.get("semantic_check", {}).get("signature_consistent"),
        }
        if static_passed:
            try:
                item["plan"] = _explain(cursor, converted_sql)
                item["actual_rows"] = _rows(cursor, converted_sql)
                item["expected_rows"] = case["expected"]
                item["result_match"] = item["actual_rows"] == case["expected"]
            except Exception as exc:
                item["execution_error"] = type(exc).__name__ + ": " + str(exc)[:500]
                item["result_match"] = False
        else:
            item["result_match"] = False
        item["passed"] = bool(
            static_passed and item.get("plan") and item.get("result_match")
        )
        results.append(item)
    return results


def _benchmark_cases() -> List[Dict[str, Any]]:
    return [
        {
            "name": "derived_table_removal",
            "description": "移除仅包裹 generate_series 的多余派生表；语义签名应保持一致",
            "baseline": """
                SELECT COUNT(id) AS row_count
                FROM (
                    SELECT id FROM generate_series(1, 200000) AS g(id)
                ) AS source_data
            """,
            "optimized": "SELECT COUNT(id) AS row_count FROM generate_series(1, 200000) AS g(id)",
            "expect_semantic_difference": False,
        },
        {
            "name": "distinct_removal_on_known_unique_series",
            "description": "generate_series 的 id 已知唯一，人工确认后移除 DISTINCT；Agent 应识别该通用改写的高风险",
            "baseline": """
                SELECT COUNT(*) AS row_count
                FROM (
                    SELECT DISTINCT id FROM generate_series(1, 200000) AS g(id)
                ) AS source_data
            """,
            "optimized": """
                SELECT COUNT(*) AS row_count
                FROM (
                    SELECT id FROM generate_series(1, 200000) AS g(id)
                ) AS source_data
            """,
            "expect_semantic_difference": True,
        },
    ]


def _run_benchmarks(cursor, repeats: int = 5) -> List[Dict[str, Any]]:
    optimizer = SQLOptimizationAgent(AgentContext())
    results = []
    for case in _benchmark_cases():
        semantic = optimizer._check_semantic_equivalence(
            case["baseline"], case["optimized"], "postgresql"
        )
        semantic_as_expected = bool(semantic["signature_consistent"]) if "signature_consistent" in semantic else bool(semantic["equivalent"])
        semantic_as_expected = semantic_as_expected != case["expect_semantic_difference"]
        validation = optimizer._validate_optimized_sql(case["optimized"], "postgresql")
        baseline_rows = _rows(cursor, case["baseline"], max_rows=5)
        optimized_rows = _rows(cursor, case["optimized"], max_rows=5)
        result_match = baseline_rows == optimized_rows

        # 各预热一次，再交替测量，降低冷启动与固定执行顺序造成的偏差。
        _explain(cursor, case["baseline"], analyze=True)
        _explain(cursor, case["optimized"], analyze=True)
        timings = {"baseline": [], "optimized": []}
        plans = {"baseline": [], "optimized": []}
        for _ in range(repeats):
            for side in ("baseline", "optimized"):
                plan = _explain(cursor, case[side], analyze=True)
                timings[side].append(float(plan["execution_time_ms"]))
                plans[side].append(plan)
        baseline_median = statistics.median(timings["baseline"])
        optimized_median = statistics.median(timings["optimized"])
        improvement = (
            (baseline_median - optimized_median) / baseline_median * 100
            if baseline_median > 0 else None
        )
        results.append({
            "name": case["name"],
            "description": case["description"],
            "row_count": 200000,
            "repeats": repeats,
            "baseline_sql": " ".join(case["baseline"].split()),
            "optimized_sql": " ".join(case["optimized"].split()),
            "baseline_rows": baseline_rows,
            "optimized_rows": optimized_rows,
            "result_match": result_match,
            "semantic_check": semantic,
            "semantic_check_as_expected": semantic_as_expected,
            "optimized_validation_valid": validation["valid"],
            "baseline_execution_ms": timings["baseline"],
            "optimized_execution_ms": timings["optimized"],
            "baseline_median_ms": baseline_median,
            "optimized_median_ms": optimized_median,
            "median_improvement_percent": improvement,
            "baseline_final_plan": plans["baseline"][-1],
            "optimized_final_plan": plans["optimized"][-1],
            "passed": bool(
                result_match and semantic_as_expected and validation["valid"]
                and all(value >= 0 for values in timings.values() for value in values)
            ),
        })
    return results


def run(url: str, output: Path | None = None) -> Dict[str, Any]:
    conn = psycopg2.connect(url, connect_timeout=12)
    try:
        # 自动提交让各用例故障隔离；整个会话仍强制只读，超时仅在本次连接生效。
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = '20s'")
            cur.execute("SET lock_timeout = '3s'")
            cur.execute("SET idle_in_transaction_session_timeout = '30s'")
            cur.execute("SELECT current_database(), current_setting('server_version')")
            database, server_version = cur.fetchone()
            cur.execute("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
            ssl_row = cur.fetchone()
            cur.execute("""
                SELECT count(*)
                FROM information_schema.tables
                WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
            """)
            business_table_count = cur.fetchone()[0]

            conversions = _run_conversions(cur)
            benchmarks = _run_benchmarks(cur)
        # 客户端 TLS 以 libpq 状态为准；pooler 后端 pg_stat_ssl 单独保留，避免混用。
        client_ssl_in_use = bool(conn.info.ssl_in_use)
        result = {
            "connection": {
                "database": database,
                "server_version": server_version,
                "read_only": bool(conn.readonly),
                "ssl_in_use": client_ssl_in_use,
                "ssl_protocol": conn.info.ssl_attribute("protocol") if client_ssl_in_use else None,
                "channel_binding": conn.get_dsn_parameters().get("channel_binding"),
                "pooler_backend_ssl": bool(ssl_row[0]) if ssl_row else None,
                "business_table_count": business_table_count,
                "credential_persisted": False,
                "data_modified": False,
            },
            "conversions": conversions,
            "benchmarks": benchmarks,
            "passed": all(item["passed"] for item in conversions + benchmarks),
        }
        if output:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return result
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    url = os.environ.get("TARGET_DATABASE_URL", "").strip()
    if not url:
        print("请通过 TARGET_DATABASE_URL 环境变量提供连接串", file=sys.stderr)
        return 2
    try:
        result = run(url, args.output)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["passed"] else 1
    except Exception as exc:
        print(json.dumps({
            "passed": False,
            "error": type(exc).__name__,
            "detail": _safe_error(exc, url),
        }, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
