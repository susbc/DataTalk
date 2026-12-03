"""E1.4 默认 Legacy、安全启用、身份注入和快速回滚测试。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from core.agents.base import AgentContext
from core.agents.service import DataTalkAgentService
from core.metadata.service import MetadataService
from core.workflow.factory import (
    APP_DSN_ENV, CHECKPOINT_DSN_ENV, ENGINE_ENV, SCHEMA_ENV,
    VerifiedIdentityAgentService, WorkflowConfigurationError, WorkflowFeatureConfig,
    build_feature_flagged_agent_service,
)
from scripts.e1.fault_worker import role_dsn
from scripts.e1.run_fault_injection import prepare_schema
from tests.e1.test_e1_2 import FakeNeo4jClient

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def agent_context():
    neo4j = FakeNeo4jClient()
    return AgentContext(llm=None, neo4j_client=neo4j, metadata_service=MetadataService(neo4j_client=neo4j))


@pytest.fixture(scope="module")
def factory_schema():
    if not os.environ.get("E1_POSTGRESQL_DSN"):
        pytest.skip("需要真实 E1 PostgreSQL DSN")
    dsn = os.environ["E1_POSTGRESQL_DSN"]
    schema = f"e1_factory_{uuid.uuid4().hex[:10]}"
    prepare_schema(dsn, schema)
    admin = psycopg.connect(dsn, autocommit=True)
    try:
        yield schema
    finally:
        admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        admin.close()


def langgraph_environ(schema: str) -> dict[str, str]:
    dsn = os.environ["E1_POSTGRESQL_DSN"]
    return {
        ENGINE_ENV: "langgraph",
        APP_DSN_ENV: role_dsn(dsn, "datatalk_e1_app"),
        CHECKPOINT_DSN_ENV: role_dsn(dsn, "datatalk_e1_checkpoint"),
        SCHEMA_ENV: schema,
    }


def test_default_legacy_does_not_import_langgraph():
    code = """
import builtins
real_import = builtins.__import__
def guarded(name, *args, **kwargs):
    if name == 'langgraph' or name.startswith('langgraph.'):
        raise AssertionError('默认 Legacy 不得导入 LangGraph')
    return real_import(name, *args, **kwargs)
builtins.__import__ = guarded
from core.agents.base import AgentContext
from core.agents.service import DataTalkAgentService
from core.workflow.factory import build_feature_flagged_agent_service
service = build_feature_flagged_agent_service(AgentContext(llm=None), environ={})
assert isinstance(service, DataTalkAgentService)
print('legacy-only-ok')
"""
    completed = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "legacy-only-ok"


def test_explicit_langgraph_real_assembly_identity_and_rollback(agent_context, factory_schema):
    service = build_feature_flagged_agent_service(
        agent_context, environ=langgraph_environ(factory_schema),
        identity_resolver=lambda: "tenant-feature-flag",
    )
    assert isinstance(service, VerifiedIdentityAgentService)
    try:
        response = service.handle_message(
            user_query="当前数据库有多少张表？", conversation_id=f"conv-{uuid.uuid4().hex}",
            message_id="feature-flag-message",
        )
        assert response.status.value == "completed"
        assert response.agent == "metadata_qa_agent"
        assert response.diagnostics["workflow_engine"] == "langgraph"
        with pytest.raises(PermissionError, match="只能由服务端"):
            service.handle_message(user_query="多少张表", conversation_id="client-tenant", tenant_id="attacker")
        service.identity_resolver = lambda: ""
        with pytest.raises(PermissionError, match="缺少已验证"):
            service.handle_message(user_query="多少张表", conversation_id="missing-identity")
    finally:
        service.close()

    rollback = build_feature_flagged_agent_service(agent_context, environ={ENGINE_ENV: "legacy"})
    assert isinstance(rollback, DataTalkAgentService)
    assert not isinstance(rollback, VerifiedIdentityAgentService)


@pytest.mark.parametrize("missing", [APP_DSN_ENV, CHECKPOINT_DSN_ENV, SCHEMA_ENV])
def test_langgraph_missing_required_configuration_fails_closed(agent_context, missing):
    env = {
        ENGINE_ENV: "langgraph", APP_DSN_ENV: "postgresql://app@localhost/db",
        CHECKPOINT_DSN_ENV: "postgresql://checkpoint@localhost/db", SCHEMA_ENV: "e1",
    }
    del env[missing]
    with pytest.raises(WorkflowConfigurationError, match=missing):
        build_feature_flagged_agent_service(agent_context, environ=env, identity_resolver=lambda: "tenant-a")


def test_langgraph_requires_identity_and_separate_runtime_roles(agent_context):
    env = {
        ENGINE_ENV: "langgraph", APP_DSN_ENV: "postgresql://same@localhost/db",
        CHECKPOINT_DSN_ENV: "postgresql://same@localhost/db", SCHEMA_ENV: "e1",
    }
    with pytest.raises(WorkflowConfigurationError, match="不得共用"):
        build_feature_flagged_agent_service(agent_context, environ=env, identity_resolver=lambda: "tenant-a")
    env[CHECKPOINT_DSN_ENV] = "postgresql://checkpoint@localhost/db"
    with pytest.raises(WorkflowConfigurationError, match="身份解析器"):
        build_feature_flagged_agent_service(agent_context, environ=env)


def test_unknown_engine_does_not_guess_or_fall_back(agent_context):
    with pytest.raises(WorkflowConfigurationError, match="仅支持"):
        WorkflowFeatureConfig.from_environ({ENGINE_ENV: "auto"})
