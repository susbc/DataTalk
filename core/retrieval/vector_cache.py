"""按来源、模型和表结构复用向量。只有当前数据源可以提供文档与元数据。"""

import hashlib
import json
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np

from core.utils.log_sanitizer import log_safe_exception


def _digest(value) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _model_identity(factory) -> tuple:
    # 旧版 OpenAI 和 DashScope 批量结果未校验位置，其他向量仍沿用原键。
    fields = factory.provider, factory.model, factory.api_base, factory._get_embedding_dim()
    return (*fields, "ordered-v2") if factory.provider in {"openai", "dashscope"} else fields


def embedding_identity(factory) -> str:
    """不在索引清单中保存端点或密钥。"""
    return _digest(_model_identity(factory))


def save_arrays(path: Path, **arrays) -> None:
    """所有数组写完后再原子替换，读者始终看到一份完整文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp_path = Path(stream.name)
            np.savez(stream, **arrays)
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            with suppress(OSError):
                temp_path.unlink(missing_ok=True)


class VectorCache:
    """一个目录只保留一份向量快照。重排、删表或缓存不匹配都不影响当前文档。"""

    def __init__(self, directory, source, tables, factory, *, index_type, configured_dim):
        self.path = Path(directory) / "knowledge-v2.npz"
        self.factory = factory
        self.dim = factory._get_embedding_dim()
        self.namespace = _digest(
            (
                source,
                *_model_identity(factory),
                index_type,
                configured_dim,
            )
        )
        self.tables = tables
        self._graph = isinstance(source, tuple) and source[:1] == ("neo4j",)

    def _read(self) -> dict[str, np.ndarray]:
        try:
            with np.load(self.path, allow_pickle=False) as data:
                keys = data["keys"]
                vectors = data["vectors"]
            if (
                keys.ndim != 1
                or keys.dtype.kind != "U"
                or vectors.dtype != np.float32
                or vectors.shape != (len(keys), self.dim)
                or not np.isfinite(vectors).all()
            ):
                return {}
            return dict(zip(keys.tolist(), vectors))
        except FileNotFoundError:
            return {}
        except Exception as exc:
            log_safe_exception("read_vector_cache", exc, level="warning")
            return {}

    def _write(self, keys: list[str], matrix: np.ndarray) -> None:
        try:
            save_arrays(self.path, keys=keys, vectors=matrix)
        except OSError as exc:
            log_safe_exception("write_vector_cache", exc, level="warning")

    def resolve(
        self, documents: list[str], compute: Callable[[list[str]], np.ndarray]
    ) -> np.ndarray:
        prior = self._read()
        keys = []
        migrated = False
        for table, doc in zip(self.tables, documents, strict=True):
            # 图谱向量仅由表文档产生。字段属于本地词法索引，不应使缓存失效。
            identity = {k: v for k, v in table.items() if k != "columns"} if self._graph else table
            key = _digest((self.namespace, identity, doc))
            if self._graph and prior and key not in prior and "columns" in table:
                legacy = _digest((self.namespace, table, doc))
                if legacy in prior:
                    prior[key] = prior[legacy]
                    migrated = True
            keys.append(key)
        missing = [i for i, key in enumerate(keys) if key not in prior]
        if missing:
            fresh = compute([documents[i] for i in missing])
            prior.update((keys[i], row) for i, row in zip(missing, fresh, strict=True))
        matrix = np.stack([prior[key] for key in keys])
        if (missing or migrated or len(prior) != len(keys)) and self.factory.cache_persistable:
            self._write(keys, matrix)
        return matrix
