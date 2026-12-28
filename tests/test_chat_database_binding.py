"""在 Streamlit 工作台中检查实际选库、模型输入和旧会话恢复。"""
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.agents.base import AgentContext
from core.agents.router import RouteResult
from core.agents.service import build_default_agent_service
from core.chain.sql_chain import SQLGenerationChain
from core.conversation.context_manager import ConversationContextManager
from core.conversation.store import ConversationStore
from core.live_db.connections import test_connection as check_connection
from core.sql.generator import SQLGenerator
from tests import test_chat_live_targets as chat

live_target = chat.live_target
PRODUCTS = {**chat.GRAPH, "name": "商品库", "label": "商品库 (mysql)", "id": "products"}


@pytest.mark.parametrize("select_first", [False, True])
def test_draft_binds_once_and_switching_preserves_original_history(tmp_path, select_first):
    store = ConversationStore(str(tmp_path / "chat.db"))
    cid = store.create_conversation()
    agent = chat.RecordingAgent()
    app = chat._launch_chat(store, None, agent, conversation_id=cid, graph_choices=[chat.GRAPH, PRODUCTS])
    first, second = (PRODUCTS, chat.GRAPH) if select_first else (chat.GRAPH, PRODUCTS)
    assert store.get_conversation(cid)["database_id"] is None
    if select_first:
        app.selectbox(key=f"db_sel_{cid}").select(first["label"]).run()
        assert store.get_conversation(cid)["database_id"] == first["id"]
        assert store.get_conversation(cid)["database_name"] == first["name"]
    app.chat_input[0].set_value("原始问题").run()
    app.chat_input[0].set_value(None).run()
    assert not app.exception and len(store.list_conversations()) == 1
    assert store.get_conversation(cid)["database_id"] == first["id"]
    assert store.get_conversation(cid)["database_name"] == first["name"]
    assert store.update_memory(cid, "旧库摘要", ["旧库口径"])
    original = store.get_messages(cid)
    assert len(original) == 2
    app.selectbox(key=f"db_sel_{cid}").select(second["label"]).run()
    new = app.session_state["current_conversation_id"]
    assert not app.exception and new != cid and not app.code
    assert store.get_messages(new) == []
    assert store.get_conversation(new)["database_name"] == second["name"]
    assert store.get_conversation(cid)["database_name"] == first["name"]
    app.chat_input[0].set_value("新问题").run()
    app.chat_input[0].set_value(None).run()
    assert len(agent.requests) == 2 and agent.requests[-1]["conversation_context"] == ""
    assert agent.requests[-1]["target_database_id"] == second["id"]
    assert store.get_messages(cid) == original
    assert store.get_memory(cid) == {"summary": "旧库摘要", "facts": ["旧库口径"]}
    app.session_state["current_conversation_id"] = cid
    app.run()
    assert app.selectbox(key=f"db_sel_{cid}").value == first["label"]
    assert len(store.list_conversations()) == 2 and len(app.code) == 1


def test_same_named_connection_after_retarget_is_read_only_until_new_chat(live_target, tmp_path):
    configs, row, manager, target = live_target
    store = ConversationStore(str(tmp_path / "chat.db"))
    old_rev = manager.target_revision(target)
    cid = store.create_conversation(database_id=target, target_revision=old_rev)
    cm = ConversationContextManager(store.database, require_conversation=True)
    chain = SQLGenerationChain(llm=None)
    old_sql = "SELECT stock FROM inventory"
    new_sql = "SELECT amount FROM new_sales"
    chain._invoke_llm_with_retry = Mock(side_effect=[
        SimpleNamespace(content=old_sql), SimpleNamespace(content=new_sql),
    ])
    generator = SQLGenerator(None, None, chain, live_manager=manager)
    service = build_default_agent_service(AgentContext(
        conversation_store=store, context_manager=cm, live_manager=manager,
        sql_generator=generator, config={"history_auto_save": False},
    ))
    service.router.route = Mock(return_value=RouteResult(
        intent="sql_generate", confidence=1, agent="sql_generation_agent",
    ))
    app = chat._launch_chat(store, manager, service, conversation_id=cid)
    app.chat_input[0].set_value("原库库存明细").run()
    app.chat_input[0].set_value(None).run()
    assert not app.exception and cm.restore_task(cid).sql == old_sql
    original = store.get_messages(cid)
    new_path = tmp_path / "sales.db"
    with closing(sqlite3.connect(new_path)) as db:
        db.execute("CREATE TABLE new_sales (amount INTEGER)")
    changed = {**row, "database": str(new_path)}
    check_connection(changed)
    assert configs.save(changed, tested=True)["id"] == row["id"]
    # 页面尚未刷新时发送的旧问题必须被丢弃。
    app.chat_input[0].set_value("继续上一个问题").run()
    app.chat_input[0].set_value(None).run()
    assert not app.exception and app.chat_input[0].disabled
    assert app.button(key=f"regen_{original[-1]['id']}").disabled
    assert app.button(key=f"exec_{original[-1]['id']}").disabled
    assert len(store.list_conversations()) == 1 and service.router.route.call_count == 1
    app.selectbox(key=f"live_db_sel_{cid}").select("库存测试库 · SQLite").run()
    chat._finish_check(app)
    new = app.session_state["current_conversation_id"]
    assert new != cid and not app.code and not app.chat_input[0].disabled
    assert store.get_conversation(new)["target_revision"] == manager.target_revision(target) != old_rev
    assert store.get_conversation(new)["database_id"] == target
    assert store.get_conversation(new)["database_name"] == "库存测试库"
    app.chat_input[0].set_value("查询销售数据").run()
    app.chat_input[0].set_value(None).run()
    assert not app.exception and cm.restore_task(new).sql == new_sql
    assert store.get_messages(cid) == original and cm.restore_task(cid).sql == old_sql
    assert chain._invoke_llm_with_retry.call_count == 2
    prompt = "\n".join(m.content for m in chain._invoke_llm_with_retry.call_args.args[0])
    assert "new_sales" in prompt and "inventory" not in prompt and "原库库存明细" not in prompt
    assert service.router.route.call_args.kwargs["recent_messages"] == ""
    app.session_state["current_conversation_id"] = cid
    app.run()
    assert app.chat_input[0].disabled and app.code[0].value == old_sql
    assert len(store.list_conversations()) == 2


def test_stale_database_selection_does_not_create_or_redirect_a_chat(tmp_path):
    store = ConversationStore(str(tmp_path / "chat.db"))
    cid = store.create_conversation(database_id=chat.GRAPH["id"])
    agent = chat.RecordingAgent()
    app = chat._launch_chat(store, None, agent, conversation_id=cid, graph_choices=[chat.GRAPH, PRODUCTS])
    store.rename_conversation(cid, "已在另一个窗口修改")
    app.selectbox(key=f"db_sel_{cid}").select(PRODUCTS["label"]).run()
    assert not app.exception and app.warning and not agent.requests
    assert app.session_state["current_conversation_id"] == cid and len(store.list_conversations()) == 1
    app.run()
    assert app.selectbox(key=f"db_sel_{cid}").value == chat.GRAPH["label"]


@pytest.mark.parametrize("source", ["conversation", "task", "sql"])
def test_misrouted_answer_is_not_saved_under_the_selected_database(tmp_path, source):
    store = ConversationStore(str(tmp_path / "chat.db"))
    cid = store.create_conversation(database_id=chat.GRAPH["id"])
    agent = chat.RecordingAgent()
    generate = agent.handle_message

    def wrong_source(**request):
        response = generate(**request)
        if source == "conversation":
            response.conversation_id = "another"
        elif source == "task":
            response.context_update = {"task": {"database_connection_id": PRODUCTS["id"]}}
        else:
            response.artifacts[0].data["database_id"] = PRODUCTS["id"]
        return response

    agent.handle_message = wrong_source
    app = chat._launch_chat(store, None, agent, conversation_id=cid, graph_choices=[chat.GRAPH])
    app.chat_input[0].set_value("查订单").run()
    assert not app.exception and app.warning and len(agent.requests) == 1
    assert store.get_messages(cid) == []


@pytest.mark.parametrize("corrupt", ["question", "reply"])
def test_invalid_message_source_is_not_a_legacy_retry(tmp_path, corrupt):
    store = ConversationStore(str(tmp_path / "chat.db"))
    cid = store.create_conversation(database_id=chat.GRAPH["id"])
    meta = {"database_connection_id": chat.GRAPH["id"]}
    question = store.add_message(cid, "user", content="旧库问题", meta=meta)
    reply = store.add_message(cid, "assistant", sql="SELECT 1", status="success", meta=meta)
    with store.database.connect() as db:
        db.execute(
            "UPDATE chat_messages SET meta = ? WHERE id = ?",
            ('{"database_connection_id":"graph-orders","database_connection_id":"other"}',
             question if corrupt == "question" else reply),
        )

    agent = chat.RecordingAgent()
    app = chat._launch_chat(store, None, agent, conversation_id=cid, graph_choices=[chat.GRAPH])
    if corrupt == "reply":
        assert app.button(key=f"exec_{reply}").disabled and app.button(key=f"regen_{reply}").disabled
    app.button(key=f"regen_{reply}").click().run()
    assert not app.exception and not agent.requests
    assert store.replace_last_assistant(cid, reply, question_id=question, content="新回答") is None
    assert store.get_message(reply)["sql"] == "SELECT 1"
