"""会话侧栏的分组、选中态入口与浮层删除流程测试。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from app.sidebar import group_conversations

PROJECT_ROOT = Path(__file__).resolve().parents[1]

pytest.importorskip("streamlit", reason="Streamlit 未安装")
from streamlit.testing.v1 import AppTest  # noqa: E402


class FakeConversationStore:
    """只实现侧栏所需的存储表面，所有数据均留在测试进程内。"""

    def __init__(self):
        now = time.time()
        self.items = [
            {"id": "current", "title": "当前会话", "updated_at": now},
            {"id": "recent", "title": "最近会话", "updated_at": now - 2 * 86400},
            {"id": "earlier", "title": "更早会话", "updated_at": now - 9 * 86400},
        ]
        self.delete_calls: list[str] = []

    def list_conversations(self, limit=200, search=None):
        del limit, search
        return list(self.items)

    def delete_conversation(self, cid: str):
        self.delete_calls.append(cid)
        self.items = [item for item in self.items if item["id"] != cid]


class FakeContext:
    def __init__(self, store):
        self.conversation_store = store


def _launch(tmp_path: Path):
    script = tmp_path / "sidebar_conversations_under_test.py"
    script.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(PROJECT_ROOT)!r})\n"
        "from app.sidebar import _render_conversation_list\n"
        "_render_conversation_list('')\n",
        encoding="utf-8",
    )
    store = FakeConversationStore()
    at = AppTest.from_file(str(script), default_timeout=30)
    at.session_state["app_context"] = FakeContext(store)
    at.session_state["current_conversation_id"] = "current"
    at.run()
    return at, store


def test_group_conversations_by_recency(monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr("app.sidebar.time.time", lambda: now)
    conversations = [
        {"id": "today", "updated_at": now - 3600},
        {"id": "week", "updated_at": now - 2 * 86400},
        {"id": "old", "updated_at": now - 8 * 86400},
    ]

    groups = group_conversations(conversations)

    assert [(label, [item["id"] for item in items]) for label, items in groups] == [
        ("今天", ["today"]),
        ("最近 7 天", ["week"]),
        ("更早", ["old"]),
    ]


def test_selected_conversation_is_clickable_and_has_overflow_menu(tmp_path):
    at, _ = _launch(tmp_path)

    assert not at.exception
    assert at.button(key="conv_current").label == "当前会话"
    assert at.button(key="menu_current").label == "⋯"
    assert all(button.key != "ask_del_current" for button in at.button)
    assert all(button.label != "✕" for button in at.button)
    markdown = "\n".join(item.value for item in at.markdown)
    assert 'class="dt-conv-row is-active"' in markdown
    assert 'class="dt-conv-group">今天</div>' in markdown
    assert 'class="dt-conv-group">最近 7 天</div>' in markdown
    assert "dt-del-ask" not in markdown

    at.button(key="menu_current").click().run()
    assert at.button(key="ask_del_current").label == "删除会话"
    assert any("dt-conv-popover" in item.value for item in at.markdown)


def test_delete_confirmation_stays_in_menu_and_cancel_preserves_item(tmp_path):
    at, store = _launch(tmp_path)

    at.button(key="menu_current").click().run()
    at.button(key="ask_del_current").click().run()

    assert not at.exception
    assert at.session_state["confirm_del_current"] is True
    assert at.button(key="ok_del_current").label == "确认删除"
    assert any("此操作不可撤销" in item.value for item in at.markdown)
    assert store.delete_calls == []

    at.button(key="cancel_del_current").click().run()

    assert not at.exception
    assert "confirm_del_current" not in at.session_state
    assert "menu_open_current" not in at.session_state
    assert store.delete_calls == []
    assert len(store.items) == 3


def test_confirm_deletes_once_and_clears_current_selection(tmp_path):
    at, store = _launch(tmp_path)

    at.button(key="menu_current").click().run()
    at.button(key="ask_del_current").click().run()
    at.button(key="ok_del_current").click().run()

    assert not at.exception
    assert store.delete_calls == ["current"]
    assert at.session_state["current_conversation_id"] is None
    assert "confirm_del_current" not in at.session_state
    assert "menu_open_current" not in at.session_state
    assert all(button.key != "conv_current" for button in at.button)


def test_clicking_another_conversation_switches_to_sql_chat(tmp_path):
    at, store = _launch(tmp_path)

    at.button(key="conv_recent").click().run()

    assert not at.exception
    assert at.session_state["current_conversation_id"] == "recent"
    assert at.session_state["active_nav"] == "SQL 对话"
    assert store.delete_calls == []
