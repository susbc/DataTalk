"""Metadata／Graph MCP：只包装 MetadataService 与现有 Neo4j 查询。"""
from __future__ import annotations

from typing import Any

from core.metadata.models import MetadataSource
from core.metadata.service import MetadataService

from .errors import PERMISSION_DENIED, RESULT_TOO_LARGE, UPSTREAM_UNAVAILABLE, ToolFailure
from .pagination import decode_cursor, paginate
from .schemas import (
    DATABASE_ID, DATASOURCE, PAGE_INPUT, QUERY, TABLE_NAME, input_schema, metadata_result,
)
from .services import DomainServices
from .spec import DomainResult, ToolSpec

METADATA_SCHEMA_VERSION = "metadata.v1"
GRAPH_SCHEMA_VERSION = "graph.v1"
SEMANTIC_SCHEMA_VERSION = "semantic.v1"
MAX_SCHEMA_COLUMNS = 500
MAX_GRAPH_ITEMS = 100
MAX_SEARCH_OFFSET = 1000


def _domain_result(result: Any, payload: dict[str, Any], *, complete: bool | None = None,
                   note: str | None = None, graph: bool = False) -> DomainResult:
    source = result.source_info
    # 活体库的 MCP 列表和表结构要求读取成功。授权过滤造成的部分可见性另由 complete 标记。
    if source.source == MetadataSource.UNKNOWN or (source.source == MetadataSource.LIVE_DB and not source.is_complete):
        raise ToolFailure(UPSTREAM_UNAVAILABLE, "元数据来源暂时不可用，请检查连接后重试", retryable=True)
    source_note = "仅包含授权范围内的表" if source.source == MetadataSource.LIVE_DB and complete is False else source.note
    combined_note = "；".join(item for item in (source_note, note) if item) or None
    is_complete = source.is_complete if complete is None else complete
    payload = dict(payload)
    payload["source_info"] = {**payload["source_info"], "note": combined_note, "is_complete": is_complete}
    return DomainResult(
        data=payload, source=source.source.value, updated_at=source.updated_at,
        is_complete=is_complete,
        note=combined_note, schema_version=GRAPH_SCHEMA_VERSION if graph else METADATA_SCHEMA_VERSION,
        snapshot_id=None,
    )


def _page_query(tool: str, arguments: dict[str, Any], identity) -> dict[str, Any]:
    """只将查询与授权摘要写入游标，每次请求仍独立鉴权。"""
    return {
        "tool": tool, "arguments": {key: value for key, value in arguments.items() if key != "cursor"},
        "tenant": identity.tenant_id,
        "principals": [
            (principal.subject, sorted(principal.allowed_databases), sorted(principal.allowed_tables))
            for principal in (identity.user, identity.service)
        ],
    }


def _paged_metadata_result(result: Any, items: list[dict[str, Any]], arguments: dict[str, Any], query: dict,
                           *, graph: bool = False, complete: bool | None = None) -> DomainResult:
    selected, page = paginate(items, arguments, query)
    payload = result.to_dict()
    if len(items) != len(payload["data"] or []):
        payload["message"] = f"授权范围内共 {len(items)} 项"
    payload["data"] = selected
    payload["page"] = page
    return _domain_result(result, payload, graph=graph, complete=complete, note="分页结果仅表示当前页")


def list_databases(services: DomainServices):
    def handler(arguments, identity):
        result = services.require_metadata().list_databases()
        rows = result.to_dict()["data"] or []
        filtered = [
            row for row in rows
            if identity.user.permits_database(str(row.get("database_id")))
            and identity.service.permits_database(str(row.get("database_id")))
        ]
        return _paged_metadata_result(
            result, filtered, arguments, _page_query("list_databases", arguments, identity),
            complete=result.source_info.is_complete and len(filtered) == len(rows),
        )
    return handler


def _visible_table(identity, name: str | None) -> bool:
    return bool(name and identity.user.permits_table(name) and identity.service.permits_table(name))


def list_tables(services: DomainServices):
    def handler(arguments, identity):
        service = services.require_metadata()
        database_id = arguments["database_id"]
        if database_id == "live:postgresql" and isinstance(service, MetadataService):
            if not service.permits_postgres(database_id=database_id, tenant_id=identity.tenant_id):
                raise ToolFailure(PERMISSION_DENIED, "PostgreSQL 数据源不在授权租户内")
            result = service.list_tables(database_id, tenant_id=identity.tenant_id)
        else:
            result = service.list_tables(database_id)
        rows = result.to_dict()["data"] or []
        visible = [row for row in rows if _visible_table(identity, row.get("name"))]
        return _paged_metadata_result(
            result, visible, arguments, _page_query("list_tables", arguments, identity),
            complete=result.source_info.is_complete and len(visible) == len(rows),
        )
    return handler


def get_table_schema(services: DomainServices):
    def handler(arguments, identity):
        service = services.require_metadata()
        database_id, table_name = arguments["database_id"], arguments["table_name"]
        _require_table(identity, table_name)
        if database_id == "live:postgresql" and isinstance(service, MetadataService):
            if not service.permits_postgres(database_id=database_id, tenant_id=identity.tenant_id):
                raise ToolFailure(PERMISSION_DENIED, "PostgreSQL 数据源不在授权租户内")
            result = service.get_table_schema(database_id, table_name, tenant_id=identity.tenant_id)
        else:
            result = service.get_table_schema(database_id, table_name)
        payload = result.to_dict()
        schema = payload.get("data") or {}
        columns = schema.get("columns") or []
        if schema:
            _require_table(identity, (schema.get("table") or {}).get("name") or table_name)
            for column in columns:
                if column.get("table_name"):
                    _require_table(identity, column["table_name"])
        if len(columns) > MAX_SCHEMA_COLUMNS:
            raise ToolFailure(RESULT_TOO_LARGE, "单表字段数量超过 MCP 上限")
        return _domain_result(result, payload)
    return handler


def search_columns(services: DomainServices):
    def handler(arguments, identity):
        query = _page_query("search_columns", arguments, identity)
        offset = decode_cursor(arguments.get("cursor"), query)
        if offset >= MAX_SEARCH_OFFSET:
            raise ToolFailure(RESULT_TOO_LARGE, "字段搜索分页超过最大扫描窗口")
        size = arguments.get("page_size", 20)
        service = services.require_metadata()
        end = min(offset + size, MAX_SEARCH_OFFSET)
        fetch_limit = min(end + 1, MAX_SEARCH_OFFSET)
        options = {}
        user, server = identity.user.allowed_tables, identity.service.allowed_tables
        if "*" not in user or "*" not in server:
            if isinstance(service, MetadataService):
                options["allowed_tables"] = sorted(name for name in user | server if _visible_table(identity, name))
            else:
                # 旧适配器仅支持 limit，取有界候选集后再按授权结果计算游标。
                fetch_limit = MAX_SEARCH_OFFSET
        result = service.search_columns(
            arguments["keyword"], arguments["database_id"], limit=fetch_limit, **options,
        )
        payload = result.to_dict()
        candidates = payload["data"] or []
        rows = [row for row in candidates if _visible_table(identity, row.get("table_name"))]
        selected, page = paginate(rows[:MAX_SEARCH_OFFSET], arguments, query)
        page["total"] = None  # 有界预取并不能给出全库字段总数。
        if candidates:
            payload["message"] = f"本页返回 {len(selected)} 个可访问字段"
        payload["data"] = selected
        payload["page"] = page
        return _domain_result(result, payload, complete=False, note="字段搜索为授权范围内的有限匹配结果")
    return handler


def _require_table(identity, value: str) -> None:
    if not identity.user.permits_table(value) or not identity.service.permits_table(value):
        raise ToolFailure(PERMISSION_DENIED, "表或血缘节点不在授权范围内")


def get_table_relations(services: DomainServices):
    def handler(arguments, identity):
        table_name = arguments["table_name"]
        _require_table(identity, table_name)
        scope = {"database_id": arguments["database_id"]} if "database_id" in arguments else {}
        result = services.require_metadata().get_table_relations(table_name, **scope)
        rows = result.to_dict()["data"] or []
        filtered = [
            row for row in rows
            if identity.user.permits_table(row["from_table"])
            and identity.user.permits_table(row["to_table"])
            and identity.service.permits_table(row["from_table"])
            and identity.service.permits_table(row["to_table"])
        ]
        selected, page = paginate(filtered, arguments, _page_query("get_table_relations", arguments, identity))
        payload = result.to_dict()
        if len(filtered) != len(rows):
            payload["message"] = f"授权范围内共 {len(filtered)} 条表关系"
        payload["data"] = selected
        payload["page"] = page
        return _domain_result(
            result, payload, graph=True,
            complete=result.source_info.is_complete and len(filtered) == len(rows),
            note="关系来自 Neo4j 已导入图谱，不代表真实数据库完整外键集合",
        )
    return handler


def get_lineage(services: DomainServices):
    def handler(arguments, identity):
        table_id = arguments["table_id"]
        service = services.require_metadata()
        scope = {"database_id": arguments["database_id"]} if "database_id" in arguments else {}
        grants = [
            sorted(principal.allowed_tables) for principal in (identity.user, identity.service)
            if "*" not in principal.allowed_tables
        ]
        if grants:
            # Agent 先经表结构取得不透明 ID。只有目标库内的实际节点才能证明表名授权适用。
            if not _visible_table(identity, table_id) and not (
                "database_id" in arguments and isinstance(service, MetadataService)
                and service.permits_lineage_start(table_id, arguments["database_id"], grants)
            ):
                raise ToolFailure(PERMISSION_DENIED, "表或血缘节点不在授权范围内")
            scope["table_scopes"] = grants
        result = service.get_table_lineage(
            table_id, arguments.get("direction", "upstream"), arguments.get("depth", 3), **scope,
        )
        payload = result.to_dict()
        lineage = payload.get("data") or {}
        rows = lineage.get("related_tables") or []
        filtered = [
            row for row in rows
            if (
                identity.user.permits_table(str(row.get("table_id")))
                or identity.user.permits_table(str(row.get("name")))
            ) and (
                identity.service.permits_table(str(row.get("table_id")))
                or identity.service.permits_table(str(row.get("name")))
            )
        ]
        if len(filtered) > MAX_GRAPH_ITEMS:
            raise ToolFailure(RESULT_TOO_LARGE, "血缘节点超过 MCP 返回上限")
        if len(filtered) != len(rows):
            payload["message"] = f"授权范围内共 {len(filtered)} 张血缘关联表"
        lineage["related_tables"] = filtered
        payload["data"] = lineage
        return _domain_result(
            result, payload, graph=True,
            complete=result.source_info.is_complete and len(filtered) == len(rows),
            note="血缘为 Neo4j 已导入关系的有限深度查询",
        )
    return handler


def get_graph_stats(services: DomainServices):
    def handler(arguments, identity):
        result = services.require_metadata().get_graph_statistics()
        return _domain_result(
            result, result.to_dict(), graph=True,
            note="仅统计 Neo4j 图谱节点和边，禁止解释为真实数据库全量统计",
        )
    return handler


def get_semantic_snapshot(services: DomainServices):
    def handler(arguments, identity):
        if services.semantic_registry is None:
            raise RuntimeError("SemanticRegistry 未装配")
        snapshot = services.semantic_registry.get_snapshot()
        if snapshot.datasource != arguments["datasource"]:
            raise ToolFailure(PERMISSION_DENIED, "活动语义快照与请求数据源不一致")
        payload = {
            "datasource": snapshot.datasource, "model_version": snapshot.model_version,
            "content_sha256": snapshot.content_sha256, "compiled_at": snapshot.compiled_at,
            "snapshot": snapshot.model_dump(mode="json"),
        }
        return DomainResult(
            data=payload, source="semantic_registry",
            updated_at=_iso_timestamp(snapshot.compiled_at), is_complete=True,
            note="已加载且通过完整性与内容摘要校验的不可变语义快照",
            schema_version=SEMANTIC_SCHEMA_VERSION, snapshot_id=snapshot.content_sha256,
            semantic_version=snapshot.model_version,
        )
    return handler


def _iso_timestamp(value: str) -> float | None:
    from datetime import datetime
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def build_metadata_specs(services: DomainServices) -> list[ToolSpec]:
    database_object = {"type": "object"}
    table_object = {"type": "object"}
    column_object = {"type": "object"}
    page_props = {**PAGE_INPUT}
    return [
        ToolSpec(
            "list_databases", "metadata", "列出当前身份授权范围内的逻辑数据库", "metadata:read",
            input_schema(dict(page_props)),
            metadata_result({"type": "array", "items": database_object}, paged=True),
            list_databases(services), timeout_seconds=3,
        ),
        ToolSpec(
            "list_tables", "metadata", "列出指定逻辑连接的表并标明真实库／图谱／缓存来源", "metadata:read",
            input_schema({"database_id": DATABASE_ID, **page_props}, ["database_id"]),
            metadata_result({"type": "array", "items": table_object}, paged=True),
            list_tables(services), timeout_seconds=5,
        ),
        ToolSpec(
            "get_table_schema", "metadata", "获取单表结构和字段来源，最多 500 个字段", "metadata:read",
            input_schema({"database_id": DATABASE_ID, "table_name": TABLE_NAME}, ["database_id", "table_name"]),
            metadata_result({"type": ["object", "null"]}), get_table_schema(services),
            timeout_seconds=5, max_result_bytes=524_288,
        ),
        ToolSpec(
            "search_columns", "metadata", "按关键词搜索字段，游标扫描窗口最多 1000 条", "metadata:read",
            input_schema({"keyword": QUERY, "database_id": DATABASE_ID, **page_props}, ["keyword", "database_id"]),
            metadata_result({"type": "array", "items": column_object}, paged=True),
            search_columns(services), timeout_seconds=4,
        ),
        ToolSpec(
            "get_table_relations", "graph", "获取授权表的 Neo4j JOIN 关系及证据字段", "graph:read",
            input_schema({"table_name": TABLE_NAME, "database_id": DATABASE_ID, **page_props}, ["table_name"]),
            metadata_result({"type": "array", "items": {"type": "object"}}, paged=True),
            get_table_relations(services), timeout_seconds=4,
        ),
        ToolSpec(
            "get_lineage", "graph", "查询授权节点的上游或下游表级血缘", "graph:read",
            input_schema({
                "table_id": TABLE_NAME,
                "database_id": DATABASE_ID,
                "direction": {"enum": ["upstream", "downstream"], "default": "upstream"},
                "depth": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3},
            }, ["table_id"]),
            metadata_result({"type": ["object", "null"]}), get_lineage(services), timeout_seconds=5,
        ),
        ToolSpec(
            "get_graph_stats", "graph", "获取 Neo4j 图谱统计；不是实际数据库全量统计", "graph:read",
            input_schema({}), metadata_result({"type": "object"}), get_graph_stats(services),
            timeout_seconds=3,
        ),
        ToolSpec(
            "get_semantic_snapshot", "graph", "读取指定数据源已验证的不可变语义快照", "graph:read",
            input_schema({"datasource": DATASOURCE}, ["datasource"]),
            {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "datasource": DATASOURCE, "model_version": {"type": "string"},
                    "content_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "compiled_at": {"type": "string"}, "snapshot": {"type": "object"},
                },
                "required": ["datasource", "model_version", "content_sha256", "compiled_at", "snapshot"],
            },
            get_semantic_snapshot(services), timeout_seconds=2, max_result_bytes=1_048_576,
        ),
    ]
