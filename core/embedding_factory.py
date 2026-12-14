"""
Embedding 工厂模块
支持多种 Embedding 模型提供商
"""
import hashlib
from collections import OrderedDict
from threading import Lock
from typing import List, Optional
import numpy as np
from loguru import logger
from core.provider_catalog import OPENAI_DEFAULT_BASE_URL
from core.utils.log_sanitizer import log_safe_exception

_OLLAMA_BATCH_SIZE = 32

try:
    from dashscope import TextEmbedding as _DashScopeTextEmbedding

    DASHSCOPE_AVAILABLE = True
except ImportError:
    _DashScopeTextEmbedding = None
    DASHSCOPE_AVAILABLE = False
    logger.warning("dashscope 未安装，通义千问 Embedding 不可用。安装：pip install dashscope")


class EmbeddingError(Exception):
    """Embedding 相关错误的基类"""
    pass


class EmbeddingProviderError(EmbeddingError):
    """Embedding 提供商 API 错误"""
    pass


class EmbeddingFactory:
    """Embedding 模型工厂"""

    def __init__(self, provider: str = "dashscope", model: str = "text-embedding-v1",
                 api_key: Optional[str] = None, api_base: Optional[str] = None,
                 dimensions: Optional[int] = None):
        """
        初始化 Embedding 工厂

        Args:
            provider: 提供商 (dashscope, openai, local)
            model: 模型名称
            api_key: API 密钥
            api_base: API 基础 URL
        """
        self.provider = provider
        self.model = model
        self.api_key = api_key
        self.api_base = api_base
        self.dimensions = dimensions
        self._cache: OrderedDict[bytes, np.ndarray] = OrderedDict()
        self._cache_lock = Lock()
        self._cache_max_size: int = 10000  # LRU 上限，避免内存无限增长
        self._cache_persistable = True

        # 客户端缓存（避免重复创建）
        self._openai_client = None
        self._ollama_session = None
        self._ollama_legacy = False

        if provider == "dashscope" and not DASHSCOPE_AVAILABLE:
            logger.error("dashscope 未安装，无法使用通义千问 Embedding")

    @property
    def cache_persistable(self) -> bool:
        """本实例曾因外部模型不可用而混入本地向量时，不再持久化索引。"""
        return self._cache_persistable

    def _lookup(self, text: str) -> Optional[np.ndarray]:
        # 文本可能包含完整用户问题或 SQL，LRU 键只保留摘要。
        key = hashlib.sha256(text.encode("utf-8")).digest()
        with self._cache_lock:
            value = self._cache.get(key)
            if value is not None:
                self._cache.move_to_end(key)
            return value

    def _remember(self, text: str, vector: np.ndarray) -> None:
        key = hashlib.sha256(text.encode("utf-8")).digest()
        with self._cache_lock:
            self._cache[key] = vector
            self._cache.move_to_end(key)
            if len(self._cache) > self._cache_max_size:
                self._cache.popitem(last=False)

    def get_embedding(self, text: str) -> np.ndarray:
        """单条请求复用批量校验及降级策略，返回独立数组避免调用方修改缓存。"""
        return self.get_embeddings_batch([text])[0]

    def get_embeddings_batch(self, texts: List[str]) -> np.ndarray:
        """
        批量获取 Embedding 向量

        Args:
            texts: 文本列表

        Returns:
            np.ndarray: Embedding 矩阵 (N x D)
        """
        # 部分从缓存获取
        if not texts:
            return np.empty((0, self._get_embedding_dim()), dtype=np.float32)

        cached = []
        uncached_texts = []
        uncached_indices_by_text = {}

        for i, text in enumerate(texts):
            vector = self._lookup(text)
            if vector is not None:
                cached.append((i, vector))
            else:
                if text not in uncached_indices_by_text:
                    uncached_texts.append(text)
                    uncached_indices_by_text[text] = []
                uncached_indices_by_text[text].append(i)

        # 获取未缓存的
        new_embeddings = []
        if uncached_texts:
            cache_count = len(uncached_texts)
            if self.provider in {"dashscope", "openai"}:
                try:
                    if self.provider == "dashscope":
                        new_embeddings = self._get_dashscope_embeddings_batch(uncached_texts)
                    else:
                        new_embeddings = self._get_openai_embeddings_batch(uncached_texts)
                except Exception as exc:
                    log_safe_exception("batch_embedding", exc, level="warning")
                    # 本地向量只用于当前调用。下一次仍尝试请求对应的模型。
                    cache_count = 0
                    new_embeddings = [self._get_tfidf_fallback(t) for t in uncached_texts]
            elif self.provider == "ollama":
                new_embeddings, cache_count = self._get_ollama_embeddings_batch(uncached_texts)
            else:
                new_embeddings = np.array([self._get_tfidf_fallback(t) for t in uncached_texts])

            # 缓存（LRU 淘汰）
            if len(new_embeddings) != len(uncached_texts):
                raise EmbeddingProviderError(
                    f"Embedding 返回数量不匹配：请求 {len(uncached_texts)}，返回 {len(new_embeddings)}"
                )
            for text, embedding in zip(uncached_texts[:cache_count], new_embeddings):
                self._remember(text, embedding)

        # 合并结果。外部 Embedding 失败时会降级到本地 TF-IDF，不同提供商的
        # 实际维度可能不同，因此这里统一做维度对齐，避免索引构建时报 shape 错。
        target_dim = self._get_embedding_dim()
        result = np.zeros((len(texts), target_dim), dtype=np.float32)
        for i, emb in cached:
            result[i] = self._coerce_embedding_dim(emb, target_dim)
        for text, emb in zip(uncached_texts, new_embeddings):
            normalized = self._coerce_embedding_dim(emb, target_dim)
            for idx in uncached_indices_by_text[text]:
                result[idx] = normalized

        return result

    @classmethod
    def _ordered_vectors(cls, pairs, count: int) -> np.ndarray:
        """按服务端的输入位置对齐。缺失、重复或越界都会使整批失效。"""
        rows = [None] * count
        for position, vector in pairs:
            if (type(position) is not int or not 0 <= position < count
                    or rows[position] is not None or vector is None):
                raise EmbeddingProviderError("Embedding 返回的输入位置无效")
            rows[position] = vector
        return cls._validated_vectors(rows, count)

    def _get_dashscope_embeddings_batch(self, texts: List[str]) -> np.ndarray:
        """DashScope 每批最多 25 条，text_index 从本批第一条重新计数。"""
        if not DASHSCOPE_AVAILABLE:
            raise EmbeddingProviderError("DashScope 不可用")
        batches = []
        for i in range(0, len(texts), 25):
            batch = texts[i:i + 25]
            response = _DashScopeTextEmbedding.call(
                model=self.model, api_key=self.api_key, input=batch,
            )
            if response.status_code != 200:
                raise EmbeddingProviderError("DashScope 向量请求失败")
            default = 0 if len(batch) == 1 else None
            pairs = (
                (item.get("text_index", default), item["embedding"])
                for item in response.output["embeddings"]
            )
            batches.append(self._ordered_vectors(pairs, len(batch)))
        return np.concatenate(batches, axis=0)

    def _get_openai_client(self):
        """获取或创建缓存的 OpenAI 客户端"""
        if self._openai_client is None:
            import openai
            self._openai_client = openai.OpenAI(
                api_key=self.api_key,
                base_url=self.api_base or OPENAI_DEFAULT_BASE_URL,
            )
        return self._openai_client

    def _get_openai_embeddings_batch(self, texts: List[str]) -> np.ndarray:
        """批量获取 OpenAI Embedding，拒绝无法对应输入的结果。"""
        response = self._get_openai_client().embeddings.create(
            model=self.model or "text-embedding-ada-002", input=texts,
        )
        return self._ordered_vectors(((item.index, item.embedding) for item in response.data), len(texts))

    def _get_ollama_session(self):
        """获取或创建缓存的 Ollama HTTP 会话（连接池）"""
        if self._ollama_session is None:
            import requests
            self._ollama_session = requests.Session()
            # 配置连接池
            adapter = requests.adapters.HTTPAdapter(
                pool_connections=10,
                pool_maxsize=10,
                max_retries=0
            )
            self._ollama_session.mount('http://', adapter)
            self._ollama_session.mount('https://', adapter)
        return self._ollama_session

    @staticmethod
    def _validated_vectors(raw, count: int) -> np.ndarray:
        """响应必须与输入一一对应，不接受空向量、多层嵌套或非有限值。"""
        vectors = np.asarray(raw)
        if (vectors.ndim != 2 or vectors.shape[0] != count or not vectors.shape[1]
                or vectors.dtype.kind not in "iuf"):
            raise EmbeddingProviderError("Embedding 返回的向量形状或类型不正确")
        vectors = vectors.astype(np.float32, copy=False)
        if not np.isfinite(vectors).all():
            raise EmbeddingProviderError("Embedding 返回了非有限向量")
        return vectors

    def _get_ollama_embeddings_batch(self, texts: List[str]) -> tuple[List[np.ndarray], int]:
        """返回按输入顺序对齐的向量和可进入 LRU 的成功行数。"""
        base = (self.api_base or "http://localhost:11434").rstrip("/")
        dim = self._get_embedding_dim()
        vectors = []
        try:
            session = self._get_ollama_session()
            if not self._ollama_legacy:
                for start in range(0, len(texts), _OLLAMA_BATCH_SIZE):
                    batch = texts[start:start + _OLLAMA_BATCH_SIZE]
                    response = session.post(
                        f"{base}/api/embed", json={"model": self.model, "input": batch}, timeout=30,
                    )
                    if response.status_code in (404, 405):
                        # 404 也可能表示模型未安装。只有旧接口成功后才记住兼容模式。
                        break
                    response.raise_for_status()
                    matrix = self._validated_vectors(response.json()["embeddings"], len(batch))
                    vectors.extend(self._coerce_embedding_dim(row, dim) for row in matrix)

            # 只有旧版服务走单条接口。首个请求失败即停止，避免逐文档重试。
            for text in texts[len(vectors):]:
                response = session.post(
                    f"{base}/api/embeddings", json={"model": self.model, "prompt": text}, timeout=30,
                )
                response.raise_for_status()
                matrix = self._validated_vectors([response.json()["embedding"]], 1)
                vectors.append(self._coerce_embedding_dim(matrix[0], dim))
                self._ollama_legacy = True
        except Exception as exc:
            log_safe_exception("ollama_batch_embedding", exc, level="warning")

        # 本轮剩余文本本地降级，后续请求可重试，不能让降级结果占据模型缓存。
        completed = len(vectors)
        vectors.extend(self._get_tfidf_fallback(t) for t in texts[completed:])
        return vectors, completed

    def _get_tfidf_fallback(self, text: str) -> np.ndarray:
        """无外部服务时使用稳定的字符哈希向量。"""
        if self.provider in {"ollama", "dashscope", "openai"}:
            self._cache_persistable = False
        from sklearn.feature_extraction.text import HashingVectorizer
        target_dim = self._get_embedding_dim()
        if not text:
            return np.zeros(target_dim, dtype=np.float32)
        vectorizer = HashingVectorizer(
            n_features=target_dim,
            alternate_sign=False,
            analyzer="char",
            ngram_range=(2, 4),
            norm="l2",
        )
        return vectorizer.transform([text]).toarray()[0].astype(np.float32)

    def _get_embedding_dim(self) -> int:
        """获取 Embedding 维度"""
        if self.dimensions is not None:
            if self.dimensions <= 0:
                raise ValueError("Embedding 维度必须大于 0")
            return self.dimensions
        if self.provider == "dashscope":
            if "v2" in self.model:
                return 1536
            elif "v3" in self.model:
                return 1024
            else:  # v1
                return 1536
        elif self.provider == "openai":
            if "large" in self.model:
                return 3072
            elif "small" in self.model:
                return 1536
            else:
                return 1536
        elif self.provider == "ollama":
            model = self.model.lower()
            if "bge-m3" in model or "mxbai-embed-large" in model:
                return 1024
            if "all-minilm" in model:
                return 384
            # nomic-embed-text 等常见 Ollama 模型为 768 维。
            return 768
        return 384

    @staticmethod
    def _coerce_embedding_dim(embedding: np.ndarray, target_dim: int) -> np.ndarray:
        """把向量填充或截断到目标维度。"""
        emb = np.asarray(embedding, dtype=np.float32).reshape(-1)
        if emb.shape[0] == target_dim:
            return emb
        if emb.shape[0] > target_dim:
            return emb[:target_dim]
        padded = np.zeros(target_dim, dtype=np.float32)
        padded[:emb.shape[0]] = emb
        return padded

    def clear_cache(self):
        """清除缓存并关闭 HTTP 会话"""
        with self._cache_lock:
            self._cache.clear()
        self._ollama_legacy = False
        # 关闭 HTTP 会话和客户端
        if self._ollama_session is not None:
            try:
                self._ollama_session.close()
            except Exception:
                pass
            self._ollama_session = None
        if self._openai_client is not None:
            try:
                self._openai_client.close()
            except Exception:
                pass
            self._openai_client = None

