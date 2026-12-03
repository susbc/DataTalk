"""SQL MCP：复用现有 SQLValidator、AST 安全校验和优化器语义签名。"""
from __future__ import annotations

import time

from core.agents.base import AgentContext
from core.agents.sql_optimizer import SQLOptimizationAgent
from core.sql.validator import (
    SQLValidator, is_safe_read_query, validate_query_scope, validate_sql,
)

from .schemas import (
    DIALECTS, SQL_TEXT, STRING_ARRAY, input_schema, query_scope_data,
    semantic_compare_data, sql_parse_data, validate_sql_data,
)
from .spec import DomainResult, ToolSpec

SQL_SCHEMA_VERSION = "sql.v1"


def _result(data) -> DomainResult:
    return DomainResult(
        data=data, source="sql_validator", updated_at=time.time(), is_complete=True,
        note="确定性静态分析结果；未连接数据库执行，也不构成查询结果等价证明",
        schema_version=SQL_SCHEMA_VERSION,
    )


def _scope(arguments) -> dict:
    dialect = arguments.get("dialect", "mysql")
    sql = arguments["sql"]
    scope = validate_query_scope(
        sql,
        allowed_tables=arguments.get("allowed_tables"),
        allowed_schemas=arguments.get("allowed_schemas"),
        blocked_tables=arguments.get("blocked_tables"),
        dialect=dialect,
    )
    read_only_safe = is_safe_read_query(sql, dialect=dialect)
    errors = list(scope["errors"])
    if not read_only_safe:
        errors.append("只允许单条、无副作用的 SELECT／集合查询")
    return {
        "valid": scope["valid"] and read_only_safe,
        "scope_valid": scope["valid"], "read_only_safe": read_only_safe,
        "errors": list(dict.fromkeys(errors)), "tables": scope["tables"], "dialect": dialect,
    }


def parse_sql_handler(arguments, identity) -> DomainResult:
    dialect = arguments.get("dialect", "mysql")
    parsed = SQLValidator(dialect=dialect).parse(arguments["sql"])
    # raw_tree 是 SQLFluff 内部对象，禁止进入 JSON-RPC 或 LLM 上下文。
    data = {
        "success": parsed["success"], "error": parsed.get("error"),
        "tree": parsed.get("tree"), "dialect": dialect,
    }
    return _result(data)


def validate_sql_handler(arguments, identity) -> DomainResult:
    dialect = arguments.get("dialect", "mysql")
    sql = arguments["sql"]
    validation = validate_sql(
        sql, dialect=dialect, execution_check=arguments.get("execution_check", True)
    )
    query_scope = _scope(arguments)
    errors = list(dict.fromkeys([*validation["errors"], *query_scope["errors"]]))
    data = {
        "valid": validation["valid"] and query_scope["valid"],
        "syntax_valid": validation["syntax_valid"],
        "execution_valid": validation["execution_valid"] and query_scope["read_only_safe"],
        "read_only_safe": query_scope["read_only_safe"],
        "errors": errors, "warnings": validation["warnings"],
        "formatted_sql": validation["formatted_sql"], "query_scope": query_scope,
        "dialect": dialect,
    }
    return _result(data)


def check_query_scope_handler(arguments, identity) -> DomainResult:
    return _result(_scope(arguments))


def compare_semantic_signature_handler(arguments, identity) -> DomainResult:
    # 调用现有优化 Agent 的同一签名提取与差异算法；不复制 AST 规则。
    optimizer = SQLOptimizationAgent(AgentContext())
    checked = optimizer._check_semantic_equivalence(
        arguments["original_sql"], arguments["candidate_sql"], arguments.get("dialect", "mysql")
    )
    consistent = bool(checked.get("equivalent"))
    data = {
        "signature_consistent": consistent,
        "equivalence_proven": False,
        "risk_level": checked.get("risk_level", "unknown"),
        "differences": checked.get("differences") or {},
        "note": (
            f"{checked.get('note') or ''}；语义签名仅用于风险检查，"
            "一致时不证明查询结果等价，仍需目标库业务数据验证。"
        ),
        "original_signature": checked.get("original_signature") or {},
        "candidate_signature": checked.get("optimized_signature") or {},
        "dialect": arguments.get("dialect", "mysql"),
    }
    return _result(data)


_SCOPE_PROPERTIES = {
    "allowed_tables": STRING_ARRAY, "allowed_schemas": STRING_ARRAY,
    "blocked_tables": STRING_ARRAY,
}


def build_sql_specs() -> list[ToolSpec]:
    dialect = {"enum": DIALECTS, "default": "mysql"}
    return [
        ToolSpec(
            "parse_sql", "sql", "使用现有 SQLFluff 解析器返回可序列化 AST", "sql:validate",
            input_schema({"sql": SQL_TEXT, "dialect": dialect}, ["sql"]),
            sql_parse_data(), parse_sql_handler, timeout_seconds=5, max_result_bytes=1_048_576,
        ),
        ToolSpec(
            "validate_sql", "sql", "执行语法、只读、危险函数及查询范围静态校验", "sql:validate",
            input_schema({
                "sql": SQL_TEXT, "dialect": dialect,
                "execution_check": {"type": "boolean", "default": True}, **_SCOPE_PROPERTIES,
            }, ["sql"]),
            validate_sql_data(), validate_sql_handler, timeout_seconds=8,
        ),
        ToolSpec(
            "check_query_scope", "sql", "使用 sqlglot AST 检查只读类型、系统 Schema 和表范围", "sql:validate",
            input_schema({"sql": SQL_TEXT, "dialect": dialect, **_SCOPE_PROPERTIES}, ["sql"]),
            query_scope_data(), check_query_scope_handler, timeout_seconds=4,
        ),
        ToolSpec(
            "compare_semantic_signature", "sql", "复用优化器语义签名对比；不证明结果等价", "sql:validate",
            input_schema({
                "original_sql": SQL_TEXT, "candidate_sql": SQL_TEXT, "dialect": dialect,
            }, ["original_sql", "candidate_sql"]),
            semantic_compare_data(), compare_semantic_signature_handler, timeout_seconds=5,
        ),
    ]
