"""验证非零派生表改写、缓存条件及多并发执行。

连接串仅从 TARGET_DATABASE_URL 读取。不创建扩展、不清空全局缓存、不删除业务对象。
若目标库未安装 pg_buffercache 或不支持 pg_buffercache_evict，只记录新连接首次执行，
绝不将其冒充为已验证的冷缓存。
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import statistics
import sys
import time
from typing import Any

import psycopg2

sys.path.insert(0, str(Path(__file__).parents[1]))
sys.path.insert(0, str(Path(__file__).parent))

from core.agents.base import AgentContext
from core.agents.sql_optimizer import SQLOptimizationAgent
from verify_postgresql_business_live import (
    SCHEMA,
    _connect,
    _explain,
    _rewrite_sql,
    _safe_error,
)


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(len(ordered) * percentile) - 1)
    return ordered[min(index, len(ordered) - 1)]


def _cache_capability(url: str, secret: str) -> dict[str, Any]:
    conn = _connect(url, readonly=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW server_version")
            server_version = cur.fetchone()[0]
            cur.execute(
                "SELECT installed_version FROM pg_available_extensions WHERE name = 'pg_buffercache'"
            )
            row = cur.fetchone()
            installed_version = row[0] if row else None
            functions = []
            if installed_version:
                cur.execute("""
                    SELECT proname, pg_get_function_arguments(oid)
                    FROM pg_proc
                    WHERE pronamespace = 'public'::regnamespace
                      AND proname IN ('pg_buffercache_evict', 'pg_buffercache_pages')
                    ORDER BY proname
                """)
                functions = [
                    {"name": name, "arguments": arguments}
                    for name, arguments in cur.fetchall()
                ]
        return {
            "server_version": server_version,
            "pg_buffercache_installed": bool(installed_version),
            "installed_version": installed_version,
            "functions": functions,
            "eviction_available": any(
                item["name"] == "pg_buffercache_evict" for item in functions
            ),
        }
    except Exception as exc:
        return {
            "pg_buffercache_installed": False,
            "eviction_available": False,
            "inspection_error": _safe_error(exc, secret),
        }
    finally:
        conn.close()


def _evict_relation_buffers(cur, relations: list[str]) -> list[dict[str, Any]]:
    outcomes = []
    for relation in relations:
        qualified = f"{SCHEMA}.{relation}"
        try:
            cur.execute("SELECT pg_buffercache_evict(%s::regclass)", (qualified,))
            outcomes.append({"relation": qualified, "success": True, "detail": cur.fetchone()[0]})
        except Exception as exc:
            outcomes.append({
                "relation": qualified,
                "success": False,
                "error": type(exc).__name__,
                "detail": str(exc),
            })
    return outcomes


def _first_and_warm_execution(
    url: str,
    secret: str,
    sql: str,
    *,
    eviction_available: bool,
    repeats: int = 9,
) -> dict[str, Any]:
    conn = _connect(url, readonly=True)
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            actual_count = cur.fetchone()[0]
            evictions = []
            if eviction_available:
                evictions = _evict_relation_buffers(
                    cur, ["orders", "orders_customer_date_idx"]
                )
            first_plan = _explain(conn.cursor(), sql, analyze=True)
            warm_timings = []
            warm_plans = []
            for _ in range(repeats):
                plan = _explain(conn.cursor(), sql, analyze=True)
                warm_timings.append(float(plan["execution_time_ms"]))
                warm_plans.append(plan)
        eviction_succeeded = bool(evictions) and all(item["success"] for item in evictions)
        return {
            "actual_count": actual_count,
            "fresh_connection": True,
            "eviction_attempted": bool(evictions),
            "eviction_succeeded": eviction_succeeded,
            "evictions": evictions,
            "cold_cache_scope": (
                "postgresql_shared_buffers_only" if eviction_succeeded
                else "not_verified_fresh_connection_only"
            ),
            "first_execution_ms": first_plan["execution_time_ms"],
            "first_plan": first_plan,
            "warm_execution_ms": warm_timings,
            "warm_median_ms": statistics.median(warm_timings),
            "warm_p95_ms": _percentile(warm_timings, 0.95),
            "final_plan": warm_plans[-1],
        }
    except Exception as exc:
        return {
            "fresh_connection": True,
            "eviction_succeeded": False,
            "cold_cache_scope": "not_verified_fresh_connection_only",
            "error": type(exc).__name__,
            "detail": _safe_error(exc, secret),
        }
    finally:
        conn.close()


def _concurrent_worker(
    url: str,
    secret: str,
    sql: str,
    repeats: int,
) -> dict[str, Any]:
    conn = _connect(url, readonly=True)
    latencies = []
    results = []
    try:
        with conn.cursor() as cur:
            for _ in range(repeats):
                started = time.perf_counter()
                cur.execute(sql)
                value = cur.fetchone()[0]
                latencies.append((time.perf_counter() - started) * 1000)
                results.append(value)
        return {"latencies_ms": latencies, "results": results, "error": None}
    except Exception as exc:
        return {
            "latencies_ms": latencies,
            "results": results,
            "error": type(exc).__name__,
            "detail": _safe_error(exc, secret),
        }
    finally:
        conn.close()


def _workload(
    url: str,
    secret: str,
    sql: str,
    *,
    concurrency: int,
    repeats: int,
) -> dict[str, Any]:
    started = time.perf_counter()
    workers = []
    errors = []
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [
            pool.submit(_concurrent_worker, url, secret, sql, repeats)
            for _ in range(concurrency)
        ]
        for future in as_completed(futures):
            try:
                workers.append(future.result())
            except Exception as exc:
                errors.append({"error": type(exc).__name__, "detail": _safe_error(exc, secret)})
    wall_ms = (time.perf_counter() - started) * 1000
    for worker in workers:
        if worker["error"]:
            errors.append({"error": worker["error"], "detail": worker["detail"]})
    latencies = [value for worker in workers for value in worker["latencies_ms"]]
    results = [value for worker in workers for value in worker["results"]]
    expected_queries = concurrency * repeats
    return {
        "concurrency": concurrency,
        "repeats_per_connection": repeats,
        "expected_queries": expected_queries,
        "completed_queries": len(results),
        "distinct_results": sorted(set(results)),
        "all_results_nonzero": bool(results) and all(value > 0 for value in results),
        "client_latency_median_ms": statistics.median(latencies) if latencies else None,
        "client_latency_p95_ms": _percentile(latencies, 0.95),
        "client_latency_max_ms": max(latencies) if latencies else None,
        "wall_time_ms_including_connections": wall_ms,
        "throughput_queries_per_second_including_connections": (
            len(results) / (wall_ms / 1000) if wall_ms else None
        ),
        "errors": errors,
        "passed": len(results) == expected_queries and not errors and len(set(results)) == 1,
    }


def run(url: str, output: Path | None = None) -> dict[str, Any]:
    baseline, optimized = _rewrite_sql()
    optimizer = SQLOptimizationAgent(AgentContext())
    semantic = optimizer._check_semantic_equivalence(baseline, optimized, "postgresql")
    validation = optimizer._validate_optimized_sql(optimized, "postgresql")
    capability = _cache_capability(url, url)

    first_cold = {
        name: _first_and_warm_execution(
            url,
            url,
            sql,
            eviction_available=bool(capability.get("eviction_available")),
        )
        for name, sql in (("baseline", baseline), ("optimized", optimized))
    }
    counts = [first_cold[name].get("actual_count") for name in ("baseline", "optimized")]
    nonzero_result = all(isinstance(value, int) and value > 0 for value in counts)
    result_match = len(set(counts)) == 1 and nonzero_result

    concurrency_results = {}
    for level in (2, 4, 8):
        concurrency_results[str(level)] = {
            name: _workload(url, url, sql, concurrency=level, repeats=6)
            for name, sql in (("baseline", baseline), ("optimized", optimized))
        }
    concurrency_passed = all(
        workload["passed"]
        and workload["all_results_nonzero"]
        and workload["distinct_results"] == counts[:1]
        for level in concurrency_results.values()
        for workload in level.values()
    )
    cold_verified = all(
        item.get("eviction_succeeded") for item in first_cold.values()
    )
    static_passed = bool(semantic.get("equivalent") and validation.get("valid"))
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "schema": SCHEMA,
        "baseline_sql": " ".join(baseline.split()),
        "optimized_sql": " ".join(optimized.split()),
        "actual_counts": {"baseline": counts[0], "optimized": counts[1]},
        "nonzero_result": nonzero_result,
        "result_match": result_match,
        "semantic_check": semantic,
        "validation": validation,
        "cache_capability": capability,
        "cold_cache_verified": cold_verified,
        "cold_cache_note": (
            "仅验证 PostgreSQL 共享缓冲区驱逐，不能排除操作系统、Neon 存储层或网络缓存。"
            if cold_verified else
            "目标库未提供已安装且可调用的 pg_buffercache_evict；结果仅为新连接首次执行，不是已验证冷缓存。"
        ),
        "first_and_warm": first_cold,
        "concurrency": concurrency_results,
        "concurrency_passed": concurrency_passed,
        "credential_persisted": False,
        "objects_dropped": False,
        "passed": bool(static_passed and result_match and concurrency_passed),
    }
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    url = os.environ.get("TARGET_DATABASE_URL", "").strip()
    if not url:
        print("请通过 TARGET_DATABASE_URL 提供连接串", file=sys.stderr)
        return 2
    try:
        result = run(url, args.output)
        summary = {
            "passed": result["passed"],
            "actual_counts": result["actual_counts"],
            "result_match": result["result_match"],
            "semantic_equivalent": result["semantic_check"].get("equivalent"),
            "static_valid": result["validation"].get("valid"),
            "cold_cache_verified": result["cold_cache_verified"],
            "cold_cache_note": result["cold_cache_note"],
            "first_and_warm": {
                name: {
                    "actual_count": item.get("actual_count"),
                    "first_execution_ms": item.get("first_execution_ms"),
                    "warm_median_ms": item.get("warm_median_ms"),
                    "warm_p95_ms": item.get("warm_p95_ms"),
                    "error": item.get("error"),
                }
                for name, item in result["first_and_warm"].items()
            },
            "concurrency": {
                level: {
                    name: {
                        key: workload[key]
                        for key in (
                            "completed_queries", "distinct_results",
                            "client_latency_median_ms", "client_latency_p95_ms",
                            "wall_time_ms_including_connections",
                            "throughput_queries_per_second_including_connections", "passed",
                        )
                    }
                    for name, workload in workloads.items()
                }
                for level, workloads in result["concurrency"].items()
            },
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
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
