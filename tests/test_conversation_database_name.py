"""数据库显示名只取自绑定时的选项或当前目标的有效回复。"""
import json
import sqlite3
from contextlib import closing

import pytest

from core.conversation.store import ConversationStore


def test_empty_draft_and_new_target_keep_independent_names(tmp_path):
    path = str(tmp_path / "chat.db")
    store = ConversationStore(path)
    direct = store.create_conversation(database_id=0, database_name="  数字库  ")
    draft = store.create_conversation(database_name="尚未选择")
    assert store.get_conversation(draft)["database_name"] is None
    assert store.bind_or_create(draft, "0", database_name="文本库") == draft
    before = store.get_conversation(draft)
    assert store.bind_or_create(draft, "0", database_name="同目标新名称") == draft
    assert store.get_conversation(draft) == before
    other = store.bind_or_create(draft, "live:mysql", target_revision="v1", database_name="线上库")
    changed = store.bind_or_create(other, "live:mysql", target_revision="v2", database_name="测试库")
    assert {row["id"]: row["database_name"] for row in ConversationStore(path).list_conversations()} == {
        direct: "数字库", draft: "文本库", other: "线上库", changed: "测试库",
    }


def test_only_committed_replies_refresh_name(tmp_path):
    store = ConversationStore(str(tmp_path / "chat.db"))
    cid = store.create_conversation(database_id="orders", database_name="旧库名")
    turn = dict(question="订单", title="统计", database_id="orders", content="回答",
                sql="SELECT 1", status="success", error=None, thinking=None)
    assert store.append_turn(cid, 0, **turn, meta={
        "db_name": "另一库", "database_connection_id": "other",
    }) is None
    with pytest.raises(TypeError):
        store.append_turn(cid, 0, **turn, meta={"db_name": "失败", "invalid": object()})
    assert store.get_conversation(cid)["database_name"] == "旧库名"
    reply = store.append_turn(cid, 0, **turn, meta={"db_name": "订单库"})
    assert reply and store.get_conversation(cid)["database_name"] == "订单库"
    assert store.append_turn(cid, 0, **turn, meta={"db_name": "迟到回复"}) is None
    reply = store.append_turn(cid, reply, **turn, meta={})
    assert reply and store.get_conversation(cid)["database_name"] == "订单库"
    reply = store.replace_last_assistant(cid, reply, content="重试", meta={"db_name": "新订单库"})
    assert reply and store.get_conversation(cid)["database_name"] == "新订单库"
    for meta in ({"db_name": " \t"}, {"db_name": 5}, {"db_name": "历史预览", "history_preview": True}):
        reply = store.replace_last_assistant(cid, reply, content="重试", meta=meta)
        assert reply and store.get_conversation(cid)["database_name"] == "新订单库"


def test_upgrade_does_not_turn_display_names_into_binding_or_memory_revisions(tmp_path):
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY, title TEXT, database_id TEXT, summary TEXT DEFAULT '',
                facts TEXT DEFAULT '[]', message_count INTEGER DEFAULT 0, created_at REAL, updated_at REAL
            );
            INSERT INTO conversations (id, title, database_id, created_at, updated_at)
                VALUES ('a','订单统计','orders',1,1), ('b','未确认','0',2,2);
        """)
    store = ConversationStore(path)
    with store.database.connect() as db:
        for cid, target in (("a", "orders"), ("b", 0)):
            db.execute(
                """INSERT INTO chat_messages (conversation_id,role,meta,created_at)
                   VALUES (?, 'assistant', ?, 1)""",
                (cid, json.dumps({"database_connection_id": target, "db_name": "原名"})),
            )
    old = store.get_conversation("a")
    _, _, revision = store.memory_snapshot("a", limit=1)
    assert store.list_conversations(search="统计")[0]["database_name"] == "原名"
    assert store.list_conversations(limit=1)[0]["database_name"] is None
    assert store.get_conversation("a") == old
    with store.database.connect() as db:
        db.execute("UPDATE conversations SET database_name='新显示名' WHERE id='a'")
    assert store.update_memory("a", "原有记忆", [], expected_revision=revision)
    assert store.list_conversations(search="订单")[0]["database_name"] == "新显示名"
    assert store.get_conversation("a")["updated_at"] == 1


def test_sidebar_reads_only_matching_names_in_one_query():
    with closing(ConversationStore(":memory:")) as store:
        numeric = store.create_conversation(database_id=0)
        text = store.create_conversation(database_id="0")
        live = store.create_conversation(database_id="live:mysql", target_revision="v1")
        empty = store.create_conversation(database_id=0)
        with store.database.connect() as db:
            def old(cid, name, role="assistant", **metadata):
                db.execute(
                    """INSERT INTO chat_messages (conversation_id, role, meta, created_at)
                       VALUES (?, ?, ?, 1)""",
                    (cid, role, json.dumps({"db_name": name, **metadata})),
                )

            old(numeric, "旧订单", database_connection_id=0)
            old(numeric, "订单", database_connection_id=0)
            old(numeric, "用户输入", role="user", database_connection_id=0)
            old(numeric, "预览", database_connection_id=0, history_preview=True)
            old(numeric, "无来源")
            old(numeric, "同形字符串", database_connection_id="0")
            old(numeric, "布尔值", database_connection_id=False)
            old(numeric, "冲突", database_connection_id=0, db_target="live:mysql")
            old(numeric, " \t", database_connection_id=0)
            old(numeric, "\u3000", database_connection_id=0)
            old(numeric, "\ud800", database_connection_id=0)
            old(numeric, {"name": "无效类型"}, database_connection_id=0)
            old(text, "独立库", database_connection_id="0")
            old(text, "同形整数", database_connection_id=0)
            old(live, "原连接", db_target="live:mysql", target_revision="v1")
            old(live, "旧版本", database_connection_id="live:mysql", target_revision="v0")
            old(live, "无版本", database_connection_id="live:mysql")
            db.execute(
                """INSERT INTO chat_messages (conversation_id,role,meta,created_at)
                   VALUES (?, 'assistant', 'invalid-json', 2)""", (numeric,),
            )
        statements = []
        db.set_trace_callback(statements.append)
        rows = store.list_conversations()
        assert len(statements) == 1
        assert {row["id"]: row["database_name"] for row in rows} == {
            numeric: "订单", text: "独立库", live: "原连接", empty: None,
        }
        assert all("previous_database_name" not in row for row in rows)


def test_duplicate_source_cannot_supply_display_name_or_prompt_memory(tmp_path):
    store = ConversationStore(str(tmp_path / "old.db"))
    cid = store.create_conversation(database_id="orders")
    with store.database.connect() as db:
        db.execute(
            """INSERT INTO chat_messages (conversation_id, role, content, meta, created_at)
               VALUES (?, 'assistant', '其他库的内容', ?, 1)""",
            (cid, '{"database_connection_id":"orders","database_connection_id":"other","db_name":"其他库"}'),
        )
    assert store.list_conversations()[0]["database_name"] is None
    assert store.memory_snapshot(cid, limit=2) is None
    assert store.get_messages(cid)[0]["meta"] == {}
