"""MetadataService 协议的 MCP Client 适配器，供现有 MetadataQAAgent 复用。"""
from __future__ import annotations

from typing import Any

from core.metadata.models import (
    ColumnInfo, DatabaseInfo, GraphStats, LineageInfo, MetadataQueryResult,
    MetadataSource, RelationInfo, SourceInfo, TableInfo, TableSchema,
)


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

    def list_databases(self) -> MetadataQueryResult:
        response = self._call("list_databases", {"page_size": 50})
        rows = response["data"]["data"]
        return self._result(response, [self._item(DatabaseInfo, row) for row in rows])

    def list_tables(self, database_id=None) -> MetadataQueryResult:
        response = self._call("list_tables", {"database_id": database_id, "page_size": 50})
        rows = response["data"]["data"]
        return self._result(response, [self._item(TableInfo, row) for row in rows])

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
        size = max(1, min(int(limit), 50))
        response = self._call("search_columns", {
            "keyword": keyword, "database_id": database_id, "page_size": size,
        })
        rows = response["data"]["data"]
        return self._result(response, [self._item(ColumnInfo, row) for row in rows])

    def get_table_relations(self, table_name: str) -> MetadataQueryResult:
        response = self._call("get_table_relations", {"table_name": table_name, "page_size": 50})
        rows = response["data"]["data"]
        return self._result(response, [self._item(RelationInfo, row) for row in rows])

    def get_table_lineage(self, table_id: str, direction: str = "upstream", depth: int = 3) -> MetadataQueryResult:
        response = self._call("get_lineage", {"table_id": table_id, "direction": direction, "depth": depth})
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
