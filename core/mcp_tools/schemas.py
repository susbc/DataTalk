"""14 个 E2 工具的版本化输入与领域数据 Schema 构造器。"""
from __future__ import annotations

from typing import Any

DRAFT = "https://json-schema.org/draft/2020-12/schema"
DIALECTS = ["mysql", "postgresql", "postgres", "sqlite", "oracle", "hive", "sparksql", "spark"]

PAGE_INPUT = {
    "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
    "cursor": {"type": ["string", "null"], "maxLength": 1000},
}
PAGE_OUTPUT = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "page_size": {"type": "integer"}, "offset": {"type": "integer", "minimum": 0},
        "returned": {"type": "integer", "minimum": 0},
        "total": {"type": ["integer", "null"], "minimum": 0},
        "has_more": {"type": "boolean"},
        "next_cursor": {"type": ["string", "null"]},
    },
    "required": ["page_size", "offset", "returned", "total", "has_more", "next_cursor"],
}
DATABASE_ID = {"type": "string", "minLength": 1, "maxLength": 191}
TABLE_NAME = {"type": "string", "minLength": 1, "maxLength": 191}
DATASOURCE = {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"}
QUERY = {"type": "string", "minLength": 1, "maxLength": 2000}
SQL_TEXT = {"type": "string", "minLength": 1, "maxLength": 32768}
STRING_ARRAY = {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 191}, "maxItems": 1000, "uniqueItems": True}


def input_schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "$schema": DRAFT, "type": "object", "additionalProperties": False,
        "properties": properties, "required": required or [],
    }


def metadata_result(data_schema: dict[str, Any], *, paged: bool = False) -> dict[str, Any]:
    properties = {
        "data": data_schema,
        "source_info": {"type": "object"},
        "message": {"type": ["string", "null"]},
    }
    required = ["data", "source_info", "message"]
    if paged:
        properties["page"] = PAGE_OUTPUT
        required.append("page")
    return {"type": "object", "additionalProperties": False, "properties": properties, "required": required}


def error_array() -> dict[str, Any]:
    return {"type": "array", "items": {"type": "string"}, "maxItems": 200}


def sql_parse_data() -> dict[str, Any]:
    return {
        "type": "object", "additionalProperties": False,
        "properties": {
            "success": {"type": "boolean"}, "error": {"type": ["string", "null"]},
            "tree": {"type": ["object", "null"]}, "dialect": {"type": "string"},
        },
        "required": ["success", "error", "tree", "dialect"],
    }


def query_scope_data() -> dict[str, Any]:
    return {
        "type": "object", "additionalProperties": False,
        "properties": {
            "valid": {"type": "boolean"}, "scope_valid": {"type": "boolean"},
            "read_only_safe": {"type": "boolean"}, "errors": error_array(),
            "tables": {"type": "array", "items": {"type": "string"}},
            "dialect": {"type": "string"},
        },
        "required": ["valid", "scope_valid", "read_only_safe", "errors", "tables", "dialect"],
    }


def validate_sql_data() -> dict[str, Any]:
    return {
        "type": "object", "additionalProperties": False,
        "properties": {
            "valid": {"type": "boolean"}, "syntax_valid": {"type": "boolean"},
            "execution_valid": {"type": "boolean"}, "read_only_safe": {"type": "boolean"},
            "errors": error_array(), "warnings": error_array(),
            "formatted_sql": {"type": "string"},
            "query_scope": query_scope_data(), "dialect": {"type": "string"},
        },
        "required": [
            "valid", "syntax_valid", "execution_valid", "read_only_safe", "errors",
            "warnings", "formatted_sql", "query_scope", "dialect",
        ],
    }


def semantic_signature_schema() -> dict[str, Any]:
    return {"type": "object"}


def semantic_compare_data() -> dict[str, Any]:
    return {
        "type": "object", "additionalProperties": False,
        "properties": {
            "signature_consistent": {"type": "boolean"},
            "equivalence_proven": {"const": False},
            "risk_level": {"enum": ["none", "low", "medium", "high", "unknown"]},
            "differences": {"type": "object"},
            "note": {"type": "string"},
            "original_signature": semantic_signature_schema(),
            "candidate_signature": semantic_signature_schema(),
            "dialect": {"type": "string"},
        },
        "required": [
            "signature_consistent", "equivalence_proven", "risk_level", "differences",
            "note", "original_signature", "candidate_signature", "dialect",
        ],
    }
