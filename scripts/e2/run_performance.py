"""实测统一直连、每次新进程 Stdio、持久进程 HTTP 的同工具延迟。"""
# ruff: noqa: E402
from __future__ import annotations

import asyncio
import json
import math
import os
import socket
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.mcp_tools.client import HttpClientConfig, MCPClient
from scripts.e2.test_domain_server import TOKEN, build_domain_server
from tests.e2.cases import TOOL_CASES
from tests.e2.helpers import make_identity
from tests.e2.test_e2_4_consistency import domain_stdio_client

TARGET = ROOT / "docs/e2/performance-comparison.json"
TOOL = "list_databases"
ARGUMENTS = TOOL_CASES[TOOL]


def percentile95(samples):
    ordered = sorted(samples)
    return ordered[max(0, math.ceil(len(ordered) * 0.95) - 1)]


def summarize(samples):
    return {
        "samples": len(samples), "median_ms": round(statistics.median(samples), 3),
        "p95_ms_nearest_rank": round(percentile95(samples), 3),
        "mean_ms": round(statistics.mean(samples), 3),
        "min_ms": round(min(samples), 3), "max_ms": round(max(samples), 3),
        "raw_ms": [round(value, 3) for value in samples],
    }


def timed(call, count):
    samples = []
    for _ in range(count):
        started = time.perf_counter()
        response = call()
        elapsed = (time.perf_counter() - started) * 1000
        if not response.get("ok"):
            raise RuntimeError(f"性能样本调用失败：{response}")
        samples.append(elapsed)
    return samples


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main():
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(), "tool": TOOL,
        "arguments": ARGUMENTS, "unit": "ms", "warmup_calls_per_path": 2,
        "measurement": "单进程本机同步墙钟时间；p95 使用 nearest-rank",
        "scope": "确定性 Metadata 领域夹具；隔离并测量协议与网关开销，无 LLM、数据库网络、Neo4j 网络或 Checkpoint 写入",
        "paths": {},
    }
    server = build_domain_server()
    try:
        gateway = server.gateway.gateway

        def direct_call():
            return gateway.invoke(TOOL, ARGUMENTS, make_identity())

        timed(direct_call, 2)
        report["paths"]["direct"] = {
            **summarize(timed(direct_call, 30)),
            "persistent_server_process": True, "new_process_per_sample": False,
            "includes_mcp_initialize": False,
        }

        stdio = domain_stdio_client()

        def stdio_call():
            return asyncio.run(stdio.call_tool(TOOL, ARGUMENTS))

        timed(stdio_call, 2)
        report["paths"]["stdio"] = {
            **summarize(timed(stdio_call, 8)),
            "persistent_server_process": False, "new_process_per_sample": True,
            "includes_mcp_initialize": True,
            "note": "当前客户端每次调用启动新 Python 进程，测量包含进程启动、导入、initialize 和关闭开销",
        }
    finally:
        server.gateway.close()

    port = free_port()
    process = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/e2/test_domain_server.py"),
         "--transport", "streamable-http", "--port", str(port)],
        cwd=ROOT, env=dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        for _ in range(100):
            if process.poll() is not None:
                stdout, stderr = process.communicate(timeout=1)
                raise RuntimeError(f"HTTP Server 退出：{stdout}\n{stderr}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("HTTP Server 未及时监听")

        http = MCPClient(
            HttpClientConfig(f"http://127.0.0.1:{port}/mcp"), test_token=TOKEN, timeout_seconds=10,
        )

        def http_call():
            return asyncio.run(http.call_tool(TOOL, ARGUMENTS))

        timed(http_call, 2)
        report["paths"]["streamable_http"] = {
            **summarize(timed(http_call, 20)),
            "persistent_server_process": True, "new_process_per_sample": False,
            "includes_mcp_initialize": True,
            "note": "服务进程预热后持续运行；每次样本仍新建 HTTP 会话并执行 MCP initialize",
        }
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    baseline = report["paths"]["direct"]
    for name in ("stdio", "streamable_http"):
        current = report["paths"][name]
        current["median_delta_vs_direct_ms"] = round(current["median_ms"] - baseline["median_ms"], 3)
        current["p95_delta_vs_direct_ms"] = round(current["p95_ms_nearest_rank"] - baseline["p95_ms_nearest_rank"], 3)
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
