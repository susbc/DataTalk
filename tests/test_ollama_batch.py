"""Ollama 使用 HTTP 替身，覆盖批量向量、旧接口与服务故障。"""
from unittest.mock import Mock

import numpy as np
import pytest
import requests

from core.embedding_factory import EmbeddingFactory


def response(payload, status=200):
    result = Mock(status_code=status)
    result.json.return_value = payload
    if status >= 400:
        result.raise_for_status.side_effect = requests.HTTPError(response=result)
    return result


@pytest.fixture
def ollama():
    factory = EmbeddingFactory(
        provider="ollama", model="local", dimensions=3, api_base="http://test.invalid/",
    )
    factory._ollama_session = Mock()
    return factory, factory._ollama_session.post


def test_cold_batch_500_documents_and_warm_cache(ollama):
    factory, post = ollama
    documents = [f"table_{i}" for i in range(500)]

    def embed(url, *, json, timeout):
        assert url == "http://test.invalid/api/embed"
        assert json["model"] == "local" and timeout > 0
        return response({"embeddings": [[int(text.split("_")[1]), 1] for text in json["input"]]})

    post.side_effect = embed
    assert factory.get_embeddings_batch([]).shape == (0, 3)
    vectors = factory.get_embeddings_batch(documents + documents[:4])
    assert vectors.dtype == np.float32 and vectors.shape == (504, 3)
    assert [len(call.kwargs["json"]["input"]) for call in post.call_args_list] == [32] * 15 + [20]
    np.testing.assert_array_equal(vectors[:500, 0], np.arange(500))
    np.testing.assert_array_equal(vectors[:4], vectors[-4:])
    np.testing.assert_array_equal(vectors[:, 2], 0)

    post.reset_mock()
    np.testing.assert_array_equal(factory.get_embeddings_batch(documents[::-1]), vectors[:500][::-1])
    np.testing.assert_array_equal(factory.get_embedding("table_8"), [8, 1, 0])
    post.assert_not_called()
    assert factory.cache_persistable


@pytest.mark.parametrize("status", [404, 405])
def test_old_server_probed_once_then_uses_legacy_endpoint(ollama, status):
    factory, post = ollama
    post.side_effect = [
        response({}, status),
        response({"embedding": [1, 2, 3, 4]}),
        response({"embedding": [4, 5, 6, 7]}),
        response({"embedding": [7, 8, 9, 10]}),
    ]
    rows = factory.get_embeddings_batch(["a", "b", "a"])
    np.testing.assert_array_equal(rows, [[1, 2, 3], [4, 5, 6], [1, 2, 3]])
    np.testing.assert_array_equal(factory.get_embedding("c"), [7, 8, 9])
    assert [call.args[0].split("/")[-1] for call in post.call_args_list] == [
        "embed", "embeddings", "embeddings", "embeddings",
    ]
    assert [call.kwargs["json"]["prompt"] for call in post.call_args_list[1:]] == ["a", "b", "c"]
    assert factory.cache_persistable


@pytest.mark.parametrize("failure", [requests.Timeout(), response({}, 503), response({}, 429)])
def test_transient_failure_stops_requests_and_only_retries_uncached_rows(ollama, failure):
    factory, post = ollama
    texts = [f"item_{i}" for i in range(100)]
    post.side_effect = [
        response({"embeddings": [[3, 4, 5]] * 32}), failure,
        response({"embeddings": [[6, 7, 8]]}),
    ]
    rows = factory.get_embeddings_batch(texts)
    assert post.call_count == 2
    assert rows.shape == (100, 3) and np.isfinite(rows).all()
    np.testing.assert_array_equal(rows[31], [3, 4, 5])
    assert not factory.cache_persistable
    retried = factory.get_embeddings_batch([texts[3], texts[50], texts[50]])
    np.testing.assert_array_equal(retried, [[3, 4, 5], [6, 7, 8], [6, 7, 8]])
    assert post.call_args.kwargs["json"]["input"] == [texts[50]]
    assert not factory.cache_persistable


def test_missing_model_does_not_trigger_per_document_failures(ollama):
    factory, post = ollama
    post.return_value = response({"error": "model not found"}, 404)
    assert factory.get_embeddings_batch([f"doc_{i}" for i in range(500)]).shape == (500, 3)
    assert post.call_count <= 2
    assert not factory.cache_persistable


@pytest.mark.parametrize("data", [
    [], [[1, 2]], [[], []], [[1], [2, 3]], [[1], [np.nan]], [[np.inf], [3]], [1, 2],
    [[[1]], [[2]]], [["x"], ["y"]],
])
def test_invalid_response_does_not_pollute_cache(ollama, data):
    factory, post = ollama
    post.return_value = response({"embeddings": data})
    rows = factory.get_embeddings_batch(["orders", "customers", "orders"])
    assert rows.shape == (3, 3) and np.isfinite(rows).all()
    np.testing.assert_array_equal(rows[0], rows[2])
    assert not factory.cache_persistable and not factory._cache
    post.assert_called_once()


def test_model_failure_and_intentional_offline_embeddings_have_distinct_cache_policies():
    remote = EmbeddingFactory(provider="openai", dimensions=3)
    remote._openai_client = Mock()
    remote._openai_client.embeddings.create.side_effect = TimeoutError()
    assert remote.get_embedding("orders").shape == (3,)
    assert not remote.cache_persistable
    with pytest.raises(AttributeError):
        remote.cache_persistable = True
    offline = EmbeddingFactory(provider="offline", dimensions=3)
    assert offline.get_embedding("orders").shape == (3,)
    assert offline.cache_persistable
