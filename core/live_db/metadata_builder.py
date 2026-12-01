"""从已测试命名连接构建数据库—表—字段三层知识图谱。

本模块只反射元数据，不推断外键、JOIN 或字段血缘；业务关系和血缘由 SQL
血缘解析入口补充。连接 URL 与凭据不会进入 SchemaExtractResult 或 Neo4j。
"""
from __future__ import annotations

from typing import Any, Dict

from core.graph_builder.extractors.live_db_extractor import _APP_TABLES
from core.graph_builder.loader import Neo4jGraphBuilder
from core.graph_builder.models import (
    ColumnIR,
    DatabaseIR,
    SchemaExtractResult,
    TableIR,
)

from .connections import (
    create_connection_engine,
    dialect_label,
    normalize_connection,
)
from .manager import LiveDbError

_SQLITE_APP_TABLES = _APP_TABLES | {"conversations", "chat_messages"}


def _table_comment(inspector, table_name: str, schema: str | None) -> str | None:
    try:
        comment = inspector.get_table_comment(table_name, schema=schema)
        return comment.get("text") or None
    except Exception:
        return None


def extract_metadata(config: Dict[str, Any]) -> SchemaExtractResult:
    """反射全部表和字段；驱动不支持注释时仅留空，不影响结构构建。"""
    cfg = normalize_connection(config)
    connection_id = str(cfg.get("id") or "").strip()
    if not connection_id:
        raise ValueError("数据库配置缺少 ID，请先保存")

    engine = None
    try:
        from sqlalchemy import inspect

        engine = create_connection_engine(cfg)
        inspector = inspect(engine)
        schema = cfg["schema"] or (
            cfg["database"] if cfg["dialect"] == "hive" else None
        )
        database_id = f"livedb:{connection_id}"
        physical_database = schema or cfg["database"]
        database = DatabaseIR(
            id=database_id,
            database_id=database_id,
            name=cfg["name"],
            description=f"{dialect_label(cfg['dialect'])} 活体数据库",
            db_type=cfg["dialect"],
            db_language="SQL",
            properties={"physical_database": physical_database},
        )
        result = SchemaExtractResult(
            databases=[database],
            metadata={
                "source_type": "named_live_db",
                "connection_id": connection_id,
                "db_type": cfg["dialect"],
            },
        )
        table_names = sorted(inspector.get_table_names(schema=schema))
        for table_name in table_names:
            if cfg["dialect"] == "sqlite" and table_name.lower() in _SQLITE_APP_TABLES:
                continue
            try:
                primary_keys = set(
                    inspector.get_pk_constraint(table_name, schema=schema)
                    .get("constrained_columns") or []
                )
            except Exception:
                primary_keys = set()
            table = TableIR(
                name=table_name,
                database=physical_database,
                database_id=database_id,
                description=_table_comment(inspector, table_name, schema),
            )
            for column in inspector.get_columns(table_name, schema=schema):
                is_primary = column["name"] in primary_keys or bool(
                    column.get("primary_key")
                )
                default = column.get("default")
                table.columns.append(ColumnIR(
                    name=column["name"],
                    data_type=str(column.get("type") or ""),
                    description=column.get("comment") or None,
                    is_primary_key=is_primary,
                    is_nullable=False if is_primary else bool(
                        column.get("nullable", True)
                    ),
                    default_value=str(default) if default is not None else None,
                ))
            result.tables.append(table)
        return result
    except LiveDbError:
        raise
    except Exception as exc:
        raise LiveDbError(
            f"{dialect_label(cfg['dialect'])} 元数据读取失败：{exc}"
        ) from exc
    finally:
        if engine is not None:
            engine.dispose()


def _verify_three_layers(client, database_id: str, expected: Dict[str, int]) -> Dict[str, int]:
    rows = client.execute_query(
        """
        MATCH (d:Database {database_id: $database_id})
        OPTIONAL MATCH (d)-[:HAS_TABLE]->(t:Table)
        OPTIONAL MATCH (t)-[:HAS_COLUMN]->(c:Column)
        RETURN count(DISTINCT d) AS databases,
               count(DISTINCT t) AS tables,
               count(DISTINCT c) AS columns
        """,
        {"database_id": database_id},
        raise_on_error=True,
    )
    actual = rows[0] if rows else {"databases": 0, "tables": 0, "columns": 0}
    missing = [
        key for key, count in expected.items()
        if int(actual.get(key) or 0) < count
    ]
    if missing:
        raise LiveDbError(f"图谱装载校验失败：{', '.join(missing)} 写入数量不足")
    return {key: int(actual.get(key) or 0) for key in expected}


def build_three_layer_graph(config: Dict[str, Any], neo4j_client) -> Dict[str, Any]:
    """反射并原子装载三层结构，不创建 CONNECTS 或血缘关系。"""
    if not getattr(neo4j_client, "driver", None):
        raise ConnectionError("Neo4j 客户端未连接，无法装载知识图谱")
    result = extract_metadata(config)
    database_id = result.databases[0].database_id
    expected = {
        "databases": 1,
        "tables": len(result.tables),
        "columns": sum(len(table.columns) for table in result.tables),
    }
    with neo4j_client.atomic_writes():
        written = Neo4jGraphBuilder(neo4j_client).build(result)
    verified = _verify_three_layers(neo4j_client, database_id, expected)
    return {
        "extract": expected,
        "load": written,
        "verified": verified,
        "relationships": 0,
    }
