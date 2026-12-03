"""E3 测试专用真实 Neo4j Stdio MCP；不写入图谱，不启用测试令牌认证。"""
# ruff: noqa: E402
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import config
from neo4j import GraphDatabase
from core.a2a_agents.deployment import build_oidc_mcp_server
from core.a2a_agents.security import OIDCVerifier
from core.knowledge.neo4j_client import Neo4jClient
from core.metadata.service import MetadataService
from core.mcp_tools.services import DomainServices


def main() -> None:
    jwks = json.loads(os.environ["E3_TEST_JWKS"])
    driver = GraphDatabase.driver(
        config.NEO4J_URI, auth=(config.NEO4J_USER, config.NEO4J_PASSWORD), connection_timeout=3,
    )
    driver.verify_connectivity()
    client = Neo4jClient(
        config.NEO4J_URI, config.NEO4J_USER, config.NEO4J_PASSWORD, config.NEO4J_DATABASE,
    )
    client.driver = driver  # 测试联调只读；connect() 的约束迁移不在此处执行。
    verifier = OIDCVerifier(
        issuer=os.environ.get("E3_TEST_ISSUER", "https://oidc.datatalk.test"),
        audience="metadata_qa_agent", jwks_provider=lambda: jwks,
    )
    server = build_oidc_mcp_server(
        DomainServices(metadata_service=MetadataService(neo4j_client=client)),
        verifier, host="127.0.0.1", port=0, enabled_tools={"get_graph_stats"},
    )
    try:
        server.run("stdio")
    finally:
        driver.close()


if __name__ == "__main__":
    main()
