"""E1.1 真实 PostgreSQL Checkpoint 最小闭环验证。"""
from __future__ import annotations

import os
import uuid

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from core.agents.base import AgentContext, AgentInput
from core.agents.registry import AgentRegistry
from core.agents.response import AgentResponse, AgentStatus
from core.agents.router import RouterAgent
from core.workflow.minimal import MinimalWorkflowRunner
from core.workflow.state import build_initial_state


class MetadataAgent:
    name = "metadata_qa_agent"
    supported_intents = ("metadata_qa",)

    def execute(self, agent_input: AgentInput) -> AgentResponse:
        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.COMPLETED,
            content="共有 2 张表",
            data={"source": "real_test_agent"},
        )


@pytest.mark.skipif(not os.environ.get("E1_POSTGRESQL_DSN"), reason="需要真实 E1 PostgreSQL DSN")
def test_minimal_graph_persists_and_reloads_real_checkpoint():
    from langgraph.checkpoint.postgres import PostgresSaver

    dsn = os.environ["E1_POSTGRESQL_DSN"]
    schema = f"e1_min_{uuid.uuid4().hex[:12]}"
    thread_id = f"thread-{uuid.uuid4().hex}"
    run_id = f"run-{uuid.uuid4().hex}"
    conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
        saver = PostgresSaver(conn)
        saver.setup()
        registry = AgentRegistry()
        registry.register(MetadataAgent())
        runner = MinimalWorkflowRunner(
            router=RouterAgent(llm=None), registry=registry, checkpointer=saver
        )
        state = build_initial_state(
            user_query="有多少张表",
            conversation_id="conversation-e1-1",
            tenant_id="tenant-e1-1",
            thread_id=thread_id,
            run_id=run_id,
        )
        response = runner.invoke(state)
        assert response.status == AgentStatus.COMPLETED
        assert response.agent == "metadata_qa_agent"
        assert response.diagnostics["run_id"] == run_id

        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        latest = saver.get_tuple(config)
        assert latest is not None
        values = latest.checkpoint["channel_values"]
        assert values["thread_id"] == thread_id
        assert values["run_id"] == run_id
        assert values["tenant_id"] == "tenant-e1-1"
        assert values["response"]["content"] == "共有 2 张表"
        assert latest.config["configurable"]["checkpoint_id"]
        assert len(list(saver.list(config))) >= 3

        # 使用全新连接和 Saver 实例读取，证明不是进程内缓存。
        conn.close()
        reopened = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
        try:
            reopened.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            reloaded = PostgresSaver(reopened).get_tuple(config)
            assert reloaded is not None
            assert reloaded.checkpoint["id"] == latest.checkpoint["id"]
            assert reloaded.checkpoint["channel_values"]["run_id"] == run_id
        finally:
            reopened.close()
    finally:
        if not conn.closed:
            conn.close()
        cleanup = psycopg.connect(dsn, autocommit=True)
        try:
            cleanup.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        finally:
            cleanup.close()
