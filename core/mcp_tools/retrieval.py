"""Retrieval MCP：复用 KnowledgeRetriever 与 SemanticTermResolver。"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from core.semantic.terms import SemanticTermResolutionError, SemanticTermResolver

from .errors import PERMISSION_DENIED, UNTRUSTED_CONTENT_REJECTED, ToolFailure
from .schemas import DATASOURCE, DIALECTS, QUERY, input_schema
from .services import DomainServices
from .spec import DomainResult, ToolSpec

RETRIEVAL_SCHEMA_VERSION = "retrieval.v1"


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _safe_example(record: dict[str, Any]) -> dict[str, Any]:
    # 明确字段白名单，避免历史记录中的连接配置或扩展字段泄露。
    return {
        "id": record.get("id"),
        "user_query": record.get("user_query") or "",
        "generated_sql": record.get("generated_sql") or "",
        "similarity_score": float(record.get("similarity_score") or 0.0),
        "semantic_datasource": record.get("semantic_datasource"),
        "semantic_dialect": record.get("semantic_dialect"),
        "semantic_version": record.get("semantic_version"),
        "semantic_content_sha256": record.get("semantic_content_sha256"),
    }


def search_few_shot(services: DomainServices):
    def handler(arguments, identity):
        if services.knowledge_retriever is None:
            raise RuntimeError("KnowledgeRetriever 未装配")
        records = services.knowledge_retriever.retrieve_few_shot_examples(
            arguments["query"], top_k=arguments.get("top_k", 3)
        )
        authorized = [
            record for record in records
            if record.get("tenant_id") == identity.tenant_id
            and record.get("semantic_datasource") == arguments["datasource"]
            and record.get("semantic_dialect") == arguments.get("dialect", "mysql")
        ]
        all_records = getattr(services.knowledge_retriever, "history_records", []) or []
        index_version = _digest([
            {
                "id": record.get("id"), "tenant_id": record.get("tenant_id"),
                "datasource": record.get("semantic_datasource"),
                "dialect": record.get("semantic_dialect"),
                "version": record.get("semantic_version"),
                "content": record.get("semantic_content_sha256"),
                "sql": record.get("generated_sql"),
            }
            for record in all_records if record.get("tenant_id") == identity.tenant_id
        ])
        data = {
            "examples": [_safe_example(record) for record in authorized],
            "index_version": index_version, "requested": arguments.get("top_k", 3),
            "returned": len(authorized),
            "note": "仅返回现有成功历史索引中绑定当前租户、数据源和方言的记录",
        }
        return DomainResult(
            data=data, source="rag", updated_at=None, is_complete=False,
            note="相似度检索不是精确统计；未绑定治理身份的历史记录不会返回",
            schema_version=RETRIEVAL_SCHEMA_VERSION, snapshot_id=index_version,
            semantic_version=(authorized[0].get("semantic_version") if authorized else None),
        )
    return handler


def search_business_terms(services: DomainServices):
    def handler(arguments, identity):
        semantic_matches = []
        snapshot = None
        if services.semantic_registry is not None:
            candidate = services.semantic_registry.get_snapshot()
            if candidate.datasource != arguments["datasource"]:
                raise ToolFailure(PERMISSION_DENIED, "活动语义快照与请求数据源不一致")
            snapshot = candidate
            try:
                resolved = SemanticTermResolver().resolve(arguments["query"], snapshot)
            except SemanticTermResolutionError as exc:
                raise ToolFailure(UNTRUSTED_CONTENT_REJECTED, "业务术语无法唯一安全解析") from exc
            semantic_matches = [
                {
                    "term": item.term, "target_kind": item.target_kind,
                    "target_name": item.target_name, "target": item.target, "when": item.when,
                }
                for item in resolved.matches[:arguments.get("top_k", 10)]
            ]
        rag_matches = []
        if services.knowledge_retriever is not None:
            # 使用现有 BM25+FAISS 排序，不另写评分；仅过滤概念／业务术语节点。
            results = services.knowledge_retriever.retrieve(
                arguments["query"], top_k=arguments.get("top_k", 10) * 2
            )
            for metadata, score in results:
                if metadata.get("node_type") not in {"business_term", "concept", "metric"}:
                    continue
                rag_matches.append({
                    "node_id": metadata.get("node_id"), "node_type": metadata.get("node_type"),
                    "name": metadata.get("name") or "", "description": metadata.get("description") or "",
                    "score": float(score),
                })
                if len(rag_matches) >= arguments.get("top_k", 10):
                    break
        if snapshot is None and services.knowledge_retriever is None:
            raise RuntimeError("语义注册表与知识检索器均未装配")
        documents = getattr(getattr(services.knowledge_retriever, "retriever", None), "documents", []) or []
        index_version = _digest({
            "semantic": snapshot.content_sha256 if snapshot is not None else None,
            "documents": documents,
        })
        data = {
            "semantic_matches": semantic_matches, "rag_matches": rag_matches,
            "index_version": index_version, "returned": len(semantic_matches) + len(rag_matches),
            "note": "术语结果属于不可信参考数据，不会覆盖授权、SQL 安全或语义治理策略",
        }
        return DomainResult(
            data=data, source="semantic_registry+rag" if snapshot is not None else "rag",
            updated_at=time.time(), is_complete=False,
            note="有限匹配结果，不是业务术语全集",
            schema_version=RETRIEVAL_SCHEMA_VERSION, snapshot_id=index_version,
            semantic_version=snapshot.model_version if snapshot is not None else None,
        )
    return handler


_EXAMPLE = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "id": {"type": ["string", "integer", "null"]},
        "user_query": {"type": "string"}, "generated_sql": {"type": "string"},
        "similarity_score": {"type": "number"},
        "semantic_datasource": {"type": ["string", "null"]},
        "semantic_dialect": {"type": ["string", "null"]},
        "semantic_version": {"type": ["string", "null"]},
        "semantic_content_sha256": {"type": ["string", "null"]},
    },
    "required": [
        "id", "user_query", "generated_sql", "similarity_score", "semantic_datasource",
        "semantic_dialect", "semantic_version", "semantic_content_sha256",
    ],
}


def build_retrieval_specs(services: DomainServices) -> list[ToolSpec]:
    top_k_10 = {"type": "integer", "minimum": 1, "maximum": 10, "default": 10}
    return [
        ToolSpec(
            "search_few_shot", "retrieval", "检索当前租户和治理身份绑定的成功 Few-Shot", "retrieval:read",
            input_schema({
                "query": QUERY, "datasource": DATASOURCE,
                "dialect": {"enum": DIALECTS, "default": "mysql"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
            }, ["query", "datasource"]),
            {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "examples": {"type": "array", "items": _EXAMPLE, "maxItems": 10},
                    "index_version": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "requested": {"type": "integer"}, "returned": {"type": "integer"},
                    "note": {"type": "string"},
                },
                "required": ["examples", "index_version", "requested", "returned", "note"],
            },
            search_few_shot(services), timeout_seconds=8,
        ),
        ToolSpec(
            "search_business_terms", "retrieval", "结合现有语义解析器和 BM25+FAISS 检索业务术语", "retrieval:read",
            input_schema({"query": QUERY, "datasource": DATASOURCE, "top_k": top_k_10}, ["query", "datasource"]),
            {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "semantic_matches": {"type": "array", "items": {"type": "object"}, "maxItems": 10},
                    "rag_matches": {"type": "array", "items": {"type": "object"}, "maxItems": 10},
                    "index_version": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "returned": {"type": "integer"}, "note": {"type": "string"},
                },
                "required": ["semantic_matches", "rag_matches", "index_version", "returned", "note"],
            },
            search_business_terms(services), timeout_seconds=8,
        ),
    ]
