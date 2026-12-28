"""DDL 审核只携带可展示的业务标签和 JOIN 端点，发布时重新绑定当前结构。"""
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from core.knowledge.graph_scope import GraphConflict
from core.provider_catalog import LLM_PROVIDERS, provider_requires_api_key

from .enrichment.scope import RELATION_COLUMNS, concept_tables
from .models import BusinessConceptIR, RelationshipIR, SchemaExtractResult


_INVALID = "DDL 或建议已变化，请重新生成并核对 AI 建议。"


def _signature(source: SchemaExtractResult) -> str:
    if (not source or source.metadata.get("source_type") != "offline"
            or source.metadata.get("ddl_errors") or not source.tables or source.concepts):
        raise GraphConflict(_INVALID)
    return sha256(source.model_dump_json().encode()).hexdigest()


@dataclass(frozen=True)
class ConceptSuggestion:
    database: str
    table: str
    name: str
    tags: tuple[str, ...]


@dataclass(frozen=True)
class JoinSuggestion:
    database: str
    from_table: str
    from_column: str
    to_table: str
    to_column: str

    def endpoints(self):
        return frozenset(((self.database, self.from_table, self.from_column),
                          (self.database, self.to_table, self.to_column)))


def _endpoints(rel: RelationshipIR):
    return frozenset(((rel.from_database, rel.from_table, rel.from_column),
                      (rel.to_database, rel.to_table, rel.to_column)))


@dataclass(frozen=True)
class DDLSuggestions:
    signature: str
    status: Literal["executed", "skipped", "degraded"]
    concepts: tuple[ConceptSuggestion, ...] = ()
    joins: tuple[JoinSuggestion, ...] = ()

    @classmethod
    def generate(cls, source: SchemaExtractResult, pipeline) -> "DDLSuggestions":
        signature = _signature(source)
        provider = "ollama" if pipeline.llm_provider == "local" else pipeline.llm_provider
        key = pipeline.llm_config.get("api_key") or ""
        if (provider not in LLM_PROVIDERS or not pipeline.llm_model.strip()
                or (provider_requires_api_key(LLM_PROVIDERS, provider) and not key.strip())
                or (provider == "azure" and not (pipeline.llm_config.get("base_url") or "").strip())):
            return cls(signature, "skipped")
        # 单独推断补充关系。原始结构和规则关系始终保留，不混进待审核列表。
        pipeline.result = source.model_copy(update={"relationships": []}, deep=True)
        pipeline.enrich()
        if pipeline.enrichment_status != "executed":
            return cls(signature, pipeline.enrichment_status)

        tables = concept_tables(source)
        concepts, joins = [], []
        secrets = (pipeline.llm_config.get("api_key"), pipeline.llm_config.get("base_url"))
        for row in pipeline.result.concepts:
            table, = row.mapped_tables
            if any(secret and secret in field for field in (row.name, *row.tags) for secret in secrets):
                return cls(signature, "degraded")
            concepts.append(ConceptSuggestion(tables[table].database, table, row.name, tuple(row.tags)))

        seen = {_endpoints(edge) for edge in source.relationships}
        for edge in pipeline.result.relationships:
            endpoints = _endpoints(edge)
            if endpoints not in seen:
                joins.append(JoinSuggestion(edge.from_database, edge.from_table, edge.from_column,
                                            edge.to_table, edge.to_column))
                seen.add(endpoints)
        return cls(signature, "executed", tuple(concepts), tuple(joins))

    def accepted(self, source: SchemaExtractResult, concepts: set[int], joins: set[int]) -> SchemaExtractResult:
        """只用勾选序号取回服务端候选。不接受界面传来的 SQL、表名、库 ID 或来源字段。"""
        if (self.signature != _signature(source)
                or self.status not in ("executed", "skipped", "degraded")
                or (self.status != "executed" and (self.concepts or self.joins))):
            raise GraphConflict(_INVALID)
        for selected, rows in ((concepts, self.concepts), (joins, self.joins)):
            if any(type(idx) is not int or not 0 <= idx < len(rows) for idx in selected):
                raise GraphConflict(_INVALID)

        result = source.model_copy(deep=True)
        tables = concept_tables(result)
        for idx in sorted(concepts):
            row = self.concepts[idx]
            if row.table not in tables or tables[row.table].database != row.database:
                raise GraphConflict(_INVALID)
            result.concepts.append(BusinessConceptIR(
                name=row.name, tags=list(row.tags), mapped_tables=[row.table],
            ))

        seen = {_endpoints(edge) for edge in result.relationships}
        for idx in sorted(joins):
            edge = self.joins[idx]
            if edge.from_table == edge.to_table or edge.endpoints() in seen:
                raise GraphConflict(_INVALID)
            for database, name, column in edge.endpoints():
                table = tables.get(name)
                if (not table or table.database != database
                        or column not in {c.name for c in table.columns[:RELATION_COLUMNS]}):
                    raise GraphConflict(_INVALID)
            seen.add(edge.endpoints())
            result.relationships.append(RelationshipIR(
                from_database=edge.database, from_database_id=tables[edge.from_table].database_id,
                from_table=edge.from_table, from_column=edge.from_column,
                to_database=edge.database, to_database_id=tables[edge.to_table].database_id,
                to_table=edge.to_table, to_column=edge.to_column, source="ddl_ai",
            ))
        return result
