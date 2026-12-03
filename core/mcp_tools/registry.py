"""E2 默认 14 个只读工具的统一装配；不包含 Execution／Explain MCP。"""
from __future__ import annotations

from collections.abc import Iterable

from .metadata import build_metadata_specs
from .retrieval import build_retrieval_specs
from .services import DomainServices
from .spec import ToolRegistry
from .sql_tools import build_sql_specs

TOOL_NAMES = frozenset({
    "list_databases", "list_tables", "get_table_schema", "search_columns",
    "get_table_relations", "get_lineage", "get_graph_stats", "get_semantic_snapshot",
    "parse_sql", "validate_sql", "check_query_scope", "compare_semantic_signature",
    "search_few_shot", "search_business_terms",
})


def build_tool_registry(services: DomainServices, *, enabled_tools: Iterable[str] | None = None) -> ToolRegistry:
    specs = [*build_metadata_specs(services), *build_sql_specs(), *build_retrieval_specs(services)]
    assert {spec.name for spec in specs} == TOOL_NAMES
    return ToolRegistry(specs, enabled_tools=set(enabled_tools) if enabled_tools is not None else TOOL_NAMES)
