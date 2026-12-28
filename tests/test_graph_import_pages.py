"""两个图谱入口的真实 Streamlit 控件，共用内存上传和模拟 Neo4j 边界。"""

import hashlib
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from app.pages import knowledge_management
from core.knowledge import backup
from core.knowledge.neo4j_client import Neo4jClient


@pytest.fixture(params=["builder", "management"])
def page(request, monkeypatch):
    client = Neo4jClient("bolt://unused", "test", "test")
    client.driver = Mock()
    preview = {"nodes": 0, "relationships": 0, "concepts": 0, "databases": [], "revision": "first"}
    client.preview_knowledge_graph = Mock(return_value=preview)
    client.import_knowledge_graph = Mock(return_value={"nodes": 3, "relationships": 2})
    client.execute_write_transaction = Mock(side_effect=AssertionError("页面测试不得执行真实写入"))
    ctx = SimpleNamespace(neo4j_client=client, refresh_knowledge_index=Mock())
    data = SimpleNamespace(
        doc=knowledge_management.get_knowledge_graph_template(), keys=[], occupied=False,
        client=client, ctx=ctx, preview=preview,
    )

    def query(statement, **kwargs):
        if statement == backup.GRAPH_COUNTS:
            return [{"nodes": int(data.occupied), "relationships": 0}]
        if "RETURN 1 LIMIT 1" in statement:
            return [{"1": 1}] if data.occupied else []
        return []

    def upload(label, **kwargs):
        # AppTest 1.29 没有上传 API。与浏览器一样，控件换键后不再携带旧文件。
        data.keys.append(kwargs.get("key"))
        if data.keys[-1] != data.keys[0]:
            return None
        file = io.BytesIO(json.dumps(data.doc, ensure_ascii=False).encode())
        file.name = "same-name.json"
        file.size = len(file.getvalue())
        return file

    client.execute_query = Mock(side_effect=query)
    monkeypatch.setattr(st, "file_uploader", upload)
    monkeypatch.setattr(knowledge_management, "NEO4J_ENABLED", True)
    monkeypatch.setattr(backup, "restore_graph", Mock())
    app = AppTest.from_string("""
import streamlit as st
from app.pages import kg_builder, knowledge_management
if st.session_state.entry == "builder":
    kg_builder.show_update()
    kg_builder._render_file_builder()
else:
    knowledge_management.show_knowledge_management()
""", default_timeout=15)
    app.session_state["entry"] = request.param
    app.session_state["initialized"] = True
    app.session_state["app_context"] = ctx
    app.session_state["kg_connected"] = True
    app.session_state["kg_neo4j_client"] = client
    data.app = app
    return data


def _run(app):
    app.run()
    assert not app.exception and not app.error


def _control(controls, label):
    widget, = [item for item in controls if item.label == label]
    return widget


def _review(page):
    page.preview.update(nodes=3, relationships=2, databases=[{"database_id": 1, "name": "example_db"}])
    app = page.app
    _run(app)
    assert _control(app.button, "覆盖并导入").disabled
    confirm = _control(app.checkbox, "确认覆盖以上内容")
    confirm.check()
    _run(app)
    assert not _control(app.button, "覆盖并导入").disabled
    page.client.import_knowledge_graph.assert_not_called()
    return confirm.key


@pytest.mark.parametrize("overwrite", [False, True])
def test_template_uses_validated_preview_and_commits_once(page, overwrite):
    app = page.app
    if overwrite:
        confirm_key = _review(page)
    else:
        _run(app)
    assert any("1 张表、1 个字段、2 条关系" in c.value for c in app.caption)
    page.client.preview_knowledge_graph.assert_called_with(page.doc)
    page.client.import_knowledge_graph.assert_not_called()
    submit = _control(app.button, "覆盖并导入" if overwrite else "直接导入")
    submit.click()
    _run(app)
    # AppTest 1.29 会在旧树中保留已删除的勾选框，核对实际会话中的控件状态。
    if overwrite:
        assert confirm_key not in app.session_state
    else:
        _run(app)
    assert submit.key not in app.session_state
    page.client.import_knowledge_graph.assert_called_once_with(
        page.doc, overwrite=overwrite, expected_preview=page.preview,
    )
    page.ctx.refresh_knowledge_index.assert_called_once_with()
    assert app.session_state["app_context"] is page.ctx
    assert page.keys[0] != page.keys[-1]


@pytest.mark.parametrize("change", ["upload", "graph"])
def test_confirmation_does_not_survive_same_name_or_same_count_change(page, change):
    old_key = _review(page)
    if change == "upload":
        page.doc["nodes"][1]["properties"]["description"] = "修改后的表注释"
    else:
        page.preview["revision"] = "second"
    _run(page.app)
    confirm = _control(page.app.checkbox, "确认覆盖以上内容")
    assert not confirm.value and confirm.key != old_key
    assert _control(page.app.button, "覆盖并导入").disabled
    page.client.import_knowledge_graph.assert_not_called()


def test_valid_backup_cannot_restore_to_a_nonempty_target(page):
    graph = {"nodes": [{"id": 0, "labels": ["Process"], "props": {"name": "etl"}}], "edges": []}
    page.doc = {"format": backup.FORMAT, "version": 1, **graph,
                "sha256": hashlib.sha256(backup._json(graph)).hexdigest()}
    page.occupied = True
    _run(page.app)
    assert any("恢复目标必须是空图库" in warning.value for warning in page.app.warning)
    assert not any(button.label == "恢复完整图谱" for button in page.app.button)
    backup.restore_graph.assert_not_called()
    page.client.preview_knowledge_graph.assert_not_called()
    page.client.import_knowledge_graph.assert_not_called()
    page.client.execute_write_transaction.assert_not_called()


def test_retry_after_index_error_does_not_resubmit_graph(page):
    app = page.app
    page.ctx.refresh_knowledge_index.side_effect = [RuntimeError("index unavailable"), None]
    _run(app)
    _control(app.button, "直接导入").click()
    _run(app)
    assert app.session_state["_graph_index_pending"]
    assert any("无需重复写入" in w.value for w in app.warning)
    _control(app.button, "重试刷新索引").click()
    _run(app)
    assert "_graph_index_pending" not in app.session_state
    assert page.ctx.refresh_knowledge_index.call_count == 2
    page.client.import_knowledge_graph.assert_called_once()
