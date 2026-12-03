"""生成 14 个工具直连／真实 Stdio／真实 HTTP 的逐工具对照证据。"""
# ruff: noqa: E402
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.mcp_tools.client import HttpClientConfig, MCPClient
from scripts.e2.test_domain_server import TOKEN
from tests.e2.cases import TOOL_CASES
from tests.e2.test_e2_4_consistency import direct_results, domain_stdio_client, normalized

TARGET = ROOT / "docs/e2/direct-mcp-comparison.json"


def digest(response):
    raw = json.dumps(normalized(response), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compare(expected, observed, transport):
    rows = []
    for name in TOOL_CASES:
        direct = expected[name]
        remote = observed[name]
        rows.append({
            "tool": name, "transport": transport, "direct_ok": direct["ok"], "mcp_ok": remote["ok"],
            "data_equal": direct["data"] == remote["data"],
            "envelope_equal_excluding_trace_and_updated_at": normalized(direct) == normalized(remote),
            "direct_normalized_sha256": digest(direct), "mcp_normalized_sha256": digest(remote),
            "source": remote.get("source_info", {}).get("source"),
            "is_complete": remote.get("source_info", {}).get("is_complete"),
            "schema_version": remote.get("source_info", {}).get("schema_version"),
            "snapshot_id": remote.get("source_info", {}).get("snapshot_id"),
            "semantic_version": remote.get("semantic_version"),
        })
    return rows


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main():
    expected = direct_results()

    async def collect_stdio():
        client = domain_stdio_client()
        return {name: await client.call_tool(name, args) for name, args in TOOL_CASES.items()}

    stdio = asyncio.run(collect_stdio())
    rows = compare(expected, stdio, "stdio")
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

        async def collect_http():
            client = MCPClient(
                HttpClientConfig(f"http://127.0.0.1:{port}/mcp"), test_token=TOKEN, timeout_seconds=10,
            )
            return {name: await client.call_tool(name, args) for name, args in TOOL_CASES.items()}

        http = asyncio.run(collect_http())
        rows.extend(compare(expected, http, "streamable-http"))
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tool_count": len(TOOL_CASES), "comparison_count": len(rows),
        "all_data_equal": all(row["data_equal"] for row in rows),
        "all_envelopes_equal_excluding_trace_and_updated_at": all(
            row["envelope_equal_excluding_trace_and_updated_at"] for row in rows
        ),
        "excluded_fields": ["trace_id", "source_info.updated_at"],
        "evidence_scope": (
            "真实 MCP 1.26 Stdio／Streamable HTTP 和统一 ToolGateway；Metadata／Neo4j／Embedding "
            "使用确定性测试夹具，SQLFluff、sqlglot、FAISS、BM25 使用真实实现；不包含外部数据库网络。"
        ),
        "results": rows,
    }
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key != "results"}, ensure_ascii=False))
    if not report["all_data_equal"] or not report["all_envelopes_equal_excluding_trace_and_updated_at"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
