"""MetadataService 协议的 MCP Client 适配器，供现有 MetadataQAAgent 复用。"""
from __future__ import annotations

from typing import Any

from core.metadata.models import (
    ColumnInfo, DatabaseInfo, GraphStats, LineageInfo, MetadataQueryResult,
    MetadataSource, RelationInfo, SourceInfo, TableInfo, TableSchema,
)

from .errors import INVALID_CURSOR
from .pagination import MAX_PAGE_SIZE


class MCPServiceError(RuntimeError):
    def __init__(self, code: str, message: str, *, trace_id: str):
        super().__init__(message)
        self.code = code
        self.trace_id = trace_id


class MCPMetadataService:
    """只替代传输适配，不重新实现 Metadata QA 或元数据查询逻辑。"""

    def __init__(self, client):
        self.client = client

    def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        response = self.client.call_tool(name, arguments)
        if not response.get("ok"):
            error = response.get("error") or {}
            raise MCPServiceError(
                error.get("code") or "UPSTREAM_UNAVAILABLE",
                error.get("message") or "MCP 元数据调用失败",
                trace_id=response.get("trace_id") or "",
            )
        return response

    @staticmethod
    def _source(payload: dict[str, Any]) -> SourceInfo:
        return SourceInfo(
            source=MetadataSource(payload["source"]),
            updated_at=payload.get("updated_at"),
            is_complete=bool(payload.get("is_complete")),
            note=payload.get("note"),
        )

    @classmethod
    def _result(cls, response: dict[str, Any], data: Any) -> MetadataQueryResult:
        payload = response["data"]
        return MetadataQueryResult(
            data=data, source_info=cls._source(payload["source_info"]),
            message=payload.get("message"),
        )

    @classmethod
    def _item(cls, model, payload: dict[str, Any]):
        values = dict(payload)
        values["source_info"] = cls._source(values["source_info"])
        return model(**values)

    def _collection(self, tool, model, arguments, *, limit: int | None = None) -> MetadataQueryResult:
        """读取授权范围内的各页。总数、来源或游标不一致时，不返回拼接后的半份结果。"""
        args = {**arguments, "page_size": min(limit, MAX_PAGE_SIZE) if limit else MAX_PAGE_SIZE}
        items = []
        seen = set()
        expected = None
        while True:
            response = self._call(tool, args)
            payload = response["data"]
            page, rows = payload["page"], payload["data"]
            total, cursor = page["total"], page["next_cursor"]
            source = payload["source_info"]
            current = (total, source["source"], source["is_complete"])
            if expected is None:
                expected = current
            end = len(items) + len(rows)
            if (
                current != expected or page["offset"] != len(items) or page["page_size"] != args["page_size"]
                or page["returned"] != len(rows) or len(rows) > args["page_size"]
                or (total is None and limit is None)
                or (total is not None and (end > total or page["has_more"] != (end < total)))
                or page["has_more"] != bool(cursor)
                or (cursor and (not rows or cursor in seen))
            ):
                raise MCPServiceError(
                    INVALID_CURSOR, "元数据分页已变化，请重新查询", trace_id=response.get("trace_id", ""),
                )
            items.extend(self._item(model, row) for row in rows)
            if not cursor or (limit is not None and end >= limit):
                result = self._result(response, items[:limit])
                if seen and tool == "search_columns":
                    result.message = f"共返回 {len(result.data)} 个可访问字段"
                return result
            seen.add(cursor)
            args = {**args, "cursor": cursor}

    def list_databases(self) -> MetadataQueryResult:
        return self._collection("list_databases", DatabaseInfo, {})

    def list_tables(self, database_id=None) -> MetadataQueryResult:
        return self._collection("list_tables", TableInfo, {"database_id": database_id})

    def count_tables(self, database_id=None) -> MetadataQueryResult:
        response = self._call("list_tables", {"database_id": database_id, "page_size": 1})
        total = response["data"]["page"]["total"]
        return self._result(response, total)

    def get_table_schema(self, database_id, table_name: str) -> MetadataQueryResult:
        response = self._call("get_table_schema", {"database_id": database_id, "table_name": table_name})
        payload = response["data"]["data"]
        schema = None
        if payload is not None:
            schema = TableSchema(
                table=self._item(TableInfo, payload["table"]),
                columns=[self._item(ColumnInfo, row) for row in payload["columns"]],
                source_info=self._source(payload["source_info"]),
            )
        return self._result(response, schema)

    def search_columns(self, keyword: str, database_id=None, limit: int = 20) -> MetadataQueryResult:
        return self._collection(
            "search_columns", ColumnInfo, {"keyword": keyword, "database_id": database_id},
            limit=max(1, int(limit)),
        )

    def get_table_relations(self, table_name: str, *, database_id: str | None = None) -> MetadataQueryResult:
        args = {"table_name": table_name}
        if database_id is not None:
            args["database_id"] = database_id
        return self._collection("get_table_relations", RelationInfo, args)

    def get_table_lineage(self, table_id: str, direction: str = "upstream", depth: int = 3,
                          *, database_id: str | None = None) -> MetadataQueryResult:
        args = {"table_id": table_id, "direction": direction, "depth": depth}
        if database_id is not None:
            args["database_id"] = database_id
        response = self._call("get_lineage", args)
        payload = response["data"]["data"]
        lineage = None
        if payload is not None:
            lineage = LineageInfo(
                table_id=payload["table_id"], direction=payload["direction"], depth=payload["depth"],
                related_tables=[self._item(TableInfo, row) for row in payload["related_tables"]],
                source_info=self._source(payload["source_info"]),
            )
        return self._result(response, lineage)

    def get_graph_statistics(self) -> MetadataQueryResult:
        response = self._call("get_graph_stats", {})
        return self._result(response, self._item(GraphStats, response["data"]["data"]))

    def close(self) -> None:
        self.client.close()
