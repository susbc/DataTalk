"""离线复现检索与索引重建、持久化、向量服务响应之间的错位。"""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from core import embedding_factory
from core.embedding_factory import EmbeddingFactory
from core.retrieval.bm25_tfidf import KnowledgeRetriever


def _retriever(*, dense=True, model="local"):
    if dense:
        pytest.importorskip("faiss")
    factory = EmbeddingFactory(provider="offline", model=model, dimensions=2)
    factory.get_embeddings_batch = Mock(side_effect=lambda docs: np.tile(np.float32([1, 0]), (len(docs), 1)))
    factory.get_embedding = Mock(return_value=np.float32([1, 0]))
    return KnowledgeRetriever({"index_type": "flat" if dense else None}, embedding_factory=factory)


def _index(owner, source, text):
    owner.retriever.index_documents([text], [{"database_id": source, "name": "orders"}])


def test_search_does_not_return_another_databases_same_named_table_during_rebuild():
    owner = _retriever()
    _index(owner, 0, "orders before")

    def switch(_query):
        _index(owner, "0", "orders another database")
        return np.float32([1, 0])

    owner.embedding_factory.get_embedding.side_effect = switch
    assert owner.retrieve_all("orders", database_id=0) == []
    owner.embedding_factory.get_embedding.side_effect = None
    assert owner.retrieve_all("orders", database_id=0) == []
    assert owner.retrieve_all("orders", database_id="0")[0][0]["content"] == "orders another database"


def test_failed_rebuild_does_not_publish_partial_index():
    owner = _retriever()
    _index(owner, 0, "orders before")
    owner.embedding_factory.get_embeddings_batch.side_effect = RuntimeError("interrupted")
    with pytest.raises(RuntimeError):
        _index(owner, "other", "orders partial")
    assert owner.retrieve_all("orders", database_id="other") == []
    assert owner.retrieve_all("orders", database_id=0)[0][0]["content"] == "orders before"


def test_single_symbol_tables_can_be_retrieved_without_faiss():
    owner = _retriever(dense=False)
    owner.retriever.index_documents(["x", "甲"], [{"database_id": "s"}] * 2)
    for text in ["x", "甲"]:
        assert [r["content"] for r, _ in owner.retrieve_all(text, database_id="s")] == [text]


def test_disk_overwrite_with_sparse_only_snapshot_does_not_resurrect_old_vectors(tmp_path):
    old = _retriever()
    _index(old, "old", "secret")
    assert old.save_index(str(tmp_path))
    new = _retriever(dense=False)
    _index(new, "new", "orders")
    assert new.save_index(str(tmp_path))
    reloaded = _retriever()
    assert reloaded.load_index(str(tmp_path))
    assert reloaded.retrieve_all("secret", database_id="new") == []
    assert reloaded.retrieve_all("orders", database_id="new")
    reloaded.embedding_factory.get_embeddings_batch.assert_not_called()
    reloaded.embedding_factory.get_embedding.assert_not_called()


def test_disk_vector_reuse_requires_compatible_model(tmp_path):
    old = _retriever()
    _index(old, "alpha", "orders")
    assert old.save_index(str(tmp_path))
    same = _retriever()
    assert same.load_index(str(tmp_path))
    assert same.retrieve_all("unrelated", database_id="alpha")
    same.embedding_factory.get_embeddings_batch.assert_not_called()
    other = _retriever(model="other")
    assert other.load_index(str(tmp_path))
    assert not other.retrieve_all("unrelated", database_id="alpha")
    assert other.retrieve_all("orders", database_id="alpha")
    other.embedding_factory.get_embeddings_batch.assert_not_called()


def test_corrupt_legacy_snapshot_cannot_replace_working_index(tmp_path):
    owner = _retriever(dense=False)
    _index(owner, "stable", "orders")
    path = tmp_path / "documents.json"
    path.write_text(json.dumps({"documents": [False], "metadata": [{}]}))
    assert not owner.load_index(str(tmp_path))
    assert owner.retrieve_all("orders", database_id="stable")
    path.write_text(json.dumps({"documents": ["legacy"], "metadata": [{"database_id": "old"}]}))
    assert owner.load_index(str(tmp_path))
    assert owner.retrieve_all("legacy", database_id="old")


@pytest.mark.parametrize("provider", ["openai", "dashscope"])
def test_malformed_remote_rows_are_retried_and_permutations_reordered(provider, monkeypatch):
    factory = EmbeddingFactory(provider=provider, dimensions=2)
    call = Mock()
    malformed = [(0, [7, 8]), (0, [9, 10])]
    valid = [(1, [0, 1]), (0, [1, 0])]
    if provider == "openai":
        factory._openai_client = Mock()
        factory._openai_client.embeddings.create = call
        call.side_effect = [
            SimpleNamespace(data=[SimpleNamespace(index=i, embedding=v) for i, v in rows])
            for rows in (malformed, valid)
        ]
    else:
        monkeypatch.setattr(embedding_factory, "DASHSCOPE_AVAILABLE", True)
        monkeypatch.setattr(embedding_factory, "_DashScopeTextEmbedding", SimpleNamespace(call=call))
        call.side_effect = [
            SimpleNamespace(status_code=200, output={"embeddings": [
                {"text_index": i, "embedding": v} for i, v in rows
            ]}) for rows in (malformed, valid)
        ]
    assert np.isfinite(factory.get_embeddings_batch(["orders", "sales"])).all()
    assert not factory._cache and not factory.cache_persistable
    np.testing.assert_array_equal(factory.get_embeddings_batch(["orders", "sales"]), [[1, 0], [0, 1]])
    assert call.call_count == 2


def test_single_remote_fallback_and_caller_mutation_cannot_poison_cache():
    factory = EmbeddingFactory(provider="openai", dimensions=2)
    factory._openai_client = Mock()
    create = factory._openai_client.embeddings.create
    create.side_effect = [TimeoutError(), SimpleNamespace(data=[SimpleNamespace(index=0, embedding=[7, 8])])]
    factory.get_embedding("orders")
    row = factory.get_embedding("orders")
    np.testing.assert_array_equal(row, [7, 8])
    row[:] = 9
    np.testing.assert_array_equal(factory.get_embedding("orders"), [7, 8])
    assert create.call_count == 2


def test_non_integer_numeric_sources_do_not_alias_database_zero():
    owner = _retriever(dense=False)
    owner.retriever.index_documents(
        ["orders int", "orders bool", "orders float", "orders text"],
        [{"database_id": source} for source in (0, False, 0.0, "0")],
    )
    assert [r["content"] for r, _ in owner.retrieve_all("orders", database_id=0)] == ["orders int"]
    assert not owner.retrieve_all("orders", database_id=False)


def test_rebuild_publishes_after_embedding_without_blocking_readers():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    owner = _retriever()
    _index(owner, "first", "orders previous")
    started, finish = Event(), Event()

    def slow_batch(_):
        started.set()
        assert finish.wait(5)
        return np.float32([[1, 0]])

    owner.embedding_factory.get_embeddings_batch.side_effect = slow_batch
    with ThreadPoolExecutor(max_workers=2) as pool:
        rebuild = pool.submit(_index, owner, "second", "orders next")
        try:
            assert started.wait(5)
            read = pool.submit(owner.retrieve_all, "orders", database_id="first")
            assert read.result(timeout=3)[0][0]["content"] == "orders previous"
            assert not owner.retrieve_all("orders", database_id="second")
        finally:
            finish.set()
        rebuild.result(timeout=5)
    assert not owner.retrieve_all("orders", database_id="first")
    assert owner.retrieve_all("orders", database_id="second")[0][0]["content"] == "orders next"


def test_interrupted_save_keeps_previous_document_and_vectors(tmp_path):
    owner = _retriever()
    _index(owner, "first", "orders previous")
    assert owner.save_index(str(tmp_path))
    owner.retriever.index_documents(["orders next"], [{"database_id": "second", "bad": object()}])
    assert not owner.save_index(str(tmp_path))
    other = _retriever()
    assert other.load_index(str(tmp_path))
    assert other.retrieve_all("unrelated", database_id="first")[0][0]["content"] == "orders previous"
    assert not other.retrieve_all("orders", database_id="second")


def test_reordered_dashscope_batches_restart_positions_and_preserve_duplicate_text(monkeypatch):
    factory = EmbeddingFactory(provider="dashscope", dimensions=2)

    def fake(**kwargs):
        entries = [
            {"embedding": [int(text), 1], "text_index": i} for i, text in enumerate(kwargs["input"])
        ]
        return SimpleNamespace(status_code=200, output={"embeddings": entries[::-1]})

    monkeypatch.setattr(embedding_factory, "DASHSCOPE_AVAILABLE", True)
    monkeypatch.setattr(embedding_factory, "_DashScopeTextEmbedding", SimpleNamespace(call=fake))
    inputs = [str(i) for i in range(28)] + ["2", "26"]
    expected = [[int(text), 1] for text in inputs]
    np.testing.assert_array_equal(factory.get_embeddings_batch(inputs), expected)
    np.testing.assert_array_equal(factory.get_embedding("26"), [26, 1])
