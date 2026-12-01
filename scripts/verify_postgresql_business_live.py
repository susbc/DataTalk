"""在真实 PostgreSQL 中创建隔离合成业务数据并验证索引、JOIN 与 SQL。

TARGET_DATABASE_URL 从环境变量读取。所有对象位于 datatalk_validation Schema，
脚本不删除已有对象；重复运行时仅接受预期的数据规模，不重复插入。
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
from typing import Any, Dict, List

import psycopg2

sys.path.insert(0, str(Path(__file__).parents[1]))

from core.agents.base import AgentContext, AgentInput
from core.agents.dialect_converter import DialectConversionAgent
from core.agents.sql_optimizer import SQLOptimizationAgent

SCHEMA = "datatalk_validation"
EXPECTED_COUNTS = {
    "customers": 10_000,
    "products": 1_000,
    "orders": 100_000,
    "order_items": 200_000,
}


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


def _connect(url: str, *, readonly: bool, timeout_seconds: int = 30):
    conn = psycopg2.connect(url, connect_timeout=12)
    conn.set_session(readonly=readonly, autocommit=True)
    with conn.cursor() as cur:
        cur.execute(f"SET statement_timeout = '{timeout_seconds}s'")
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("SET idle_in_transaction_session_timeout = '30s'")
    return conn


def _rows(cur, sql: str, max_rows: int = 100) -> List[Dict[str, Any]]:
    cur.execute(sql)
    columns = [item.name for item in cur.description or []]
    return [
        {key: _jsonable(value) for key, value in zip(columns, row)}
        for row in cur.fetchmany(max_rows)
    ]


def _plan_nodes(plan: Dict[str, Any]) -> List[Dict[str, Any]]:
    node = {
        "node_type": plan.get("Node Type"),
        "relation": plan.get("Relation Name"),
        "index": plan.get("Index Name"),
        "planned_rows": plan.get("Plan Rows"),
        "actual_rows": plan.get("Actual Rows"),
        "actual_time_ms": plan.get("Actual Total Time"),
    }
    children = []
    for child in plan.get("Plans") or []:
        children.extend(_plan_nodes(child))
    return [node, *children]


def _explain(cur, sql: str, *, analyze: bool = True) -> Dict[str, Any]:
    options = ["COSTS TRUE", "FORMAT JSON"]
    if analyze:
        options.extend(["ANALYZE TRUE", "TIMING OFF"])
    cur.execute(f"EXPLAIN ({', '.join(options)}) {sql}")
    document = cur.fetchone()[0][0]
    root = document["Plan"]
    nodes = _plan_nodes(root)
    return {
        "root_node": root.get("Node Type"),
        "planning_time_ms": document.get("Planning Time"),
        "execution_time_ms": document.get("Execution Time"),
        "index_names": sorted({n["index"] for n in nodes if n["index"]}),
        "relations": sorted({n["relation"] for n in nodes if n["relation"]}),
        "nodes": nodes,
    }


def _setup_database(url: str) -> Dict[str, Any]:
    conn = _connect(url, readonly=False, timeout_seconds=120)
    inserted = {key: 0 for key in EXPECTED_COUNTS}
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {SCHEMA}.customers (
                    customer_id BIGINT PRIMARY KEY,
                    customer_name TEXT NOT NULL,
                    city TEXT NOT NULL,
                    segment TEXT NOT NULL,
                    signup_date DATE NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL
                )
            """)
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {SCHEMA}.products (
                    product_id BIGINT PRIMARY KEY,
                    product_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    unit_price NUMERIC(12,2) NOT NULL
                )
            """)
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {SCHEMA}.orders (
                    order_id BIGINT PRIMARY KEY,
                    customer_id BIGINT NOT NULL REFERENCES {SCHEMA}.customers(customer_id),
                    status TEXT NOT NULL,
                    amount NUMERIC(12,2) NOT NULL,
                    order_date DATE NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL
                )
            """)
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {SCHEMA}.order_items (
                    order_item_id BIGINT PRIMARY KEY,
                    order_id BIGINT NOT NULL REFERENCES {SCHEMA}.orders(order_id),
                    product_id BIGINT NOT NULL REFERENCES {SCHEMA}.products(product_id),
                    quantity INTEGER NOT NULL,
                    line_amount NUMERIC(14,2) NOT NULL
                )
            """)

            for table in EXPECTED_COUNTS:
                cur.execute(f"SELECT count(*) FROM {SCHEMA}.{table}")
                existing = cur.fetchone()[0]
                if existing not in (0, EXPECTED_COUNTS[table]):
                    raise RuntimeError(
                        f"{SCHEMA}.{table} 已有 {existing} 行，与预期规模不符，停止以避免重复写入"
                    )

            inserts = {
                "customers": f"""
                    INSERT INTO {SCHEMA}.customers
                        (customer_id, customer_name, city, segment, signup_date, created_at)
                    SELECT
                        g,
                        'Synthetic Customer ' || g,
                        CASE
                            WHEN g % 100 < 40 THEN 'Shanghai'
                            WHEN g % 100 < 60 THEN 'Beijing'
                            WHEN g % 100 < 72 THEN 'Shenzhen'
                            WHEN g % 100 < 82 THEN 'Guangzhou'
                            WHEN g % 100 < 88 THEN 'Hangzhou'
                            WHEN g % 100 < 92 THEN 'Chengdu'
                            WHEN g % 100 < 95 THEN 'Nanjing'
                            WHEN g % 100 < 97 THEN 'Wuhan'
                            WHEN g % 100 < 99 THEN 'Xian'
                            ELSE 'Suzhou'
                        END,
                        CASE WHEN g % 100 < 10 THEN 'VIP'
                             WHEN g % 100 < 80 THEN 'Regular' ELSE 'New' END,
                        DATE '2023-01-01' + (g % 1095),
                        TIMESTAMPTZ '2023-01-01 00:00:00+00' + (g % 1095) * INTERVAL '1 day'
                    FROM generate_series(1, 10000) AS g
                """,
                "products": f"""
                    INSERT INTO {SCHEMA}.products (product_id, product_name, category, unit_price)
                    SELECT
                        g,
                        'Synthetic Product ' || g,
                        'Category-' || (g % 10),
                        round(((g % 1000) + 10)::numeric / 10, 2)
                    FROM generate_series(1, 1000) AS g
                """,
                "orders": f"""
                    INSERT INTO {SCHEMA}.orders
                        (order_id, customer_id, status, amount, order_date, created_at)
                    SELECT
                        g,
                        ((g - 1) % 10000) + 1,
                        CASE WHEN g % 100 < 70 THEN 'PAID'
                             WHEN g % 100 < 85 THEN 'SHIPPED'
                             WHEN g % 100 < 95 THEN 'CANCELLED' ELSE 'PENDING' END,
                        round(((g % 5000) + 10)::numeric / 10, 2),
                        DATE '2026-01-01' + ((g - 1) % 365),
                        TIMESTAMPTZ '2026-01-01 00:00:00+00'
                            + ((g - 1) % 365) * INTERVAL '1 day'
                    FROM generate_series(1, 100000) AS g
                """,
                "order_items": f"""
                    INSERT INTO {SCHEMA}.order_items
                        (order_item_id, order_id, product_id, quantity, line_amount)
                    SELECT
                        g,
                        ((g - 1) / 2) + 1,
                        (g % 1000) + 1,
                        (g % 5) + 1,
                        round((((g % 1000) + 11)::numeric / 10) * ((g % 5) + 1), 2)
                    FROM generate_series(1, 200000) AS g
                """,
            }
            for table in ("customers", "products", "orders", "order_items"):
                cur.execute(f"SELECT count(*) FROM {SCHEMA}.{table}")
                if cur.fetchone()[0] == 0:
                    cur.execute(inserts[table])
                    inserted[table] = cur.rowcount
            for table in EXPECTED_COUNTS:
                cur.execute(f"ANALYZE {SCHEMA}.{table}")
            counts = {}
            for table in EXPECTED_COUNTS:
                cur.execute(f"SELECT count(*) FROM {SCHEMA}.{table}")
                counts[table] = cur.fetchone()[0]
        return {
            "schema": SCHEMA,
            "expected_counts": EXPECTED_COUNTS,
            "actual_counts": counts,
            "inserted_counts": inserted,
            "passed": counts == EXPECTED_COUNTS,
        }
    finally:
        conn.close()


def _business_queries() -> Dict[str, str]:
    return {
        "customer_recent_orders": f"""
            SELECT o.order_id, o.customer_id, o.order_date, o.status, o.amount
            FROM {SCHEMA}.orders AS o
            WHERE o.customer_id = 42 AND o.order_date >= DATE '2026-10-01'
            ORDER BY o.order_date DESC, o.order_id DESC
            LIMIT 50
        """,
        "status_date_aggregate": f"""
            SELECT o.status, count(*) AS order_count, sum(o.amount) AS revenue
            FROM {SCHEMA}.orders AS o
            WHERE o.status = 'PAID' AND o.order_date >= DATE '2026-12-20'
            GROUP BY o.status
        """,
        "customer_join_revenue": f"""
            SELECT c.city, c.segment, count(o.order_id) AS order_count, sum(o.amount) AS revenue
            FROM {SCHEMA}.orders AS o
            JOIN {SCHEMA}.customers AS c ON c.customer_id = o.customer_id
            WHERE o.status = 'PAID' AND o.order_date >= DATE '2026-12-15'
            GROUP BY c.city, c.segment
            ORDER BY revenue DESC
            LIMIT 20
        """,
        "order_items_products_join": f"""
            SELECT p.category, sum(oi.quantity) AS units, sum(oi.line_amount) AS revenue
            FROM {SCHEMA}.order_items AS oi
            JOIN {SCHEMA}.orders AS o ON o.order_id = oi.order_id
            JOIN {SCHEMA}.products AS p ON p.product_id = oi.product_id
            WHERE o.status = 'PAID' AND o.order_date >= DATE '2026-12-20'
            GROUP BY p.category
            ORDER BY revenue DESC
        """,
    }


def _measure(cur, sql: str, repeats: int = 5) -> Dict[str, Any]:
    actual_rows = _rows(cur, sql)
    _explain(cur, sql, analyze=True)  # warmup
    timings = []
    plans = []
    for _ in range(repeats):
        plan = _explain(cur, sql, analyze=True)
        timings.append(float(plan["execution_time_ms"]))
        plans.append(plan)
    return {
        "actual_rows": actual_rows,
        "execution_ms": timings,
        "median_execution_ms": statistics.median(timings),
        "final_plan": plans[-1],
    }


def _measure_phase(url: str) -> Dict[str, Any]:
    conn = _connect(url, readonly=True)
    try:
        with conn.cursor() as cur:
            return {name: _measure(cur, sql) for name, sql in _business_queries().items()}
    finally:
        conn.close()


def _create_indexes(url: str) -> List[str]:
    statements = [
        f"CREATE INDEX IF NOT EXISTS orders_customer_date_idx ON {SCHEMA}.orders (customer_id, order_date DESC, order_id DESC)",
        f"CREATE INDEX IF NOT EXISTS orders_status_date_idx ON {SCHEMA}.orders (status, order_date)",
        f"CREATE INDEX IF NOT EXISTS order_items_order_id_idx ON {SCHEMA}.order_items (order_id)",
        f"CREATE INDEX IF NOT EXISTS order_items_product_id_idx ON {SCHEMA}.order_items (product_id)",
    ]
    conn = _connect(url, readonly=False, timeout_seconds=120)
    try:
        with conn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)
            for table in EXPECTED_COUNTS:
                cur.execute(f"ANALYZE {SCHEMA}.{table}")
        return [statement.split("IF NOT EXISTS ")[1].split(" ON")[0] for statement in statements]
    finally:
        conn.close()


def _distribution(url: str) -> Dict[str, Any]:
    conn = _connect(url, readonly=True)
    try:
        with conn.cursor() as cur:
            status = _rows(cur, f"""
                SELECT status, count(*) AS rows,
                       round(count(*) * 100.0 / sum(count(*)) OVER (), 2) AS percent
                FROM {SCHEMA}.orders GROUP BY status ORDER BY status
            """)
            cities = _rows(cur, f"""
                SELECT city, count(*) AS rows,
                       round(count(*) * 100.0 / sum(count(*)) OVER (), 2) AS percent
                FROM {SCHEMA}.customers GROUP BY city ORDER BY rows DESC, city
            """)
            cur.execute(f"""
                SELECT tablename, attname, n_distinct, null_frac
                FROM pg_stats
                WHERE schemaname = %s
                  AND ((tablename = 'orders' AND attname IN ('status', 'customer_id', 'order_date'))
                       OR (tablename = 'customers' AND attname IN ('city', 'segment')))
                ORDER BY tablename, attname
            """, (SCHEMA,))
            statistics_rows = [
                {
                    "table": row[0], "column": row[1],
                    "n_distinct": _jsonable(row[2]), "null_frac": _jsonable(row[3]),
                }
                for row in cur.fetchall()
            ]
        return {"orders_by_status": status, "customers_by_city": cities, "planner_statistics": statistics_rows}
    finally:
        conn.close()


def _conversion_validation(cur) -> Dict[str, Any]:
    source_sql = f"""
        SELECT c.city, IFNULL(c.segment, 'UNKNOWN') AS segment,
               count(o.order_id) AS order_count, sum(o.amount) AS revenue
        FROM {SCHEMA}.orders AS o
        JOIN {SCHEMA}.customers AS c ON c.customer_id = o.customer_id
        WHERE o.status = 'PAID' AND o.order_date >= DATE '2026-12-01'
        GROUP BY c.city, c.segment
        ORDER BY revenue DESC
        LIMIT 10
    """
    agent = DialectConversionAgent(AgentContext())
    response = agent.execute(AgentInput(
        user_query=source_sql,
        conversation_id="business-conversion",
        message_id="business-conversion",
        intent="sql_convert",
        parameters={"sql": source_sql, "source_dialect": "mysql", "target_dialect": "postgresql"},
    ))
    converted_sql = response.data.get("converted_sql")
    static_passed = bool(
        response.data.get("conversion_status") == "converted"
        and response.data.get("semantic_check", {}).get("signature_consistent")
        and response.data.get("validation", {}).get("valid")
        and not response.data.get("compatibility_issues")
    )
    actual = _rows(cur, converted_sql) if static_passed else []
    return {
        "source_sql": " ".join(source_sql.split()),
        "converted_sql": converted_sql,
        "static_passed": static_passed,
        "actual_rows": actual,
        "plan": _explain(cur, converted_sql) if static_passed else None,
        "passed": bool(static_passed and actual),
    }


def _rewrite_sql() -> tuple[str, str]:
    """返回具有非零结果的派生表改写样例，供真实库复测复用。"""
    baseline = f"""
        SELECT count(order_id) AS order_count
        FROM (
            SELECT order_id FROM {SCHEMA}.orders
            WHERE customer_id = 42 AND order_date >= DATE '2026-01-01'
        ) AS scoped_orders
    """
    optimized = f"""
        SELECT count(order_id) AS order_count
        FROM {SCHEMA}.orders
        WHERE customer_id = 42 AND order_date >= DATE '2026-01-01'
    """
    return baseline, optimized


def _rewrite_validation(cur) -> Dict[str, Any]:
    baseline, optimized = _rewrite_sql()
    optimizer = SQLOptimizationAgent(AgentContext())
    semantic = optimizer._check_semantic_equivalence(baseline, optimized, "postgresql")
    validation = optimizer._validate_optimized_sql(optimized, "postgresql")
    baseline_result = _measure(cur, baseline)
    optimized_result = _measure(cur, optimized)
    baseline_ms = baseline_result["median_execution_ms"]
    optimized_ms = optimized_result["median_execution_ms"]
    return {
        "baseline_sql": " ".join(baseline.split()),
        "optimized_sql": " ".join(optimized.split()),
        "baseline_result": baseline_result["actual_rows"],
        "optimized_result": optimized_result["actual_rows"],
        "result_match": baseline_result["actual_rows"] == optimized_result["actual_rows"],
        "semantic_check": semantic,
        "validation": validation,
        "baseline_median_ms": baseline_ms,
        "optimized_median_ms": optimized_ms,
        "median_improvement_percent": (baseline_ms - optimized_ms) / baseline_ms * 100 if baseline_ms else None,
        "baseline_plan": baseline_result["final_plan"],
        "optimized_plan": optimized_result["final_plan"],
        "passed": bool(
            baseline_result["actual_rows"] == optimized_result["actual_rows"]
            and semantic.get("equivalent") and validation.get("valid")
        ),
    }


def run(url: str, output: Path | None = None) -> Dict[str, Any]:
    setup = _setup_database(url)
    distribution = _distribution(url)
    before = _measure_phase(url)
    indexes = _create_indexes(url)
    after = _measure_phase(url)

    comparisons = {}
    for name in before:
        before_ms = before[name]["median_execution_ms"]
        after_ms = after[name]["median_execution_ms"]
        comparisons[name] = {
            "before": before[name],
            "after": after[name],
            "result_match": before[name]["actual_rows"] == after[name]["actual_rows"],
            "median_improvement_percent": (before_ms - after_ms) / before_ms * 100 if before_ms else None,
        }
        comparisons[name]["passed"] = comparisons[name]["result_match"]

    conn = _connect(url, readonly=True)
    try:
        with conn.cursor() as cur:
            conversion = _conversion_validation(cur)
            rewrite = _rewrite_validation(cur)
    finally:
        conn.close()

    result = {
        "setup": setup,
        "distribution": distribution,
        "indexes_created_or_verified": indexes,
        "business_queries": comparisons,
        "conversion": conversion,
        "rewrite": rewrite,
        "credential_persisted": False,
        "objects_dropped": False,
        "passed": bool(
            setup["passed"]
            and all(item["passed"] for item in comparisons.values())
            and conversion["passed"] and rewrite["passed"]
        ),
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
