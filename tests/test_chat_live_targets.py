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


def test_execution_cards_follow_the_selected_database_and_availability(tmp_path):
    store = ConversationStore(str(tmp_path / "chat.db"))
    live = {"id": "live:mysql", "name": "MySQL", "dialect": "mysql", "can_execute": True}
    targets = [live]
    manager = SimpleNamespace(list_legacy_targets=lambda: targets)
    cid = store.create_conversation(database_id=live["id"])
    local_id = store.add_message(cid, "assistant", sql="SELECT 1", status="success", meta={
        "database_connection_id": GRAPH["id"],
    })
    live_id = store.add_message(cid, "assistant", sql="SELECT 2", status="success", meta={
        "database_connection_id": live["id"], "db_target": live["id"], "execution_allowed": True,
    })
    app = _launch_chat(store, manager, RecordingAgent(), conversation_id=cid, graph_choices=[GRAPH])
    assert not app.button(key=f"exec_{live_id}").disabled
    assert app.button(key=f"exec_{local_id}").disabled
    app.selectbox(key=f"live_db_sel_{cid}").select("不直连（使用知识库）").run()
    assert not app.exception and not app.button(key=f"exec_{local_id}").disabled
    assert app.button(key=f"exec_{live_id}").disabled
    store.set_database(cid, live["id"])
    targets.clear()
    app.run()
    assert not app.exception and app.chat_input[0].disabled
    assert all(app.button(key=f"exec_{mid}").disabled for mid in (local_id, live_id))


@pytest.mark.parametrize("database_id", ["deleted-graph", None])
def test_missing_or_unknown_graph_requires_explicit_selection(tmp_path, database_id):
    store = ConversationStore(str(tmp_path / "chat.db"))
    cid = store.create_conversation(database_id=database_id)
    store.add_message(cid, "user", content="旧问题")
    store.add_message(cid, "assistant", sql="SELECT 1", meta={"history_preview": True})
    app = _launch_chat(store, None, RecordingAgent(), conversation_id=cid, graph_choices=[GRAPH])
    app.run()
    assert not app.exception
    assert app.chat_input[0].disabled
    assert store.get_conversation(cid)["database_id"] == database_id
    app.selectbox(key=f"db_sel_{cid}").select(GRAPH["label"]).run()
    assert not app.exception and not app.chat_input[0].disabled
    assert store.get_conversation(cid)["database_id"] == GRAPH["id"]


@pytest.mark.parametrize("live", [False, True])
def test_same_named_targets_are_disambiguated_by_id(tmp_path, live):
    store = ConversationStore(str(tmp_path / "chat.db"))
    prefix = "live:sqlite:" if live else ""
    choices = [{**GRAPH, "id": prefix + name, "can_execute": False} for name in ("a", "b")]
    cid = store.create_conversation(database_id=choices[0]["id"])
    manager = SimpleNamespace(list_legacy_targets=lambda: choices) if live else None
    app = _launch_chat(store, manager, RecordingAgent(), conversation_id=cid,
                       graph_choices=[] if live else choices)
    selector = app.selectbox(key=f"{'live_' if live else ''}db_sel_{cid}")
    assert selector.value.endswith(f"[{prefix}a]")
    assert store.get_conversation(cid)["database_id"] == prefix + "a"
    selector.select(next(opt for opt in selector.options if opt.endswith(f"[{prefix}b]"))).run()
    assert not app.exception and store.get_conversation(cid)["database_id"] == prefix + "b"


@pytest.mark.parametrize("change", ["database", "answer", "delete"])
def test_stale_chat_input_does_not_use_an_unseen_database_or_answer(tmp_path, change):
    store = ConversationStore(str(tmp_path / "chat.db"))
    cid = store.create_conversation(database_id=GRAPH["id"])
    other = {**GRAPH, "id": "products", "label": "商品库 (mysql)"}
    agent = RecordingAgent()
    app = _launch_chat(store, None, agent, conversation_id=cid, graph_choices=[GRAPH, other])
    if change == "database":
        store.set_database(cid, other["id"])
    elif change == "answer":
        store.add_message(cid, "user", content="查询商品")
        store.add_message(cid, "assistant", sql="SELECT * FROM products")
    else:
        store.delete_conversation(cid)
    app.chat_input[0].set_value("再把金额翻倍").run()
    assert not app.exception and not agent.requests
    assert any("重新提问" in warning.value for warning in app.warning)
    assert len(store.list_conversations()) == (0 if change == "delete" else 1)


def test_old_history_retry_requires_an_explicit_click_after_an_external_switch(tmp_path):
    store = ConversationStore(str(tmp_path / "chat.db"))
    cid = store.create_conversation(database_id=GRAPH["id"])
    store.add_message(cid, "user", content="查询订单")
    mid = store.add_message(cid, "assistant", sql="SELECT 1", meta={"history_preview": True})
    other = {**GRAPH, "id": "products", "label": "商品库 (mysql)"}
    agent = RecordingAgent()
    app = _launch_chat(store, None, agent, conversation_id=cid, graph_choices=[GRAPH, other])
    store.set_database(cid, other["id"])
    app.button(key=f"regen_{mid}").click().run()
    assert not app.exception and not agent.requests
    assert store.get_message(mid)
    app.button(key=f"regen_{mid}").click().run()
    assert not app.exception and len(agent.requests) == 1
    assert agent.requests[0]["target_database_id"] == other["id"]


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


def test_legacy_invalid_sql_stays_visible_with_reason_but_execution_disabled(tmp_path):
    store = ConversationStore(str(tmp_path / "chat.db"))
    cid = store.create_conversation(database_id=GRAPH["id"])
    mid = store.add_message(cid, "assistant", status="success", sql="SELECT unknown_field", meta={
        "artifacts": [{"type": "sql", "data": {
            "validation": {"valid": False, "errors": ["字段无效"]},
        }}],
    })
    app = _launch_chat(store, None, RecordingAgent(), conversation_id=cid, graph_choices=[GRAPH])
    assert app.button(key=f"exec_{mid}").disabled
    assert any(warning.value == "字段无效" for warning in app.warning)
    assert any("unknown_field" in code.value for code in app.code)


def test_chat_pages_messages_and_reuses_csv_for_unchanged_results(tmp_path, monkeypatch):
    from app.pages import chat

    monkeypatch.setattr(chat, "_MESSAGE_PAGE_SIZE", 2)
    csv_calls = []
    monkeypatch.setattr(chat, "_to_csv", lambda data: csv_calls.append(data) or b"id")
    store = ConversationStore(str(tmp_path / "chat.db"))
    cid = store.create_conversation(database_id=GRAPH["id"])
    first = store.add_message(cid, "assistant", status="success", sql="SELECT 1")
    store.add_message(cid, "user", content="新问题")
    last = store.add_message(cid, "assistant", status="executed", sql="SELECT 2")
    app = _launch_chat(store, None, RecordingAgent(), conversation_id=cid, graph_choices=[GRAPH])
    assert f"exec_{first}" not in {button.key for button in app.button}
    app.session_state["app_context"].sql_generator = SimpleNamespace(
        execute_sql=lambda **kwargs: {"status": "success", "data": [{"id": 2}], "row_count": 1},
    )
    app.button(key=f"exec_{last}").click().run()
    app.run()
    app.button(key=f"chat_older_{cid}").click().run()
    app.run()
    assert not app.exception and app.button(key=f"exec_{first}")
    assert csv_calls == [[{"id": 2}]]
