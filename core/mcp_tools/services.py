"""E2 工具所复用的现有领域服务集合。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DomainServices:
    metadata_service: Any = None
    semantic_registry: Any = None
    knowledge_retriever: Any = None

    def require_metadata(self):
        if self.metadata_service is None:
            raise RuntimeError("MetadataService 未装配")
        return self.metadata_service
