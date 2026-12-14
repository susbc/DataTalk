"""知识库向量缓存的来源隔离、逐表更新和损坏恢复。"""

from unittest.mock import Mock

import numpy as np
import pytest

from core.app_context import ApplicationContext
from core.embedding_factory import EmbeddingFactory
from core.retrieval.bm25_tfidf import FAISS_AVAILABLE, KnowledgeRetriever

pytestmark = pytest.mark.skipif(not FAISS_AVAILABLE, reason="requires FAISS")


def _load(tmp_path, tables, *, db="a", model="local", dim=16, enabled=True):
    config = {
        "sqlite_path": str(tmp_path / f"{db}.db"),
        "faiss_enabled": enabled,
        "index_cache_enabled": True,
        "index_cache_dir": str(tmp_path / "index"),
    }
    factory = EmbeddingFactory(provider="offline", model=model, dimensions=dim)
    factory.get_embeddings_batch = Mock(wraps=factory.get_embeddings_batch)
    ctx = ApplicationContext(config)
    ctx._db_client = Mock()
    ctx._db_client.get_table_schema.return_value = tables
    ctx._knowledge_retriever = KnowledgeRetriever(
        config=ctx._retriever_config(config), embedding_factory=factory
    )
    ctx._load_knowledge_base()
    result = ctx.knowledge_retriever.retriever
    assert [m["name"] for m in result.doc_metadata] == [t["table_name"] for t in tables]
    if enabled:
        assert result.dense_embedder.index.ntotal == len(tables)
        assert result.dense_embedder.index.d == dim
    else:
        assert result.dense_embedder.index is None
    return factory.get_embeddings_batch, result.dense_embedder.embedding_matrix


def test_cache_refreshes_only_changed_tables_and_preserves_row_order(tmp_path):
    a = {"table_name": "sensitive_orders", "columns": "id"}
    b = {"table_name": "products"}
    first, matrix = _load(tmp_path, [a, b])
    first.assert_called_once_with(["sensitive_orders", "products"])
    warm, swapped = _load(tmp_path, [b, a])
    warm.assert_not_called()
    np.testing.assert_array_equal(swapped, matrix[::-1])
    updated, _ = _load(tmp_path, [dict(a, columns="id,cost"), b])
    updated.assert_called_once_with(["sensitive_orders"])
    removed, _ = _load(tmp_path, [b])
    removed.assert_not_called()
    added, _ = _load(tmp_path, [a, b])
    added.assert_called_once_with(["sensitive_orders"])
    files = list((tmp_path / "index").iterdir())
    assert len(files) == 1
    with np.load(files[0], allow_pickle=False) as data:
        assert set(data.files) == {"keys", "vectors"}
        assert all(len(key) == 64 for key in data["keys"])


@pytest.mark.parametrize("change", [{"db": "b"}, {"model": "new-model"}, {"dim": 8}])
def test_cache_never_crosses_sources_or_models(tmp_path, change):
    tables = [{"table_name": "orders"}]
    _load(tmp_path, tables)
    cold, _ = _load(tmp_path, tables, **change)
    cold.assert_called_once_with(["orders"])


def test_invalid_cache_and_disabled_faiss(tmp_path):
    tables = [{"table_name": "orders"}]
    _load(tmp_path, tables)
    cache = next((tmp_path / "index").iterdir())
    cache.write_bytes(b"partial")
    rebuilt, _ = _load(tmp_path, tables)
    rebuilt.assert_called_once_with(["orders"])
    disabled, _ = _load(tmp_path, [{"table_name": "other"}], enabled=False)
    disabled.assert_not_called()


def test_cache_write_failure_keeps_the_in_memory_index(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(Path, "replace", Mock(side_effect=PermissionError()))
    cold, _ = _load(tmp_path, [{"table_name": "products"}])
    cold.assert_called_once_with(["products"])
    assert not list((tmp_path / "index").iterdir())


def test_fallback_vectors_are_never_written_to_disk(tmp_path):
    from core.retrieval.vector_cache import VectorCache

    factory = EmbeddingFactory(provider="ollama", model="sample", dimensions=8)
    factory._ollama_session = Mock()
    factory._ollama_session.post.side_effect = TimeoutError()
    cache = VectorCache(
        tmp_path, "local", [{"name": "orders"}], factory, index_type="flat", configured_dim=8
    )
    matrix = cache.resolve(["orders"], factory.get_embeddings_batch)
    assert matrix.shape == (1, 8)
    assert not factory.cache_persistable and not cache.path.exists()


def test_lru_reuses_vectors_without_retaining_raw_queries():
    factory = EmbeddingFactory(provider="offline", dimensions=8)
    factory._cache_max_size = 2
    factory._get_tfidf_fallback = Mock(wraps=factory._get_tfidf_fallback)
    query = "查询内部订单 SELECT * FROM orders"
    vectors = factory.get_embeddings_batch([query, "第二条"])
    np.testing.assert_array_equal(factory.get_embedding(query), vectors[0])
    factory.get_embedding("第三条")
    assert len(factory._cache) == 2
    assert all(isinstance(key, bytes) and len(key) == 32 for key in factory._cache)
    np.testing.assert_array_equal(factory.get_embeddings_batch([query])[0], vectors[0])
    assert factory._get_tfidf_fallback.call_count == 3
