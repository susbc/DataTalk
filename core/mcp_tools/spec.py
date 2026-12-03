"""版本化 MCP 工具描述、统一信封和注册表。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .errors import PUBLIC_ERROR_CODES

CONTRACT_VERSION = "1.0"
TRACE_PATTERN = "^[0-9a-f]{32}$"

SOURCE_INFO_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "source": {"type": "string", "minLength": 1, "maxLength": 64},
        "updated_at": {"type": ["number", "null"]},
        "is_complete": {"type": "boolean"},
        "note": {"type": ["string", "null"], "maxLength": 1000},
        "schema_version": {"type": "string", "minLength": 1, "maxLength": 64},
        "snapshot_id": {"type": ["string", "null"], "maxLength": 191},
    },
    "required": ["source", "updated_at", "is_complete", "note", "schema_version", "snapshot_id"],
}

ERROR_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "code": {"enum": list(PUBLIC_ERROR_CODES)},
        "message": {"type": "string", "maxLength": 1000},
        "retryable": {"type": "boolean"},
        "details": {"type": "object"},
    },
    "required": ["code", "message", "retryable", "details"],
}


@dataclass(frozen=True)
class DomainResult:
    data: Any
    source: str
    updated_at: float | None
    is_complete: bool
    note: str | None = None
    schema_version: str = CONTRACT_VERSION
    snapshot_id: str | None = None
    semantic_version: str | None = None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    domain: str
    description: str
    scope: str
    input_schema: dict[str, Any]
    data_schema: dict[str, Any]
    handler: Callable[[dict[str, Any], Any], DomainResult]
    timeout_seconds: float = 5.0
    max_result_bytes: int = 262_144
    max_concurrency: int = 4

    @property
    def output_schema(self) -> dict[str, Any]:
        return tool_output_schema(self.name, self.data_schema)

    def public_descriptor(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "domain": self.domain,
            "description": self.description,
            "scope": self.scope,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": self.domain in {"metadata", "graph", "retrieval"},
            },
            "limits": {
                "timeout_seconds": self.timeout_seconds,
                "max_result_bytes": self.max_result_bytes,
                "max_concurrency": self.max_concurrency,
            },
            "contract_version": CONTRACT_VERSION,
        }


def tool_output_schema(name: str, data_schema: dict[str, Any]) -> dict[str, Any]:
    common = {
        "tool": {"const": name},
        "schema_version": {"const": CONTRACT_VERSION},
        "trace_id": {"type": "string", "pattern": TRACE_PATTERN},
        "source_info": SOURCE_INFO_SCHEMA,
        "semantic_version": {"type": ["string", "null"], "maxLength": 64},
    }
    success = {
        "type": "object", "additionalProperties": False,
        "properties": {**common, "ok": {"const": True}, "data": data_schema},
        "required": [*common, "ok", "data"],
    }
    error = {
        "type": "object", "additionalProperties": False,
        "properties": {**common, "ok": {"const": False}, "error": ERROR_SCHEMA},
        "required": [*common, "ok", "error"],
    }
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "oneOf": [success, error]}


class ToolRegistry:
    def __init__(self, specs: list[ToolSpec], *, enabled_tools: set[str] | frozenset[str]):
        self._specs = {spec.name: spec for spec in specs}
        if len(self._specs) != len(specs):
            raise ValueError("MCP 工具名称重复")
        self.enabled_tools = frozenset(enabled_tools)
        unknown = self.enabled_tools - self._specs.keys()
        if unknown:
            raise ValueError(f"白名单包含未注册工具：{sorted(unknown)}")

    def get(self, name: str) -> ToolSpec | None:
        if name not in self.enabled_tools:
            return None
        return self._specs.get(name)

    def all_enabled(self) -> list[ToolSpec]:
        return [self._specs[name] for name in sorted(self.enabled_tools)]

    def descriptors(self) -> list[dict[str, Any]]:
        return [spec.public_descriptor() for spec in self.all_enabled()]
