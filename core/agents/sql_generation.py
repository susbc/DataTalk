"""SQL Generation Agent：包装现有 SQLGenerator，支持增量修改。"""
from __future__ import annotations

from typing import Any, Dict

from core.utils.log_sanitizer import log_safe_exception

from .base import AgentInput, BaseAgent
from .response import AgentResponse, AgentStatus, Artifact
from .sql_input import split_sql_request


class SQLGenerationAgent(BaseAgent):
    """SQL 生成 Agent。

    完整复用现有 `SQLGenerator.generate_sql()` 及 RAG + LLM 流水线，不修改内部实现。
    新增能力：
    - 作为专业 Agent 接入 Orchestrator。
    - 支持基于上一轮 SQL 的增量修改（通过显式上下文构造改写后的需求）。
    - 返回统一 AgentResponse。
    """

    name = "sql_generation_agent"
    supported_intents = ("sql_generate",)

    def execute(self, agent_input: AgentInput) -> AgentResponse:
        generator = getattr(self.context, "sql_generator", None)
        if generator is None:
            return self._error(agent_input, "SQLGenerator 未装配")

        params = agent_input.parameters or {}
        context_task = agent_input.context.get("current_task") or {}

        # 显式选库优先，数字 0 不能被视作缺失的路由参数。
        database_id = agent_input.selected_database()
        dialect = (
            params.get("source_dialect")
            or params.get("dialect")
            or context_task.get("dialect")
        )

        user_query = self._build_generation_query(agent_input, context_task)
        # 路由已判定是独立问题时，不能再通过近期消息把旧 SQL 和过滤条件带回来。
        conversation = agent_input.context.get("conversation_context", "")
        if agent_input.context_reference.get("use_history") is False:
            conversation = ""

        try:
            result = generator.generate_sql(
                user_query=user_query,
                session_id=agent_input.context.get("session_id"),
                target_dialect=dialect,
                target_database_id=database_id,
                auto_save_history=(
                    self.context.correctness_pipeline is not None
                    or self.context.config.get("history_auto_save", True)
                ),
                use_few_shot=True,
                conversation_context=conversation,
            )
        except Exception as exc:
            log_safe_exception("sql_generation_agent", exc)
            return self._error(
                agent_input,
                f"SQL 生成失败：{type(exc).__name__}",
                content="SQL 生成暂时不可用，请稍后重试。",
            )

        sql = result.get("sql")
        status = result.get("status")
        error = result.get("error")

        if not sql:
            return AgentResponse(
                conversation_id=agent_input.conversation_id,
                message_id=agent_input.message_id,
                intent=agent_input.intent,
                agent=self.name,
                status=AgentStatus.FAILED if status == "error" else AgentStatus.WAITING_FOR_INPUT,
                content=error or "未能生成 SQL，请补充更明确的查询需求。",
                data={"generation_status": status},
                error=error,
                diagnostics={"raw_status": status},
            )

        validation = result.get("validation") or {}
        rejected = (
            status == "error" or validation.get("valid") is False
            or result.get("executable") is False
        )
        validated = not rejected and validation.get("valid") is True
        if rejected and not error:
            issues = validation.get("issues") or []
            errors = validation.get("errors") or []
            error = next((i["message"] for i in issues if isinstance(i, dict) and i.get("message")), None)
            error = error or (errors[0] if errors else "SQL 校验未通过")

        content = error if rejected else self._build_content(result, user_query)
        tables = self._extract_tables_from_result(result, dialect or generator.sql_chain.dialect) if validated else []

        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.FAILED if rejected else AgentStatus.COMPLETED,
            content=content,
            error=error if rejected else None,
            data={
                "sql": sql,
                "dialect": dialect or generator.sql_chain.dialect,
                "database_id": database_id,
                "validation": validation,
                "history_id": result.get("history_id"),
                "thinking": result.get("thinking"),
            },
            artifacts=[
                Artifact(
                    type=Artifact.SQL,
                    data={
                        "sql": sql,
                        "dialect": dialect or generator.sql_chain.dialect,
                        "database_id": database_id,
                        "validation": validation,
                        "executable": False if rejected else result.get("executable"),
                        "history_id": result.get("history_id"),
                        "allowed_tables": result.get("allowed_tables"),
                        "allowed_schemas": result.get("allowed_schemas"),
                        "semantic_version": result.get("semantic_version"),
                        "content_sha256": result.get("content_sha256"),
                        "user_query": result.get("user_query") or user_query,
                    },
                )
            ],
            suggestions=self._build_suggestions(result) if validated else [],
            # 未通过校验的候选只供查看，禁止后续任务继承为最近一次有效 SQL。
            context_update={} if not validated else {
                "task": {
                    "intent": agent_input.intent,
                    "agent": self.name,
                    "requirement": user_query,
                    "sql": sql,
                    "dialect": dialect or generator.sql_chain.dialect,
                    "database_connection_id": database_id,
                    "tables": tables,
                }
            },
            diagnostics={
                "generation_status": status,
                "validation_valid": validation.get("valid"),
                "executable": False if rejected else result.get("executable"),
            },
        )

    # ==================== 内部方法 ====================

    @staticmethod
    def _build_generation_query(agent_input: AgentInput, context_task: Dict[str, Any]) -> str:
        """构造传给 SQLGenerator 的最终需求。

        对增量修改场景，将上一轮 SQL 与当前修改要求一起传入，让现有流水线
        结合 Schema 与 Few-Shot 生成新 SQL；不重写 SQLGenerator 内部逻辑。
        """
        user_query = agent_input.user_query
        params = agent_input.parameters or {}
        if (params.get("action") == "incremental_modify_sql"
                or agent_input.context_reference.get("inherited_sql")):
            from core.chain.prompts import IncrementalSQLQuery

            explicit_sql, instruction = split_sql_request(user_query)
            existing_sql = explicit_sql if explicit_sql is not None else (
                params.get("sql") or context_task.get("sql")
            )
            if not existing_sql:
                return user_query
            if explicit_sql:
                user_query = instruction.strip()
            requirement = user_query if explicit_sql else (params.get("query_requirement") or user_query)
            original = f"用户原始表达：{user_query}\n" if requirement != user_query else ""
            return IncrementalSQLQuery(
                "请基于以下已有 SQL 进行增量修改，保持未被要求修改的条件不变。\n"
                f"修改要求：{requirement}\n{original}\n"
                f"已有 SQL：\n{existing_sql}"
            )

        return params.get("query_requirement") or user_query

    @staticmethod
    def _build_content(result: Dict[str, Any], user_query: str) -> str:
        thinking = (result.get("thinking") or "").strip()
        if thinking:
            return thinking[:600]
        return "已根据你的需求生成 SQL。"

    @staticmethod
    def _extract_tables_from_result(result: Dict[str, Any], dialect: str) -> list[str]:
        """以最终 SQL（含治理修复）的引用为准，权限范围只用于恢复表名大小写。"""
        from core.live_db import LIVE_DB_DIALECTS, is_live_dialect
        from core.sql.validator import validate_query_scope

        if not isinstance(dialect, str):
            dialect = "sqlite"
        if is_live_dialect(dialect):
            dialect = LIVE_DB_DIALECTS[dialect].parse_dialect
        scope = validate_query_scope(result["sql"], dialect=dialect)
        if not scope["valid"]:
            return []
        allowed = result.get("allowed_tables") or []
        names = {name.rsplit(".", 1)[-1].lower(): name for name in allowed}
        tables = (name.rsplit(".", 1)[-1] for name in scope["tables"])
        return list(dict.fromkeys(names.get(name, name) for name in tables))[:20]

    @staticmethod
    def _build_suggestions(result: Dict[str, Any]) -> list[str]:
        suggestions = []
        if result.get("sql"):
            suggestions.append("执行 SQL 查看结果")
            suggestions.append("继续修改查询条件")
        return suggestions
