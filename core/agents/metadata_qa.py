"""Metadata QA Agent：数据库元数据与知识图谱问答。"""
from __future__ import annotations

from typing import Any, Dict, Optional

from loguru import logger

from core.live_db import parse_live_target
from core.metadata.models import MetadataSource

from .base import AgentInput, BaseAgent
from .response import AgentResponse, AgentStatus, Artifact


class MetadataQAAgent(BaseAgent):
    """元数据问讯 Agent。

    支持：
    - 数据库/表数量统计
    - 表列表、表结构、字段信息
    - 字段搜索、表关系、血缘查询
    - 知识图谱统计

    所有回答必须标明数据来源、更新时间与完整性。
    """

    name = "metadata_qa_agent"
    supported_intents = ("metadata_qa",)

    def execute(self, agent_input: AgentInput) -> AgentResponse:
        service = getattr(self.context, "metadata_service", None)
        if service is None:
            return self._error(agent_input, "MetadataService 未装配")

        # Router 的 action 可能放在 parameters 外，这里统一从 parameters 读取
        params = dict(agent_input.parameters)
        action = params.pop("action", None) or agent_input.context.get("route_action") or "auto"

        try:
            return self._dispatch(agent_input, action, params)
        except Exception as exc:
            logger.error("Metadata QA 执行失败 ({})", type(exc).__name__)
            return self._error(
                agent_input,
                f"元数据查询失败：{type(exc).__name__}",
                content="元数据查询暂时不可用，请稍后重试或检查数据库连接。",
            )

    # ==================== 动作分发 ====================

    def _dispatch(self, agent_input: AgentInput, action: str, params: Dict[str, Any]) -> AgentResponse:
        if self._is_live_selection(agent_input) and action in {
            "lineage", "table_relations", "graph_stats", "list_databases",
        }:
            return AgentResponse.clarify_response(
                conversation_id=agent_input.conversation_id, message_id=agent_input.message_id,
                intent=agent_input.intent, agent=self.name,
                question=("活体数据库支持查询表和字段。查看知识图谱关系、血缘、统计或知识库列表，"
                          "请切换到知识库数据库。"),
            )
        handlers = {
            "count_tables": self._handle_count_tables,
            "list_tables": self._handle_list_tables,
            "table_schema": self._handle_table_schema,
            "column_info": self._handle_column_info,
            "search_columns": self._handle_search_columns,
            "lineage": self._handle_lineage,
            "table_relations": self._handle_table_relations,
            "graph_stats": self._handle_graph_stats,
            "list_databases": self._handle_list_databases,
        }
        handler = handlers.get(action)
        if handler is None:
            # 自动推断：有表名时优先查表结构，否则列出表
            if params.get("table_names"):
                return self._handle_table_schema(agent_input, params)
            return self._handle_list_tables(agent_input, params)
        return handler(agent_input, params)

    # ==================== 具体动作 ====================

    def _handle_count_tables(self, agent_input: AgentInput, params: Dict[str, Any]) -> AgentResponse:
        database_id = self._resolve_database_id(agent_input, params)
        result = self.context.metadata_service.count_tables(database_id)
        if failure := self._check_metadata_result(agent_input, result, allow_partial=True):
            return failure
        count = result.data
        source = result.source_info

        content = (
            f"当前查询范围内共有 **{count} 张表**。\n\n"
            f"{self._format_source_note(source, result.message)}"
        )
        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.COMPLETED,
            content=content,
            data={"count": count, "database_id": database_id},
            artifacts=[
                Artifact(
                    type=Artifact.GRAPH_STATS,
                    data={"tables": count, "source_info": source.to_dict()},
                )
            ],
            context_update={
                "task": {
                    "intent": agent_input.intent,
                    "agent": self.name,
                    "database_connection_id": database_id,
                }
            },
            diagnostics={"source_info": source.to_dict()},
        )

    def _handle_list_tables(self, agent_input: AgentInput, params: Dict[str, Any]) -> AgentResponse:
        database_id = self._resolve_database_id(agent_input, params)
        result = self.context.metadata_service.list_tables(database_id)
        if failure := self._check_metadata_result(agent_input, result, allow_partial=True):
            return failure
        tables = result.data or []

        if not tables:
            content = f"未查询到表信息。{self._format_source_note(result.source_info, result.message)}"
        else:
            lines = [f"- **{t.name}**" + (f"：{t.comment}" if t.comment else "") for t in tables[:50]]
            content = (
                f"共查询到 **{len(tables)} 张表**（展示前 {min(len(tables), 50)} 张）：\n\n"
                + "\n".join(lines)
                + f"\n\n{self._format_source_note(result.source_info, result.message)}"
            )

        table_payload = [
            {
                "table_id": t.table_id,
                "name": t.name,
                "comment": t.comment,
                "source_info": t.source_info.to_dict(),
            }
            for t in tables
        ]
        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.COMPLETED,
            content=content,
            data={"tables": table_payload, "database_id": database_id},
            artifacts=[
                Artifact(
                    type=Artifact.TABLE_LIST,
                    data={"tables": table_payload, "source_info": result.source_info.to_dict()},
                )
            ],
            context_update={
                "task": {
                    "intent": agent_input.intent,
                    "agent": self.name,
                    "database_connection_id": database_id,
                    "tables": [t.name for t in tables[:10]],
                }
            },
            diagnostics={"source_info": result.source_info.to_dict()},
        )

    def _handle_table_schema(self, agent_input: AgentInput, params: Dict[str, Any]) -> AgentResponse:
        database_id = self._resolve_database_id(agent_input, params)
        table_names = params.get("table_names") or []
        if not table_names:
            return AgentResponse.clarify_response(
                conversation_id=agent_input.conversation_id,
                message_id=agent_input.message_id,
                question="请告诉我要查询哪张表的结构。",
                intent=agent_input.intent,
                agent=self.name,
            )
        table_name = table_names[0]
        result = self.context.metadata_service.get_table_schema(database_id, table_name)
        if failure := self._check_metadata_result(agent_input, result):
            return failure
        schema = result.data
        if not schema:
            return AgentResponse(
                conversation_id=agent_input.conversation_id,
                message_id=agent_input.message_id,
                intent=agent_input.intent,
                agent=self.name,
                status=AgentStatus.COMPLETED,
                content=f"未找到表 **{table_name}** 的结构信息。{self._format_source_note(result.source_info, result.message)}",
                error=None,
                diagnostics={"source_info": result.source_info.to_dict()},
            )

        columns = schema.columns or []
        lines = [
            "| 字段名 | 类型 | 主键 | 可空 | 注释 |",
            "|---|---|---|---|---|",
        ]
        for col in columns:
            lines.append(
                f"| {col.name} | {col.data_type or '-'} | "
                f"{'是' if col.is_primary_key else '否'} | "
                f"{'是' if col.is_nullable else '否' if col.is_nullable is not None else '-'} | "
                f"{col.comment or '-'} |"
            )

        content = (
            f"表 **{table_name}**"
            + (f"（{schema.table.comment}）" if schema.table.comment else "")
            + f" 共有 **{len(columns)} 个字段**：\n\n"
            + "\n".join(lines)
            + f"\n\n{self._format_source_note(result.source_info, result.message)}"
        )

        schema_payload = {
            "table": {
                "table_id": schema.table.table_id,
                "name": schema.table.name,
                "comment": schema.table.comment,
            },
            "columns": [
                {
                    "name": c.name,
                    "data_type": c.data_type,
                    "comment": c.comment,
                    "is_primary_key": c.is_primary_key,
                    "is_nullable": c.is_nullable,
                }
                for c in columns
            ],
            "source_info": result.source_info.to_dict(),
        }
        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.COMPLETED,
            content=content,
            data=schema_payload,
            artifacts=[Artifact(type=Artifact.TABLE_SCHEMA, data=schema_payload)],
            context_update={
                "task": {
                    "intent": agent_input.intent,
                    "agent": self.name,
                    "database_connection_id": database_id,
                    "tables": [table_name],
                    "columns": [c.name for c in columns[:20]],
                    "last_metadata_object": {"type": "table", "name": table_name},
                }
            },
            diagnostics={"source_info": result.source_info.to_dict()},
        )

    def _handle_column_info(self, agent_input: AgentInput, params: Dict[str, Any]) -> AgentResponse:
        # 目前通过表结构返回字段信息；后续可扩展精确到单个字段
        return self._handle_table_schema(agent_input, params)

    def _handle_search_columns(self, agent_input: AgentInput, params: Dict[str, Any]) -> AgentResponse:
        keyword = params.get("keyword") or self._extract_keyword(agent_input.user_query)
        if not keyword:
            return AgentResponse.clarify_response(
                conversation_id=agent_input.conversation_id,
                message_id=agent_input.message_id,
                question="请告诉我要搜索哪个字段名或关键词。",
                intent=agent_input.intent,
                agent=self.name,
            )
        database_id = self._resolve_database_id(agent_input, params)
        result = self.context.metadata_service.search_columns(keyword, database_id)
        if failure := self._check_metadata_result(agent_input, result, allow_partial=True):
            return failure
        columns = result.data or []

        if columns:
            lines = [f"- **{c.table_name}.{c.name}**（{c.data_type or '-'}）" + (f"：{c.comment}" if c.comment else "") for c in columns]
            content = (
                f"包含关键词 **{keyword}** 的字段匹配到 **{len(columns)} 个**：\n\n"
                + "\n".join(lines)
                + f"\n\n{self._format_source_note(result.source_info, result.message)}"
            )
        else:
            content = f"未找到包含关键词 **{keyword}** 的字段。{self._format_source_note(result.source_info, result.message)}"

        payload = [
            {
                "table_name": c.table_name,
                "name": c.name,
                "data_type": c.data_type,
                "comment": c.comment,
            }
            for c in columns
        ]
        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.COMPLETED,
            content=content,
            data={"columns": payload},
            artifacts=[
                Artifact(
                    type=Artifact.COLUMN_LIST,
                    data={"columns": payload, "source_info": result.source_info.to_dict()},
                )
            ],
            context_update={
                "task": {
                    "intent": agent_input.intent,
                    "agent": self.name,
                    "database_connection_id": database_id,
                    "columns": [c.name for c in columns[:20]],
                }
            },
            diagnostics={"source_info": result.source_info.to_dict()},
        )

    def _handle_lineage(self, agent_input: AgentInput, params: Dict[str, Any]) -> AgentResponse:
        table_names = params.get("table_names") or []
        if not table_names:
            return AgentResponse.clarify_response(
                conversation_id=agent_input.conversation_id,
                message_id=agent_input.message_id,
                question="请告诉我要查询哪张表的血缘关系。",
                intent=agent_input.intent,
                agent=self.name,
            )
        table_name = table_names[0]
        direction = params.get("direction") or ("downstream" if "下游" in agent_input.user_query else "upstream")
        depth = int(params.get("depth") or 3)

        # 先用表名解析 table_id（Neo4j 血缘查询需要完整 ID）
        database_id = self._resolve_database_id(agent_input, params)
        schema_result = self.context.metadata_service.get_table_schema(database_id, table_name)
        if failure := self._check_metadata_result(agent_input, schema_result):
            return failure
        table = getattr(schema_result.data, "table", None)
        table_id = getattr(table, "table_id", None)
        if database_id is not None and not table_id:
            return AgentResponse.clarify_response(
                conversation_id=agent_input.conversation_id, message_id=agent_input.message_id,
                intent=agent_input.intent, agent=self.name,
                question=f"无法在当前知识库确认表 {table_name}，请核对知识库和表名后重试。",
            )
        table_id = table_id or table_name
        result = self.context.metadata_service.get_table_lineage(
            table_id, direction, depth, database_id=database_id,
        )
        if failure := self._check_metadata_result(agent_input, result):
            return failure
        lineage = result.data
        related = getattr(lineage, "related_tables", []) or []

        direction_cn = "上游" if direction == "upstream" else "下游"
        if related:
            lines = [f"- **{t.name}**" + (f"：{t.comment}" if t.comment else "") for t in related]
            content = (
                f"表 **{table_name}** 的{direction_cn}表（深度 <= {depth}）共有 **{len(related)} 张**：\n\n"
                + "\n".join(lines)
                + f"\n\n{self._format_source_note(result.source_info, result.message)}"
            )
        else:
            content = f"未查询到表 **{table_name}** 的{direction_cn}血缘关系。{self._format_source_note(result.source_info, result.message)}"

        payload = {
            "table_id": table_id,
            "table_name": table_name,
            "direction": direction,
            "depth": depth,
            "related_tables": [{"table_id": t.table_id, "name": t.name, "comment": t.comment} for t in related],
            "source_info": result.source_info.to_dict(),
        }
        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.COMPLETED,
            content=content,
            data=payload,
            artifacts=[Artifact(type=Artifact.LINEAGE_GRAPH, data=payload)],
            context_update={
                "task": {
                    "intent": agent_input.intent,
                    "agent": self.name,
                    "tables": [table_name],
                    "database_connection_id": database_id,
                    "last_metadata_object": {"type": "lineage", "table": table_name, "direction": direction},
                }
            },
            diagnostics={"source_info": result.source_info.to_dict()},
        )

    def _handle_table_relations(self, agent_input: AgentInput, params: Dict[str, Any]) -> AgentResponse:
        table_names = params.get("table_names") or []
        if not table_names:
            return AgentResponse.clarify_response(
                conversation_id=agent_input.conversation_id,
                message_id=agent_input.message_id,
                question="请告诉我要查询哪张表的关联关系。",
                intent=agent_input.intent,
                agent=self.name,
            )
        table_name = table_names[0]
        database_id = self._resolve_database_id(agent_input, params)
        result = self.context.metadata_service.get_table_relations(table_name, database_id=database_id)
        if failure := self._check_metadata_result(agent_input, result):
            return failure
        relations = result.data or []

        if relations:
            lines = []
            for r in relations:
                join_desc = f"{r.from_table}.{r.from_column or '?'} = {r.to_table}.{r.to_column or '?'}"
                extra = f"，类型：{r.join_type}" if r.join_type else ""
                weight = f"，权重：{r.weight:.2f}" if r.weight is not None else ""
                lines.append(f"- {join_desc}{extra}{weight}")
            content = (
                f"表 **{table_name}** 的关联关系如下：\n\n"
                + "\n".join(lines)
                + f"\n\n{self._format_source_note(result.source_info, result.message)}"
            )
        else:
            content = f"当前知识图谱未发现表 **{table_name}** 的关联关系，不能凭空构造 JOIN 条件。{self._format_source_note(result.source_info, result.message)}"

        payload = [
            {
                "from_table": r.from_table,
                "to_table": r.to_table,
                "from_column": r.from_column,
                "to_column": r.to_column,
                "join_type": r.join_type,
                "weight": r.weight,
                "extra_condition": r.extra_condition,
            }
            for r in relations
        ]
        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.COMPLETED,
            content=content,
            data={"relations": payload},
            artifacts=[
                Artifact(
                    type=Artifact.RELATION_LIST,
                    data={"relations": payload, "source_info": result.source_info.to_dict()},
                )
            ],
            context_update={
                "task": {
                    "intent": agent_input.intent,
                    "agent": self.name,
                    "tables": [table_name],
                    "database_connection_id": database_id,
                    "last_metadata_object": {"type": "relations", "table": table_name},
                }
            },
            diagnostics={"source_info": result.source_info.to_dict()},
        )

    def _handle_graph_stats(self, agent_input: AgentInput, params: Dict[str, Any]) -> AgentResponse:
        result = self.context.metadata_service.get_graph_statistics()
        if failure := self._check_metadata_result(agent_input, result):
            return failure
        stats = result.data
        content = (
            "当前 **Neo4j 知识图谱** 统计如下：\n\n"
            f"- 数据库节点：**{stats.databases}**\n"
            f"- 表节点：**{stats.tables}**\n"
            f"- 字段节点：**{stats.columns}**\n"
            f"- 关系边：**{stats.relationships}**\n\n"
            f"{self._format_source_note(result.source_info, result.message)}"
        )
        payload = {
            "databases": stats.databases,
            "tables": stats.tables,
            "columns": stats.columns,
            "relationships": stats.relationships,
            "source_info": result.source_info.to_dict(),
        }
        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.COMPLETED,
            content=content,
            data=payload,
            artifacts=[Artifact(type=Artifact.GRAPH_STATS, data=payload)],
            diagnostics={"source_info": result.source_info.to_dict()},
        )

    def _handle_list_databases(self, agent_input: AgentInput, params: Dict[str, Any]) -> AgentResponse:
        result = self.context.metadata_service.list_databases()
        if failure := self._check_metadata_result(agent_input, result):
            return failure
        databases = result.data or []
        if databases:
            lines = [f"- **{d.name}**（{d.db_type or '-'}）" for d in databases]
            content = (
                f"当前共有 **{len(databases)} 个数据库**：\n\n"
                + "\n".join(lines)
                + f"\n\n{self._format_source_note(result.source_info, result.message)}"
            )
        else:
            content = f"未查询到数据库信息。{self._format_source_note(result.source_info, result.message)}"
        payload = [
            {"database_id": d.database_id, "name": d.name, "db_type": d.db_type}
            for d in databases
        ]
        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.COMPLETED,
            content=content,
            data={"databases": payload},
            artifacts=[
                Artifact(
                    type=Artifact.TABLE_LIST,
                    data={"databases": payload, "source_info": result.source_info.to_dict()},
                )
            ],
            diagnostics={"source_info": result.source_info.to_dict()},
        )

    # ==================== 工具方法 ====================

    @staticmethod
    def _is_live_selection(agent_input: AgentInput) -> bool:
        return parse_live_target(agent_input.selected_database()) is not None

    def _check_metadata_result(self, agent_input: AgentInput, result, *, allow_partial: bool = False):
        source = result.source_info
        if self._is_live_selection(agent_input):
            if source.source == MetadataSource.LIVE_DB and (
                source.is_complete or (allow_partial and result.data is not None)
            ):
                return None
            message = "无法读取所选活体数据库的实时元数据，请检查连接后重试。"
        elif source.source == MetadataSource.UNKNOWN:
            message = "无法读取元数据，请检查连接后重试。"
        else:
            return None
        return AgentResponse.error_response(
            conversation_id=agent_input.conversation_id, message_id=agent_input.message_id,
            intent=agent_input.intent, agent=self.name,
            error=message, content=message,
            diagnostics={"source_info": source.to_dict()},
        )

    @staticmethod
    def _resolve_database_id(agent_input: AgentInput, params: Dict[str, Any]) -> str | int | None:
        return agent_input.selected_database(params)

    @staticmethod
    def _format_source_note(source_info: Any, message: Optional[str]) -> str:
        source_map = {
            "live_db": "真实数据库连接",
            "neo4j": "Neo4j 知识图谱",
            "sqlite_cache": "SQLite 本地缓存",
            "rag": "RAG 检索结果",
            "unknown": "未知来源",
        }
        source_name = source_map.get(source_info.source.value, source_info.source.value)
        completeness = "完整数据" if source_info.is_complete else "部分数据/可能不完整"
        updated = ""
        if source_info.updated_at:
            import datetime

            updated = f"，更新时间：{datetime.datetime.fromtimestamp(source_info.updated_at).strftime('%Y-%m-%d %H:%M:%S')}"
        note = f"，{source_info.note}" if source_info.note else ""
        prefix = f"数据来源：**{source_name}**（{completeness}{updated}{note}）"
        if message:
            return f"{prefix}。{message}"
        return prefix

    @staticmethod
    def _extract_keyword(user_query: str) -> Optional[str]:
        # 简单提取：形如 user_id 的标识符
        import re

        match = re.search(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\b", user_query or "")
        return match.group(1) if match else None
