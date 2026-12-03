"""活体数据库选择与 SQL 生成的本地集成测试。"""
import sqlite3
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

from core.agents.base import AgentContext, AgentInput
from core.agents.response import AgentResponse, AgentStatus, Artifact
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.conversation.store import ConversationStore
from core.live_db import DatabaseConfigStore, LiveDbManager
from core.sql.generator import SQLGenerator

GRAPH = {"id": "graph-orders", "label": "订单知识库 (mysql)", "dialect": "mysql", "name": "订单知识库"}


@pytest.fixture
def live_target(tmp_path):
    database = tmp_path / "target.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE inventory (item_code TEXT PRIMARY KEY, stock INTEGER)")
    configs = DatabaseConfigStore(tmp_path / "connections.json")
    record = configs.save({"name": "库存测试库", "dialect": "sqlite", "database": str(database)}, tested=True)
    manager = LiveDbManager(environ={}, connection_store=configs)
    try:
        yield configs, record, manager, f"live:sqlite:{record['id']}"
    finally:
        manager.dispose()


class RecordingAgent:
    def __init__(self):
        self.requests = []

    def handle_message(self, **request):
        self.requests.append(request)
        return AgentResponse(
            conversation_id=request["conversation_id"], message_id="test-message",
            intent="sql_generate", agent="sql_generation_agent", status=AgentStatus.COMPLETED,
            content="已生成 SQL", artifacts=[Artifact(type=Artifact.SQL, data={
                "database_id": request["target_database_id"], "dialect": request["target_dialect"],
                "sql": "SELECT stock FROM inventory",
            })],
        )


def _launch_chat(store, manager, agent, *, conversation_id=None, graph_choices=()):
    script = """
import streamlit as st
from unittest.mock import patch
from app.pages.chat import show_chat
from app.state import init_session_state

init_session_state()
# Streamlit 1.29 AppTest replays a chat trigger inside st.rerun(). The test drives
# the subsequent display pass separately, after sending the trigger once.
with (
    patch('app.pages.chat._db_choices', return_value=st.session_state.test_graph_choices),
    patch('app.pages.chat.st.rerun'),
):
    show_chat()
"""
    app = AppTest.from_string(script)
    app.session_state["initialized"] = True
    app.session_state["app_context"] = SimpleNamespace(
        conversation_store=store, live_manager=manager, agent_service=agent, sql_generator=object(),
    )
    app.session_state["current_conversation_id"] = conversation_id
    app.session_state["test_graph_choices"] = list(graph_choices)
    app.run()
    assert not app.exception
    return app


def test_live_target_is_selected_without_a_graph_and_persisted(live_target, tmp_path):
    _, _, manager, target_id = live_target
    store = ConversationStore(str(tmp_path / "conversations.db"))
    agent = RecordingAgent()
    app = _launch_chat(store, manager, agent)

    assert app.chat_input[0].disabled
    assert "库存测试库 · SQLite" in app.selectbox(key="live_db_sel_None").options
    assert store.list_conversations() == []
    app.selectbox(key="live_db_sel_None").select("库存测试库 · SQLite").run()
    assert not app.exception
    assert not app.chat_input[0].disabled
    app.chat_input[0].set_value("查询库存").run()
    app.chat_input[0].set_value(None).run()
    assert not app.exception

    conversation = store.list_conversations()[0]
    cid = conversation["id"]
    assert conversation["database_id"] == target_id
    assert agent.requests[0]["target_database_id"] == target_id
    assert agent.requests[0]["target_dialect"] == "sqlite"
    assert [msg["meta"]["database_connection_id"] for msg in store.get_messages(cid)] == [target_id, target_id]
    assert app.selectbox(key=f"live_db_sel_{cid}").value == "库存测试库 · SQLite"
    assert any(button.label == "▶ 执行 SQL" and button.disabled for button in app.button)


def test_removed_live_target_requires_an_explicit_switch(live_target, tmp_path):
    configs, record, manager, target_id = live_target
    store = ConversationStore(str(tmp_path / "conversations.db"))
    cid = store.create_conversation(database_id=target_id)
    configs.save({**record, "database": str(tmp_path / "another.db")})
    app = _launch_chat(store, manager, RecordingAgent(), conversation_id=cid, graph_choices=[GRAPH])

    assert app.chat_input[0].disabled
    assert store.get_conversation(cid)["database_id"] == target_id
    app.selectbox(key=f"live_db_sel_{cid}").select("不直连（使用知识库）").run()
    assert not app.exception
    assert not app.chat_input[0].disabled
    assert store.get_conversation(cid)["database_id"] == GRAPH["id"]


def test_graph_request_does_not_reuse_memory_from_a_live_target(live_target, tmp_path):
    _, _, manager, target_id = live_target
    store = ConversationStore(str(tmp_path / "conversations.db"))
    cid = store.create_conversation(database_id=GRAPH["id"])
    store.update_memory(cid, "库存测试库的旧会话摘要", [])
    store.add_message(cid, "assistant", meta={"database_connection_id": target_id})
    agent = RecordingAgent()
    app = _launch_chat(store, manager, agent, conversation_id=cid, graph_choices=[GRAPH])

    app.chat_input[0].set_value("统计订单").run()
    assert not app.exception
    assert agent.requests[0]["target_database_id"] == GRAPH["id"]
    assert agent.requests[0]["conversation_context"] == ""


def test_sql_generation_uses_live_schema_and_fails_closed(live_target):
    configs, record, manager, target_id = live_target
    prompts = []

    def generate(**kwargs):
        prompts.append(kwargs)
        return {"sql": "SELECT stock FROM inventory", "status": "success"}

    generator = SQLGenerator(
        llm=None, knowledge_retriever=None,
        sql_chain=SimpleNamespace(dialect="sqlite", generate=generate), live_manager=manager,
    )
    result = generator.generate_sql("查询库存", target_database_id=target_id, auto_save_history=False)
    assert result["status"] == "success"
    assert result["allowed_tables"] == ["inventory"]
    assert result["allowed_schemas"] == ["main"]
    assert {col["column_name"] for col in prompts[0]["schema_info"]["columns"]} == {"item_code", "stock"}
    assert prompts[0]["knowledge_results"] == [] and prompts[0]["few_shot_examples"] == ""
    assert generator.execute_sql(result["sql"], execution_target=target_id)["status"] == "error"

    configs.save({**record, "database": record["database"] + ".removed"})
    failure = generator.generate_sql("查询库存", target_database_id=target_id, auto_save_history=False)
    assert failure["status"] == "error"
    assert failure["sql"] is None
    assert len(prompts) == 1


def test_live_optimizer_prefers_sql_in_current_question(live_target):
    _, _, _, target_id = live_target
    optimizer = SQLOptimizationAgent(AgentContext())
    old_sql = "SELECT item_code FROM inventory"
    new_sql = "SELECT stock FROM inventory"
    request = AgentInput(
        user_query=f"请优化\n```sql\n{new_sql}\n```", conversation_id="test", message_id="test",
        intent="sql_optimize", context={"target_database_id": target_id, "current_task": {"sql": old_sql}},
    )
    assert optimizer._resolve_sql(request, {"sql": old_sql}) == new_sql
