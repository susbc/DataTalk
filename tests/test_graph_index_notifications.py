"""多实例仅共享图谱失效通知。所有文件和图谱读写替身都在测试内隔离。"""

import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from core.app_context import ApplicationContext
from core.embedding_factory import EmbeddingFactory
from core.knowledge.graph_versions import GraphVersions
from core.retrieval.bm25_tfidf import KnowledgeRetriever


def _client(user="alice", database="warehouse", uri="bolt://graph.test:7687"):
    return SimpleNamespace(uri=uri, database=database, user=user, driver=True)


def _publish_in_another_process(directory, count=1):
    code = """
import sys
from types import SimpleNamespace
from core.knowledge.graph_versions import GraphVersions

store = GraphVersions(sys.argv[1])
client = SimpleNamespace(uri="bolt://bob:password@graph.test:7687", user="bob", database="warehouse")
for _ in range(int(sys.argv[2])):
    assert store.revision(client, publish=True).available
"""
    subprocess.run([sys.executable, "-B", "-c", code, str(directory), str(count)],
                   cwd=Path(__file__).resolve().parents[1], check=True, timeout=15)


def _app(ctx):
    app = AppTest.from_string("""
import streamlit as st
from app.graph_updates import (
    follow_graph_updates, show_update, refresh_graph, show_manual_index_refresh,
)
follow_graph_updates(st.session_state.app_context)
show_update()
show_manual_index_refresh()
if "_graph_update" not in st.session_state and st.button("write", key="write"):
    refresh_graph("written")
""")
    app.session_state.app_context = ctx
    _run(app)
    return app


def _run(app):
    app.run()
    assert not app.exception and not app.error


def test_concurrent_publishers_share_only_an_opaque_counter(tmp_path):
    store = GraphVersions(tmp_path)
    client = _client()
    assert store.revision(client).shared == 0 and not store.path.exists()
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(_publish_in_another_process, [tmp_path] * 4, [6] * 4))
    assert store.revision(client).shared == 24
    assert store.revision(_client(user="bob")).shared == 24
    assert store.revision(_client(database="other")).shared == 0
    assert store.revision(_client(uri="bolt://other:7687")).shared == 0
    assert GraphVersions(tmp_path / "other").revision(client).shared == 0
    data = store.path.read_bytes()
    assert not any(word in data for word in (b"alice", b"bob", b"password", b"warehouse", b"graph.test"))
    assert list(tmp_path.iterdir()) == [store.path]


def test_unrelated_db_is_untouched_and_local_notifications_still_work(tmp_path):
    store = GraphVersions(tmp_path)
    with sqlite3.connect(store.path) as db:
        db.execute("CREATE TABLE orders(id INTEGER)")
    original = store.path.read_bytes()
    ctx = SimpleNamespace(neo4j_client=_client(), graph_versions=store, refresh_knowledge_index=Mock())
    second = SimpleNamespace(neo4j_client=_client("bob"), graph_versions=GraphVersions(tmp_path),
                             refresh_knowledge_index=Mock())
    a, b = _app(ctx), _app(second)
    a.button(key="write").click()
    _run(a)
    _run(b)
    _run(b)
    ctx.refresh_knowledge_index.assert_called_once_with()
    second.refresh_knowledge_index.assert_called_once_with()
    assert any("无法共享" in w.value for w in a.warning)
    assert store.path.read_bytes() == original


@pytest.mark.parametrize("button", ["write", "graph_manual_refresh"])
def test_index_failure_retries_without_republishing_notifications(tmp_path, button):
    store = GraphVersions(tmp_path)
    ctx = SimpleNamespace(neo4j_client=_client(), graph_versions=store,
                          refresh_knowledge_index=Mock(side_effect=[RuntimeError("offline"), None]))
    app = _app(ctx)
    app.button(key=button).click()
    _run(app)
    _run(app)
    assert app.session_state["_graph_index_pending"]
    assert store.revision(ctx.neo4j_client).shared == 1
    assert ctx.refresh_knowledge_index.call_count == 1
    next(b for b in app.button if b.label == "重试刷新索引").click()
    _run(app)
    assert "_graph_index_pending" not in app.session_state
    assert store.revision(ctx.neo4j_client).shared == 1
    assert ctx.refresh_knowledge_index.call_count == 2


def test_write_while_refreshing_is_not_acknowledged_prematurely(tmp_path):
    store = GraphVersions(tmp_path)
    client = _client()
    refresh = Mock()
    ctx = SimpleNamespace(neo4j_client=client, graph_versions=store, refresh_knowledge_index=refresh)
    app = _app(ctx)
    _publish_in_another_process(tmp_path)

    def race():
        if refresh.call_count == 1:
            store.revision(client, publish=True)

    refresh.side_effect = race
    _run(app)
    assert refresh.call_count == 1
    _run(app)
    _run(app)
    assert refresh.call_count == 2 and store.revision(client).shared == 2


def _graph_context(directory):
    config = {"data_dir": directory, "neo4j_enabled": True, "faiss_enabled": False}
    ctx = ApplicationContext(config)
    ctx._neo4j_client = _client()
    ctx._knowledge_retriever = KnowledgeRetriever(
        config=ctx._retriever_config(config),
        embedding_factory=EmbeddingFactory(provider="offline", dimensions=8),
    )
    return ctx


def test_cross_process_update_during_startup_and_unordered_reread(tmp_path):
    ctx = _graph_context(tmp_path)
    rows = [{"name": "orders", "database_id": 1}, {"name": "returns", "database_id": 1}]

    def read(*, include_relationships):
        if not ctx.graph_versions.path.exists():
            _publish_in_another_process(tmp_path)
            return {"tables": rows[:1]}
        return {"tables": list(rows)}

    client = ctx.neo4j_client
    client.get_schema_metadata = Mock(side_effect=read)
    ctx._load_knowledge_base()
    index = ctx.knowledge_retriever.retriever
    assert index.documents == ["orders"]
    app = _app(ctx)
    assert index.documents == ["orders", "returns"]
    assert client.get_schema_metadata.call_count == 2
    index.index_documents = Mock(wraps=index.index_documents)
    rows.reverse()
    app.button(key="graph_manual_refresh").click()
    _run(app)
    _run(app)
    assert ctx.graph_versions.revision(client).shared == 2
    assert client.get_schema_metadata.call_count == 3
    index.index_documents.assert_not_called()


def test_failed_startup_and_failed_retry_wait_for_another_click_without_publishing(tmp_path):
    ctx = _graph_context(tmp_path)
    ctx.neo4j_client.get_schema_metadata = Mock(side_effect=[
        ConnectionError(), ConnectionError(), {"tables": [{"name": "orders", "database_id": 1}]},
    ])
    ctx._load_knowledge_base()
    app = _app(ctx)
    assert app.session_state["_graph_index_pending"]
    for expected in (2, 3):
        next(b for b in app.button if b.label == "重试刷新索引").click()
        _run(app)
        _run(app)
        assert ctx.neo4j_client.get_schema_metadata.call_count == expected
    assert "_graph_index_pending" not in app.session_state
    assert not ctx.graph_versions.path.exists()
    assert ctx.knowledge_retriever.retriever.documents == ["orders"]
