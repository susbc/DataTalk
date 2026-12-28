"""
文本检索模块
实现 BM25 + FAISS 向量检索的两路混合检索算法
支持真实 Embedding 模型和动态 Few-Shot 检索
"""
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from threading import RLock
from typing import Dict, List, Optional, Tuple

import numpy as np
from loguru import logger
from rank_bm25 import BM25Okapi

try:
    import faiss
    FAISS_AVAILABLE = True
except ImportError:
    FAISS_AVAILABLE = False
    logger.warning("FAISS 未安装，向量检索功能将不可用。安装：pip install faiss-cpu")

# 导入 Embedding 工厂
from ..database_id import same_database_id
from ..embedding_factory import EmbeddingFactory
from ..history.identity import GovernedHistoryIdentity
from ..utils.log_sanitizer import log_safe_exception
from .schema_search import SchemaIndex, SchemaTable, is_qualified
from .vector_cache import VectorCache, embedding_identity, save_arrays


def _default_embedding_factory() -> EmbeddingFactory:
    """按当前配置创建独立实例，避免核心代码依赖旧的全局单例。"""
    from config import (
        EMBEDDING_API_BASE,
        EMBEDDING_API_KEY,
        EMBEDDING_MODEL,
        EMBEDDING_PROVIDER,
    )

    return EmbeddingFactory(
        provider=EMBEDDING_PROVIDER,
        model=EMBEDDING_MODEL,
        api_key=EMBEDDING_API_KEY,
        api_base=EMBEDDING_API_BASE,
    )


class TextPreprocessor:
    """文本预处理器 - 支持中英文混合分词"""

    # 汉字按字切分。与中文紧邻的英文标识符、数字和下划线仍组成完整词。
    _TOKEN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]|[^\W\u3400-\u4dbf\u4e00-\u9fff]+")

    def tokenize(self, text: str) -> List[str]:
        tokens = []
        for word in self._TOKEN.findall(text.lower()):
            if word.strip("_"):
                tokens.append(word)
                # 保留原来的组成词搜索能力，例如 orders 也能匹配 daily_orders。
                if "_" in word:
                    tokens.extend(part for part in word.split("_") if part)
        return tokens


class DenseVectorEmbedder:
    """稠密向量嵌入器 - 使用真实 Embedding 模型 (通义千问) 和 FAISS"""

    def __init__(self, embedding_factory: Optional[EmbeddingFactory] = None,
                 embedding_dim: int = 1536, index_type: Optional[str] = "flat"):
        """
        初始化向量嵌入器

        Args:
            embedding_factory: Embedding 工厂实例
            embedding_dim: 向量维度 (通义千问 v1=1536, v2=1536, v3=1024)
            index_type: FAISS 索引类型 ("flat", "ivf", "hnsw")
        """
        self.embedding_factory = embedding_factory or _default_embedding_factory()
        self.embedding_dim = embedding_dim
        self.index_type = index_type
        self.index = None
        self.embedding_matrix = None
        self.documents: List[str] = []

    def build_index(self, documents: List[str], *, vector_cache: Optional[VectorCache] = None):
        """
        构建向量索引 - 使用真实 Embedding 模型

        Args:
            documents: 文档列表
        """
        self.documents = list(documents)
        self.index = None
        self.embedding_matrix = None

        if not documents:
            return

        if not self.index_type:
            logger.info("FAISS 向量检索已禁用")
            return

        if not FAISS_AVAILABLE:
            logger.warning("FAISS 不可用，跳过向量索引构建")
            return

        logger.info(f"构建 FAISS 向量索引：{len(documents)} 个文档，使用真实 Embedding 模型")

        # 使用真实 Embedding 模型计算向量
        logger.info(f"调用 {self.embedding_factory.provider}/{self.embedding_factory.model} 计算 Embedding...")
        matrix = (
            vector_cache.resolve(documents, self._compute_embeddings)
            if vector_cache is not None else self._compute_embeddings(documents)
        )
        self.build_from_vectors(documents, matrix)

    def build_from_vectors(self, documents: List[str], matrix: np.ndarray) -> None:
        """当前文档与磁盘恢复共用 FAISS 构建逻辑，原生索引文件不作为输入。"""
        if (matrix.dtype != np.float32 or matrix.ndim != 2 or matrix.shape[0] != len(documents)
                or not matrix.shape[1] or not np.isfinite(matrix).all()):
            raise ValueError("索引向量与文档不匹配")
        self.documents = list(documents)
        self.embedding_matrix = matrix
        self.embedding_dim = matrix.shape[1]

        # 构建 FAISS 索引
        emb_dim = self.embedding_matrix.shape[1]
        if self.index_type == "flat":
            self.index = faiss.IndexFlatIP(emb_dim)  # 内积相似度
        elif self.index_type == "hnsw":
            self.index = faiss.IndexHNSWFlat(emb_dim, 32, faiss.METRIC_INNER_PRODUCT)
        elif self.index_type == "ivf":
            cluster_count = max(1, min(100, int(np.sqrt(len(documents)))))
            quantizer = faiss.IndexFlatIP(emb_dim)
            self.index = faiss.IndexIVFFlat(
                quantizer, emb_dim, cluster_count, faiss.METRIC_INNER_PRODUCT
            )
            self.index.train(self.embedding_matrix)
        else:
            logger.warning(f"未知 FAISS 索引类型 {self.index_type!r}，回退到 flat")
            self.index = faiss.IndexFlatIP(emb_dim)

        # 添加向量到索引
        self.index.add(self.embedding_matrix)

        logger.info(f"FAISS 向量索引构建完成，维度={emb_dim}, 文档数={len(documents)}")

    def _compute_embeddings(self, documents: List[str]) -> np.ndarray:
        """
        使用真实 Embedding 模型计算文档向量

        Args:
            documents: 文档列表

        Returns:
            np.ndarray: 嵌入矩阵
        """
        # 批量获取 Embedding
        embeddings = self.embedding_factory.get_embeddings_batch(documents)

        # L2 归一化 (FAISS Inner Product 需要归一化向量)
        norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
        norms[norms == 0] = 1
        embeddings = embeddings / norms

        return embeddings.astype(np.float32)

    def search(self, query: str, top_k: int = 5) -> Tuple[np.ndarray, np.ndarray]:
        """
        向量相似度搜索

        Args:
            query: 查询文本
            top_k: 返回结果数量

        Returns:
            Tuple: (索引数组，分数数组)
        """
        if top_k <= 0 or not FAISS_AVAILABLE or self.index is None:
            return np.array([]), np.array([])

        # 计算查询向量
        query_embedding = self._compute_single_embedding(query)

        # 搜索
        scores, indices = self.index.search(query_embedding.reshape(1, -1), top_k)

        return indices[0], scores[0]

    def _compute_single_embedding(self, text: str) -> np.ndarray:
        """计算单个文本的 Embedding 向量"""
        embedding = self.embedding_factory.get_embedding(text)
        target_dim = self.index.d if self.index is not None and hasattr(self.index, "d") else self.embedding_dim
        embedding = self.embedding_factory._coerce_embedding_dim(embedding, target_dim)
        # L2 归一化
        norm = np.linalg.norm(embedding)
        if norm > 0:
            embedding = embedding / norm
        return embedding.astype(np.float32)

    def get_document_count(self) -> int:
        """获取文档数量"""
        return len(self.documents)


@dataclass(frozen=True)
class _IndexSnapshot:
    documents: List[str]
    metadata: List[Dict]
    tokens: List[List[str]]
    bm25: Optional[BM25Okapi]
    dense: DenseVectorEmbedder
    schema: SchemaIndex | None = None


class HybridRetriever:
    """BM25 + FAISS 两路混合检索器"""

    def __init__(self, bm25_k1: float = 1.5, bm25_b: float = 0.75,
                 bm25_weight: float = 0.6,
                 dense_weight: float = 0.4,
                 embedding_factory: Optional[EmbeddingFactory] = None,
                 embedding_dim: int = 1536,
                 index_type: Optional[str] = "flat"):
        """
        初始化混合检索器

        Args:
            bm25_k1: BM25 k1 参数
            bm25_b: BM25 b 参数
            bm25_weight: BM25 权重（0-1）
            dense_weight: 稠密向量权重（0-1）
            embedding_factory: Embedding 工厂实例
            embedding_dim: 向量嵌入维度
        """
        self.bm25_k1 = bm25_k1
        self.bm25_b = bm25_b
        self.bm25_weight = bm25_weight
        self.dense_weight = dense_weight

        # 归一化权重（确保总和为 1）
        total_weight = bm25_weight + dense_weight
        if total_weight > 0:
            self.bm25_weight /= total_weight
            self.dense_weight /= total_weight

        self.preprocessor = TextPreprocessor()
        self._writer_lock = RLock()
        self._snapshot = _IndexSnapshot([], [], [], None, DenseVectorEmbedder(
            embedding_factory=embedding_factory,
            embedding_dim=embedding_dim,
            index_type=index_type,
        ))

    @property
    def documents(self):
        return self._snapshot.documents

    @property
    def doc_metadata(self):
        return self._snapshot.metadata

    @property
    def tokenized_docs(self):
        return self._snapshot.tokens

    @property
    def bm25_model(self):
        return self._snapshot.bm25

    @property
    def dense_embedder(self):
        return self._snapshot.dense

    def index_documents(self, documents: List[str], metadata: Optional[List[Dict]] = None,
                        *, vector_cache: Optional[VectorCache] = None,
                        schema_tables: tuple[SchemaTable, ...] | None = None):
        """
        索引文档

        Args:
            documents: 文档列表
            metadata: 文档元数据列表
        """
        logger.info(f"索引 {len(documents)} 个文档")

        if metadata is not None and len(metadata) != len(documents):
            raise ValueError("metadata 数量必须与 documents 数量一致")

        with self._writer_lock:
            rows = [dict(item) for item in metadata] if metadata is not None else [{} for _ in documents]
            candidate = self._prepare_index(list(documents), rows)
            if schema_tables is not None:
                candidate = self._with_schema(candidate, schema_tables)
            candidate.dense.build_index(candidate.documents, vector_cache=vector_cache)
            self._snapshot = candidate

    @staticmethod
    def _with_schema(snapshot, tables: tuple[SchemaTable, ...]) -> _IndexSnapshot:
        if len(tables) != len(snapshot.metadata) or any(
            row.get("name") != table.name or not same_database_id(row.get("database_id"), table.database_id)
            for row, table in zip(snapshot.metadata, tables)
        ):
            raise ValueError("字段索引与表文档的归属不一致")
        return replace(snapshot, schema=SchemaIndex(tables))

    def refresh_schema_fields(self, documents, metadata, tables: tuple[SchemaTable, ...]) -> bool:
        """表文档相同时复用 BM25 和向量，只替换发生变化的本地字段索引。"""
        with self._writer_lock:
            current = self._snapshot
            if (current.documents != documents or current.metadata != metadata
                    or len(tables) != len(documents)):
                return False
            if current.schema is None or current.schema.tables != tables:
                self._snapshot = self._with_schema(current, tables)
            return True

    def search_local_schema(self, query, *, database_id, top_k):
        snapshot = self._snapshot
        if snapshot.schema is None:
            return []
        results = snapshot.schema.search(query, database_id, top_k)
        return results if self._snapshot is snapshot else []

    def _prepare_index(self, documents: List[str], metadata: List[Dict]) -> _IndexSnapshot:
        """构建期间仍可读取原索引，所有组件成功后再一起发布。"""
        tokens = [self.preprocessor.tokenize(doc) for doc in documents]
        model = BM25Okapi(tokens, k1=self.bm25_k1, b=self.bm25_b) if any(tokens) else None
        old = self.dense_embedder
        dense = DenseVectorEmbedder(old.embedding_factory, old.embedding_dim, old.index_type)
        dense.documents = documents
        return _IndexSnapshot(documents, metadata, tokens, model, dense)

    def _scoped_bm25(self, model, tokens: list[str], candidates) -> np.ndarray:
        """复用分词与词频，文档频率和平均长度只统计当前候选集。"""
        if model is None:
            return np.zeros(len(candidates))
        lengths = np.asarray([model.doc_len[i] for i in candidates], dtype=float)
        scores = np.zeros_like(lengths)
        avg_length = lengths.mean()
        if not avg_length:
            return scores
        norm = self.bm25_k1 * (1 - self.bm25_b + self.bm25_b * lengths / avg_length)
        for term in tokens:
            if term not in model.idf:
                continue
            counts = np.asarray([model.doc_freqs[i].get(term, 0) for i in candidates])
            hits = counts > 0
            df = np.count_nonzero(hits)
            if df:
                # 使用非负 BM25 IDF，小库中仅有一张表时命中也应得到正分。
                idf = np.log1p((len(candidates) - df + 0.5) / (df + 0.5))
                scores[hits] += idf * counts[hits] * (self.bm25_k1 + 1) / (counts[hits] + norm[hits])
        return scores

    def search(
        self, query: str, top_k: int = 5, *, metadata_filter: Callable[[Dict], bool] | None = None,
        schema_database_id: str | int | None = None,
    ) -> List[Tuple[Dict, float]]:
        """
        搜索文档 - 两路混合检索 (BM25 + FAISS 向量)

        Args:
            query: 查询文本
            top_k: 返回结果数量
            metadata_filter: 在两路打分及排名前限定可用文档

        Returns:
            List[Tuple[Dict, float]]: (文档元数据，相似度分数) 列表
        """
        if top_k <= 0 or not query or not query.strip():
            return []
        snapshot = self._snapshot
        if not snapshot.documents:
            logger.warning("检索器未初始化，返回空结果")
            return []

        # 整串表名.字段名必须在同一作用域内精确配对。不可分开匹配，更不能用
        # 近似表名替代不存在或已停用的字段。字段说明留给 SQL 层从当前结构复核。
        if (snapshot.schema is not None and schema_database_id is not None
                and is_qualified(query)):
            found = snapshot.schema.matches(query, schema_database_id)
            if not found:
                return []
            idx, (_, field) = next(iter(found.items()))
            table = snapshot.metadata[idx]
            node = {
                "node_type": "column", "database_id": table["database_id"],
                "table_name": table["name"], "name": field.column, "content": field.column,
            }
            if metadata_filter and not metadata_filter(node):
                if not metadata_filter(table):
                    return []
                node = dict(table, content=snapshot.documents[idx])
            node.update(index=idx, scores={"bm25": 0.0, "dense": 0.0, "local": 1.0, "final": 1.0})
            return [(node, 1.0)] if snapshot is self._snapshot else []

        # 先确定候选范围，避免其他库占满 BM25 或向量检索的前 K 名。
        candidates = None
        if metadata_filter is not None:
            candidates = [i for i, item in enumerate(snapshot.metadata) if metadata_filter(item)]
            if not candidates:
                return []

        tokenized_query = self.preprocessor.tokenize(query)
        count = len(snapshot.documents)
        bm25_scores = self._scoped_bm25(
            snapshot.bm25, tokenized_query, range(count) if candidates is None else candidates,
        )

        dense = snapshot.dense
        if not FAISS_AVAILABLE or dense.index is None:
            dense_scores = np.zeros_like(bm25_scores)
        elif candidates is not None and dense.embedding_matrix is not None:
            # 已归一化的文档向量可直接计算内积，分批取行避免复制整份向量矩阵。
            vector = dense._compute_single_embedding(query)
            dense_scores = np.empty(len(candidates), dtype=np.float32)
            for start in range(0, len(candidates), 1024):
                batch = candidates[start:start + 1024]
                dense_scores[start:start + len(batch)] = dense.embedding_matrix[batch] @ vector
            np.maximum(dense_scores, 0, out=dense_scores)
        else:
            # 无范围限制时保持原有搜索上限。旧磁盘索引可能只有 FAISS 文件。
            limit = count if candidates is not None else min(count, 100)
            indices, scores = dense.search(query, top_k=limit)
            dense_scores = np.zeros(count, dtype=np.float32)
            for idx, score in zip(indices, scores):
                if 0 <= idx < count and score > 0:
                    dense_scores[idx] = score
            if candidates is not None:
                dense_scores = dense_scores[candidates]

        # 归一化分数到 [0, 1] 范围
        bm25_norm = self._normalize_scores(bm25_scores)
        dense_norm = self._normalize_scores(dense_scores)

        # 两路分数融合
        final_scores = (self.bm25_weight * bm25_norm +
                       self.dense_weight * dense_norm)

        # 图谱字段只参与选定库的表排序，不把命中的字段文本放进模型输入或磁盘清单。
        # 原混合得分用于同分细排，并保留其他表的语义召回，供关联查询使用。
        matches = {}
        if snapshot.schema is not None and schema_database_id is not None:
            matches = snapshot.schema.matches(query, schema_database_id)
            if matches:
                for rank, idx in enumerate(candidates if candidates is not None else range(count)):
                    evidence = matches.get(idx)
                    if evidence:
                        final_scores[rank] = 0.96 * evidence[0] + 0.04 * final_scores[rank]
                    else:
                        final_scores[rank] *= 0.4

        # 获取 Top-K
        top_indices = (np.argsort(-final_scores, kind="stable") if matches
                       else np.argsort(final_scores)[::-1])[:top_k]

        results = []
        for rank in top_indices:
            if final_scores[rank] > 0:
                idx = candidates[rank] if candidates is not None else rank
                metadata = snapshot.metadata[idx].copy()
                metadata['content'] = snapshot.documents[idx]
                metadata['index'] = int(idx)
                # 添加各路分数详情
                metadata['scores'] = {
                    'bm25': float(bm25_norm[rank]),
                    'dense': float(dense_norm[rank]),
                    'final': float(final_scores[rank])
                }
                results.append((metadata, float(final_scores[rank])))

        # 模型调用期间可能发生重建，不能把失效的表继续送入当前请求。
        if snapshot is not self._snapshot:
            return []
        logger.info(f"检索到 {len(results)} 个相关文档 (BM25+FAISS)")
        return results

    @staticmethod
    def _normalize_scores(scores: np.ndarray) -> np.ndarray:
        """
        归一化分数到 [0, 1] 范围

        Args:
            scores: 原始分数

        Returns:
            np.ndarray: 归一化后的分数
        """
        if len(scores) == 0:
            return np.asarray(scores)

        # 所选库的文档可能全部命中，仍以零为基准，避免最小正分被当作未命中。
        min_score = min(0, np.min(scores))
        max_score = np.max(scores)

        if max_score == min_score:
            return np.ones_like(scores) if max_score > 0 else np.zeros_like(scores)

        return (scores - min_score) / (max_score - min_score)

    def add_document(self, document: str, metadata: Optional[Dict] = None):
        """
        添加单个文档

        Args:
            document: 文档内容
            metadata: 文档元数据
        """
        with self._writer_lock:
            self.index_documents([*self.documents, document], [*self.doc_metadata, metadata or {}])

    def remove_document(self, index: int):
        """
        移除文档

        Args:
            index: 文档索引
        """
        with self._writer_lock:
            if 0 <= index < len(self.documents):
                documents = [doc for i, doc in enumerate(self.documents) if i != index]
                metadata_items = [item for i, item in enumerate(self.doc_metadata) if i != index]
                self.index_documents(documents, metadata_items)

    def get_document_count(self) -> int:
        """获取文档数量"""
        return len(self.documents)

    def save_index(self, directory: str) -> bool:
        """原子保存手动导出的文档、元数据及对应向量，不与自动缓存混用。"""
        try:
            with self._writer_lock:
                snapshot = self._snapshot
                dense = snapshot.dense
                factory = dense.embedding_factory
                manifest = {"documents": snapshot.documents, "metadata": snapshot.metadata}
                vectors = np.empty((0, 0), dtype=np.float32)
                if dense.embedding_matrix is not None and factory.cache_persistable:
                    vectors = dense.embedding_matrix
                    manifest["embedding"] = embedding_identity(factory)
                save_arrays(
                    Path(directory) / "hybrid-v1.npz",
                    manifest=json.dumps(manifest, ensure_ascii=False), vectors=vectors,
                )
            return True
        except Exception as exc:
            log_safe_exception("save_retrieval_index", exc, level="warning")
            return False

    def load_index(self, directory: str) -> bool:
        """旧版分文件索引无法校验模型或向量顺序，仅恢复其文档及 BM25。"""
        try:
            with self._writer_lock:
                path = Path(directory) / "hybrid-v1.npz"
                vectors = None
                if path.is_file():
                    with np.load(path, allow_pickle=False) as archive:
                        data = json.loads(archive["manifest"].item())
                        vectors = archive["vectors"]
                else:
                    legacy = Path(directory) / "documents.json"
                    if not legacy.is_file():
                        return False
                    data = json.loads(legacy.read_text(encoding="utf-8"))
                docs, metadata = data["documents"], data["metadata"]
                if (not isinstance(docs, list) or not isinstance(metadata, list)
                        or len(docs) != len(metadata) or not all(isinstance(d, str) for d in docs)
                        or not all(isinstance(m, dict) for m in metadata)):
                    raise ValueError("索引文档或元数据格式无效")
                candidate = self._prepare_index(docs, metadata)
                dense = candidate.dense
                if (vectors is not None and FAISS_AVAILABLE and dense.index_type
                        and data.get("embedding") == embedding_identity(dense.embedding_factory)):
                    if vectors.shape != (len(docs), dense.embedding_factory._get_embedding_dim()):
                        raise ValueError("索引向量与当前模型维度不匹配")
                    dense.build_from_vectors(docs, vectors)
                self._snapshot = candidate
                return True
        except Exception as exc:
            log_safe_exception("load_retrieval_index", exc, level="warning")
            return False


class KnowledgeRetriever:
    """知识库检索器 - 封装 HybridRetriever 用于知识库检索
    支持真实 Embedding 模型和动态 Few-Shot 示例检索
    """

    def __init__(self, config: Optional[Dict] = None,
                 embedding_factory: Optional[EmbeddingFactory] = None):
        """
        初始化知识库检索器

        Args:
            config: 配置字典
            embedding_factory: Embedding 工厂实例
        """
        config = config or {}
        self.embedding_factory = embedding_factory or _default_embedding_factory()
        self.retriever = HybridRetriever(
            bm25_k1=config.get('bm25_k1', 1.5),
            bm25_b=config.get('bm25_b', 0.75),
            bm25_weight=config.get('bm25_weight', 0.6),
            dense_weight=config.get('dense_weight', 0.4),
            embedding_factory=self.embedding_factory,
            embedding_dim=config.get('embedding_dim', 1536),
            index_type=config.get('index_type', 'flat'),
        )
        # Few-Shot 示例检索配置
        self.few_shot_top_k = config.get('few_shot_top_k', 3)
        self.few_shot_min_similarity = config.get('few_shot_min_similarity', 0.5)
        self.history_index: Optional[faiss.IndexFlatIP] = None
        self.history_embeddings: list[np.ndarray] | np.ndarray = []
        self.history_records: List[Dict] = []  # 存储成功历史记录
        self._history_lock = RLock()
        self._history_capacity = 100
        self._history_reader: Callable[..., List[Dict]] | None = None

    def bind_few_shot_history(
        self, reader: Callable[..., List[Dict]], *, capacity: int, dialect: str, governed: bool,
    ) -> None:
        """每次检索都从应用库复核示例，其他进程删改记录后同样生效。"""
        with self._history_lock:
            self._history_reader = reader
            self._history_capacity = min(100, capacity)
            self._history_dialect = dialect
            self._history_governed = governed

    def build_index(self, knowledge_nodes: List[Dict]):
        """
        从知识节点构建检索索引

        Args:
            knowledge_nodes: 知识节点列表
        """
        documents = []
        metadata = []

        for node in knowledge_nodes:
            # 构建检索文本：组合名称、类型、描述等
            doc_parts = [
                node.get('name', ''),
                node.get('type', ''),
                node.get('description', ''),
                node.get('table_name', ''),
                node.get('column_name', '')
            ]
            doc_text = ' '.join(filter(None, doc_parts))

            if doc_text.strip():
                documents.append(doc_text)
                meta = {
                    'node_id': node.get('id'),
                    'node_type': node.get('node_type', 'unknown'),
                    'name': node.get('name', ''),
                    'description': node.get('description', '')
                }
                meta.update({k: v for k, v in node.items()
                            if k not in ['name', 'description', 'node_type', 'id']})
                metadata.append(meta)

        self.retriever.index_documents(documents, metadata)
        logger.info(f"知识库索引构建完成，共 {len(documents)} 个节点")

    @staticmethod
    def _eligible_example(record: Dict, identity: GovernedHistoryIdentity | None) -> bool:
        if (
            record.get('validation_status') != 'success'
            or record.get('execution_status') != 'success'
            or record.get('target_database_id_ambiguous')
            or not record.get('user_query')
            or not record.get('generated_sql')
        ):
            return False
        if identity is not None:
            return identity.matches(record)
        return (
            not record.get('is_live_target')
            and not record.get('governance_validated')
            and all(record.get(field) is None for field in (
                'semantic_datasource', 'semantic_dialect', 'semantic_version', 'semantic_content_sha256',
            ))
        )

    def _replace_history(self, records: List[Dict]) -> None:
        """在锁内成对替换记录与索引，复用未变问题的向量。"""
        records = records[:self._history_capacity]
        if not records or not FAISS_AVAILABLE:
            self.history_index = None
            self.history_embeddings = []
            self.history_records = []
            return
        if records == self.history_records:
            return
        vectors = {
            row['user_query']: embedding
            for row, embedding in zip(self.history_records, self.history_embeddings)
        }
        queries = [r['user_query'] for r in records]
        missing = list(dict.fromkeys(q for q in queries if q not in vectors))
        if missing:
            new = (
                [self.embedding_factory.get_embedding(missing[0])] if len(missing) == 1
                else self.embedding_factory.get_embeddings_batch(missing)
            )
            vectors.update(zip(missing, new, strict=True))
        dimension = len(vectors[queries[0]])
        embeddings = np.array([
            vectors[q] if len(vectors[q]) == dimension
            else self.embedding_factory._coerce_embedding_dim(vectors[q], dimension)
            for q in queries
        ], dtype=np.float32)
        norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
        embeddings /= np.where(norms == 0, 1, norms)
        index = faiss.IndexFlatIP(dimension)
        index.add(embeddings)
        self.history_records = records
        self.history_embeddings = embeddings
        self.history_index = index

    def build_few_shot_index(
        self,
        history_records: List[Dict],
        *,
        governance_identity: GovernedHistoryIdentity | None = None,
    ):
        """重建成功示例池，普通模式不接受带治理身份的记录。"""
        with self._history_lock:
            self._replace_history([
                r for r in history_records if self._eligible_example(r, governance_identity)
            ])

    def _read_history(
        self, dialect: str | None, target_database_id: str | int | None,
        identity: GovernedHistoryIdentity | None,
    ) -> List[Dict]:
        """两次复核均使用本次请求的方言、来源或治理身份。"""
        if identity is not None:
            rows = self._history_reader(
                limit=self._history_capacity, **identity.storage_fields(validated=True)
            )
        else:
            rows = self._history_reader(
                limit=self._history_capacity, dialect=dialect or self._history_dialect,
                target_database_id=target_database_id,
            )
        return [r for r in rows if self._eligible_example(r, identity)]

    @staticmethod
    def _example_key(record: Dict) -> tuple:
        return record['id'], record['user_query'], record['generated_sql']

    def retrieve_few_shot_examples(
        self, query: str, top_k: Optional[int] = None, *, dialect: str | None = None,
        target_database_id: str | int | None = None,
        governance_identity: GovernedHistoryIdentity | None = None,
    ) -> List[Dict]:
        """按本次请求的历史快照检索。索引与记录一并读取，避免并发切库时错配。"""
        k = self.few_shot_top_k if top_k is None else top_k
        if not FAISS_AVAILABLE or k <= 0 or not query or not query.strip():
            return []
        if target_database_id is not None and type(target_database_id) not in (str, int):
            return []
        reader = getattr(self, '_history_reader', None)
        if reader is not None:
            with self._history_lock:
                if self._history_governed != (governance_identity is not None):
                    return []
                if self._history_governed and not self.history_records:
                    return []
                rows = self._read_history(dialect, target_database_id, governance_identity)
                if governance_identity is not None:
                    # 仅剔除本进程已晋升的失效记录，禁止从审计表重新晋升。
                    valid = {self._example_key(r) for r in rows}
                    rows = [
                        r for r in self.history_records
                        if governance_identity.matches(r) and self._example_key(r) in valid
                    ]
                self._replace_history(rows)
                index, records = self.history_index, self.history_records
        else:
            index, records = self.history_index, self.history_records
        if index is None:
            return []
        query_embedding = self.embedding_factory._coerce_embedding_dim(
            self.embedding_factory.get_embedding(query), index.d
        )
        norm = np.linalg.norm(query_embedding)
        if norm > 0:
            query_embedding = query_embedding / norm

        # 向量生成期间其他窗口可能删除、淘汰或修订示例。复核只缩小本次候选集，
        # 避免把新内容配上旧向量，也不能覆盖另一请求刚切换的缓存。
        scores, indices = index.search(query_embedding.reshape(1, -1), len(records))
        valid = None
        if reader is not None:
            with self._history_lock:
                if self._history_reader is not reader:
                    return []
                rows = self._read_history(dialect, target_database_id, governance_identity)
                valid = {self._example_key(r) for r in rows}
                if self.history_records is records:
                    self._replace_history([r for r in records if self._example_key(r) in valid])
        examples = []
        for idx, score in zip(indices[0], scores[0]):
            if (
                0 <= idx < len(records)
                and score >= self.few_shot_min_similarity
                and same_database_id(records[idx].get('target_database_id'), target_database_id)
                and (valid is None or self._example_key(records[idx]) in valid)
            ):
                examples.append(dict(records[idx], similarity_score=float(score)))
                if len(examples) == k:
                    break
        return examples

    def add_history_record(
        self,
        record: Dict,
        *,
        governance_identity: GovernedHistoryIdentity | None = None,
    ):
        """增量晋升成功记录。最多缓存最近 100 条，且不超过历史保留上限。"""
        if not FAISS_AVAILABLE or not self._eligible_example(record, governance_identity):
            return
        # 查询结果和检索上下文不参与示例排序，也不驻留内存。
        example = {key: record.get(key) for key in (
            'id', 'user_query', 'generated_sql', 'validation_status', 'execution_status',
            'target_database_id', 'semantic_datasource', 'semantic_dialect',
            'semantic_version', 'semantic_content_sha256', 'governance_validated',
        )}
        if 'tenant_id' in record:
            example['tenant_id'] = record['tenant_id']
        with self._history_lock:
            others = [
                r for r in self.history_records
                if record.get('id') is None or r.get('id') != record['id']
            ]
            self._replace_history([example, *others])

    def retrieve(self, query: str, top_k: int = 5,
                node_type_filter: Optional[str] = None,
                database_id_filter: str | int | None = None) -> List[Tuple[Dict, float]]:
        """
        检索知识库

        Args:
            query: 查询文本
            top_k: 返回数量
            node_type_filter: 节点类型过滤
            database_id_filter: 数据库 ID 过滤

        Returns:
            List[Tuple[Dict, float]]: 检索结果
        """
        if top_k <= 0:
            return []
        if database_id_filter is not None and type(database_id_filter) not in (str, int):
            return []
        if not node_type_filter and database_id_filter is None:
            return self.retriever.search(query, top_k)

        def matches(item: Dict) -> bool:
            if node_type_filter and item.get('node_type') != node_type_filter:
                return False
            # db_id 仅兼容没有 database_id 的旧文档，不能覆盖明确的归属。
            source = item.get('database_id')
            if source is None:
                source = item.get('db_id')
            # SQLite 和图谱都可能使用整数 0。Python 中 False 和 0.0 也与 0 相等。
            return database_id_filter is None or (
                type(source) is type(database_id_filter) and source == database_id_filter
            )

        return self.retriever.search(query, top_k, metadata_filter=matches,
                                     schema_database_id=database_id_filter)

    def search_local_schema(self, query: str, *, database_id: str | int, top_k: int = 5) -> list[dict]:
        """仅在当前会话的图谱索引内试搜，返回表、字段和命中理由。无需数据库或模型。"""
        return self.retriever.search_local_schema(query, database_id=database_id, top_k=top_k)

    def retrieve_all(self, query: str, top_k: int = 5, database_id: str | int | None = None) -> List[Tuple[Dict, float]]:
        """检索所有类型的节点"""
        return self.retrieve(query, top_k, database_id_filter=database_id)

    def get_few_shot_examples_formatted(
        self, query: str, top_k: int = 3, *, dialect: str | None = None,
        target_database_id: str | int | None = None,
        governance_identity: GovernedHistoryIdentity | None = None,
    ) -> str:
        """
        获取格式化的 Few-Shot 示例字符串，用于注入 Prompt

        Args:
            query: 当前查询
            top_k: 示例数量

        Returns:
            str: 格式化的示例字符串
        """
        examples = self.retrieve_few_shot_examples(
            query, top_k, dialect=dialect, target_database_id=target_database_id,
            governance_identity=governance_identity,
        )

        if not examples:
            return "暂无历史示例"

        formatted = []
        for i, ex in enumerate(examples, 1):
            formatted.append(f"""示例 {i}:
  用户查询：{ex.get('user_query', '')}
  SQL: {ex.get('generated_sql', '')}""")

        return "\n\n".join(formatted)

    # ==================== 索引持久化 ====================

    def save_index(self, directory: str) -> bool:
        """保存知识库索引到磁盘"""
        return self.retriever.save_index(directory)

    def load_index(self, directory: str) -> bool:
        """从磁盘加载知识库索引"""
        return self.retriever.load_index(directory)
