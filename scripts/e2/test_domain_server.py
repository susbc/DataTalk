"""E2 自动化测试领域 Server；真实 MCP 传输，外部 Neo4j／Embedding 使用确定性测试夹具。"""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.mcp_tools.registry import build_tool_registry
from core.mcp_tools.runtime import AsyncToolGateway, ToolGateway
from core.mcp_tools.security import StaticAuthorizationPolicy, TestTokenIdentityResolver
from core.mcp_tools.server import DataTalkMCPServer
from core.mcp_tools.services import DomainServices
from tests.e2.helpers import make_identity
from tests.e2.test_e2_2_metadata_graph import FakeMetadata
from tests.e2.test_e2_3_sql_retrieval import few_shot_retriever, semantic_snapshot

TOKEN = "e2-domain-test-token"
METADATA_TOKEN = "e2-metadata-only-token"


class FileAudit:
    def __init__(self, path: str | None):
        self.path = Path(path) if path else None

    def __call__(self, record):
        if self.path:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def build_domain_server(*, transport="stdio", port=8766, audit_path=None):
    retriever = few_shot_retriever()
    # 业务术语使用真实 BM25，禁用外部 Embedding 网络请求。
    from unittest.mock import Mock
    from core.retrieval.bm25_tfidf import HybridRetriever
    retriever.retriever = HybridRetriever(index_type=None, embedding_factory=Mock())
    retriever.retriever.index_documents(
        ["总收入 营业收入 订单金额", "无关文档", "客户 地区 维度"],
        [
            {"node_id": "term-1", "node_type": "business_term", "name": "总收入", "description": "已支付订单金额"},
            {"node_id": "other", "node_type": "table", "name": "无关", "description": ""},
            {"node_id": "dimension", "node_type": "concept", "name": "地区", "description": "客户地区"},
        ],
    )
    registry = build_tool_registry(DomainServices(
        metadata_service=FakeMetadata(), knowledge_retriever=retriever,
        semantic_registry=Mock(get_snapshot=Mock(return_value=semantic_snapshot())),
    ))
    audit = FileAudit(audit_path)
    gateway = ToolGateway(registry, StaticAuthorizationPolicy(), audit_sink=audit)
    metadata_identity = make_identity(scopes=frozenset({"metadata:read"}))
    resolver = TestTokenIdentityResolver({TOKEN: make_identity(), METADATA_TOKEN: metadata_identity})
    server = DataTalkMCPServer(AsyncToolGateway(gateway), resolver, port=port)
    server.transport = transport
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    build_domain_server(
        transport=args.transport, port=args.port,
        audit_path=os.environ.get("E2_AUDIT_PATH"),
    ).run(args.transport)
