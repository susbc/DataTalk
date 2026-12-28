"""从已测试命名连接构建数据库—表—字段三层知识图谱。

本模块只反射元数据，不推断外键、JOIN 或字段血缘；业务关系和血缘由 SQL
血缘解析入口补充。连接 URL 与凭据不会进入 SchemaExtractResult 或 Neo4j。
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict

from core.graph_builder.loader import Neo4jGraphBuilder
from core.graph_builder.models import (
    ColumnIR,
    DatabaseIR,
    SchemaExtractResult,
    TableIR,
)
from core.knowledge.neo4j_client import Neo4jClient
from core.sqlite_tables import SQLITE_APP_TABLES
from core.utils.log_sanitizer import log_safe_exception

from .config_store import DatabaseConfigStore
from .connections import (
    create_connection_engine,
    dialect_label,
    graph_database_id as _database_id,
    normalize_connection,
)
from .manager import LiveDbError
from .schema_sync import LiveSyncPreview, apply_sync, make_preview, read_nodes, source_revision


@dataclass(frozen=True)
class LiveBuildTarget:
    """已核对的图谱目标。revision 绑定实际图谱、已有节点与名称占用情况。"""

    database_id: str
    name: str
    existing: bool
    conflict: bool
    revision: str
    preserved_id: str | int | None = None
    sync_managed: bool = False


def plan_live_build(client, config: dict) -> LiveBuildTarget:
    """只读预览命名连接的图谱目标，禁止按显示名称推断已有库的归属。"""
    return _read_target(client, normalize_connection(config))


def _read_target(client, cfg: dict, *, tx=None) -> LiveBuildTarget:
    database_id = _database_id(cfg)
    name = cfg["name"]
    alternate = f"{name} [{database_id.rsplit(':', 1)[1][:8]}]"
    params = {"database_id": database_id, "names": [name, alternate]}
    # 预览不写入。事务内按固定顺序锁定候选节点后再读取属性，防止核对后改名。
    lock = "SET d.name = d.name" if tx is not None else ""
    query = f"""
        MATCH (d:Database)
        WHERE d.database_id = $database_id OR d.id = $database_id OR d.name IN $names
        WITH d ORDER BY elementId(d)
        {lock}
        RETURN elementId(d) AS uid, d.id AS node_id, d.database_id AS database_id,
               d.name AS name, d.db_type AS db_type, d.snapshot_managed AS snapshot_managed,
               d.lineage_revision AS lineage_revision, toString(d.updated_at) AS updated_at,
               toString(d.created_at) AS created_at, d.schema_source AS schema_source,
               d.schema_revision AS schema_revision, toString(d.schema_synced_at) AS schema_synced_at
        ORDER BY uid
    """
    rows = (tx.run(query, params).data() if tx is not None
            else client.execute_query(query, params, True))
    matches = [r for r in rows if database_id in (r.get("database_id"), r.get("node_id"))]
    if len(matches) > 1 or sum(r.get("name") == name for r in rows) > 1:
        raise LiveDbError("目标知识库的 ID 或名称不唯一，请核对图谱。")
    current = matches[0] if matches else None
    if current is not None:
        if current.get("snapshot_managed"):
            raise LiveDbError("目标知识库由快照管理，不能直接构建。")
        # 装载器只按 database_id 合并。仅 id 命中时写入会生成第二个同 ID 的库。
        if (current.get("database_id") != database_id
                or current.get("node_id") not in (None, database_id)
                or str(current.get("db_type") or cfg["dialect"]).lower() != cfg["dialect"]):
            raise LiveDbError("目标知识库标识或数据库类型冲突，请核对图谱。")
    occupied = next((r for r in rows if r is not current and r.get("name") == name), None)
    conflict = occupied is not None
    if conflict and any(r is not current and r.get("name") == alternate for r in rows):
        raise LiveDbError("带版本标识的知识库名称也已占用，请修改连接名称。")
    graph = [getattr(client, key, None) for key in ("uri", "user", "database")]
    revision = hashlib.sha256(json.dumps([graph, rows], sort_keys=True, default=str).encode()).hexdigest()
    preserved = None
    if occupied:
        preserved = occupied.get("database_id")
        if preserved is None:
            preserved = occupied.get("node_id")
    return LiveBuildTarget(database_id, alternate if conflict else name, current is not None,
                           conflict, revision, preserved,
                           (current or {}).get("schema_source") == "named_live_db")


def _table_comment(inspector, table: TableIR, schema: str | None, warnings: set) -> None:
    try:
        comment = inspector.get_table_comment(table.name, schema=schema)
        table.description = comment.get("text") or None
    except NotImplementedError:
        # SQLite 等不支持注释的方言无法确认旧注释已被清除。
        table.properties["comment_unavailable"] = True
    except Exception:
        warnings.add("部分表的注释读取失败，已暂停退役。")


@contextmanager
def _metadata_inspector(cfg):
    """同一次构建固定使用一个连接，避免按表重新打开已被替换的数据库文件。"""
    engine = None
    try:
        from sqlalchemy import inspect

        engine = create_connection_engine(cfg, sqlite_read_only=True)
        with engine.connect() as connection:
            yield inspect(connection)
    except LiveDbError:
        raise
    except Exception as exc:
        error_id = log_safe_exception("database_metadata_read", exc)
        raise LiveDbError(
            f"{dialect_label(cfg['dialect'])} 元数据读取失败，请检查连接和权限。错误编号 {error_id}"
        ) from None
    finally:
        if engine is not None:
            engine.dispose()


def extract_metadata(config: Dict[str, Any]) -> SchemaExtractResult:
    """反射全部表和字段；驱动不支持注释时仅留空，不影响结构构建。"""
    cfg = normalize_connection(config)
    database_id = _database_id(cfg)
    with _metadata_inspector(cfg) as inspector:
        schema = cfg["schema"] or (
            cfg["database"] if cfg["dialect"] == "hive" else None
        )
        # SQLite 的默认库名为 main。不要将本地文件绝对路径发送给图谱服务。
        physical_database = "main" if cfg["dialect"] == "sqlite" else schema or cfg["database"]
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
                "connection_id": str(cfg["id"]).strip(),
                "db_type": cfg["dialect"],
            },
        )
        warnings = set()
        table_names = sorted(inspector.get_table_names(schema=schema))
        for table_name in table_names:
            if cfg["dialect"] == "sqlite" and table_name.lower() in SQLITE_APP_TABLES:
                continue
            try:
                primary_keys = set(
                    inspector.get_pk_constraint(table_name, schema=schema)
                    .get("constrained_columns") or []
                )
            except Exception:
                warnings.add("部分表的主键信息读取失败，已暂停退役。")
                primary_keys = set()
            table = TableIR(
                name=table_name,
                database=physical_database,
                database_id=database_id,
            )
            _table_comment(inspector, table, schema, warnings)
            for column in inspector.get_columns(table_name, schema=schema):
                if column.get("type") is None or "nullable" not in column:
                    warnings.add("部分字段的类型或可空性读取不完整，已暂停退役。")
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
                    properties={"comment_unavailable": "comment" not in column},
                ))
            if not primary_keys.issubset(c.name for c in table.columns):
                warnings.add("部分表的主键与字段清单不一致，已暂停退役。")
            result.tables.append(table)
        if warnings:
            result.metadata["reflection_warnings"] = sorted(warnings)
        return result


def _verify_three_layers(database_id: str, expected: Dict[str, int], *, tx) -> Dict[str, int]:
    """同一事务内复核写入后的实际归属，阻止 MERGE 更新别的库或快照的节点。"""
    query = """
        MATCH (d:Database {database_id: $database_id})
        OPTIONAL MATCH (d)-[:HAS_TABLE]->(t:Table)
        OPTIONAL MATCH (t)-[:HAS_COLUMN]->(c:Column)
        WITH d, t, c,
             coalesce(d.snapshot_managed, false) OR coalesce(t.snapshot_managed, false)
             OR coalesce(c.snapshot_managed, false)
             OR EXISTS {
                 MATCH (other:Database)-[:HAS_TABLE|CONTAINS]->(t)
                 WHERE other <> d
             }
             OR EXISTS {
                 MATCH (other:Table)-[:HAS_COLUMN|CONTAINS]->(c)
                 WHERE other <> t
             } AS conflict
        RETURN count(DISTINCT d) AS databases,
               count(DISTINCT t) AS tables,
               count(DISTINCT c) AS columns,
               count(CASE WHEN conflict THEN 1 END) AS conflicts
        """
    rows = tx.run(query, {"database_id": database_id}).data()
    actual = rows[0] if rows else {"databases": 0, "tables": 0, "columns": 0}
    if actual.get("conflicts"):
        raise LiveDbError("图谱目标受快照管理或与其他对象共享表、字段，已停止装载")
    missing = [
        key for key, count in expected.items()
        if int(actual.get(key) or 0) < count
    ]
    if missing:
        raise LiveDbError(f"图谱装载校验失败：{', '.join(missing)} 写入数量不足")
    return {key: int(actual.get(key) or 0) for key in expected}


def preview_live_sync(
    client, config: dict, *, connection_store: DatabaseConfigStore | None = None,
    expected_target: LiveBuildTarget | None = None,
) -> LiveSyncPreview:
    """仅读取已选连接及其图谱，不将凭据、连接参数或整份元数据放入会话预览。"""
    if connection_store is not None:
        connection_store.require_tested_snapshot(config)
    target = plan_live_build(client, config)
    if expected_target is not None and target != expected_target:
        raise LiveDbError("目标知识库已变更，请重新选择并核对。")
    result = extract_metadata(config)
    if result.databases[0].database_id != target.database_id:
        raise LiveDbError("源库已变更，请重新选择并核对。")
    nodes = read_nodes(client, target.database_id)
    if connection_store is not None:
        connection_store.require_tested_snapshot(config)
    return make_preview(target, result, nodes)


def _reserve_target(tx, target):
    if not target.existing:
        # 通过唯一约束预留新库，避免两个窗口同时预览为空后合并到彼此的目标。
        tx.run("""
            CREATE (d:Database {database_id: $database_id, name: $name, created_at: datetime()})
        """, {"database_id": target.database_id, "name": target.name}).consume()


def build_three_layer_graph(
    config: Dict[str, Any], neo4j_client, *, connection_store: DatabaseConfigStore | None = None,
    expected_target: LiveBuildTarget | None = None,
    expected_sync: LiveSyncPreview | None = None, retire_missing: bool = False,
) -> Dict[str, Any]:
    """反射并原子装载三层结构，不创建 CONNECTS 或血缘关系。"""
    if not getattr(neo4j_client, "driver", None):
        raise ConnectionError("Neo4j 客户端未连接，无法装载知识图谱")
    if connection_store is not None:
        connection_store.require_tested_snapshot(config)
    if retire_missing and (retire_missing is not True or not expected_sync or not expected_sync.can_retire):
        raise LiveDbError("缺少可用的差异预览或源库反射不完整，不能退役。")
    if expected_sync is None and isinstance(neo4j_client, Neo4jClient) and (
        expected_target is None or expected_target.sync_managed
    ):
        # 已同步的库即使由旧调用方直接构建，也须恢复重现对象并保留未确认的缺失项。
        expected_sync = preview_live_sync(
            neo4j_client, config, connection_store=connection_store, expected_target=expected_target,
        )
    if expected_sync is not None:
        if expected_target is not None and expected_target != expected_sync.target:
            raise LiveDbError("同步预览与所选知识库不一致。")
        expected_target = expected_sync.target
    result = extract_metadata(config)
    database_id = result.databases[0].database_id
    changed = "目标知识库或同名库已变更，请重新核对后构建。"
    if expected_target is not None:
        if database_id != expected_target.database_id:
            raise LiveDbError(changed)
        result.databases[0].name = expected_target.name

    if expected_sync is not None:
        def sync(tx):
            target = _read_target(neo4j_client, normalize_connection(config), tx=tx)
            if target != expected_sync.target:
                raise LiveDbError(changed)
            before = read_nodes(neo4j_client, database_id, tx=tx, lock=True)
            if make_preview(target, result, before) != expected_sync:
                raise LiveDbError("源库、知识库或关联关系已变化，请重新预览差异。")
            _reserve_target(tx, target)
            stats = apply_sync(tx, neo4j_client, result, before, expected_sync, retire_missing=retire_missing)
            # 跨库无法共用事务。提交前重新反射源库，期间出现结构漂移则回滚整批图谱写入。
            if source_revision(extract_metadata(config)) != source_revision(result):
                raise LiveDbError("同步过程中源库结构已变化，请重新预览差异。")
            if connection_store is not None:
                connection_store.require_tested_snapshot(config)
            return stats

        return neo4j_client.execute_write_transaction(sync)

    if result.metadata.get("reflection_warnings") or any(not t.columns for t in result.tables):
        raise LiveDbError("源库反射不完整，请重新预览差异后构建。")
    expected = {
        "databases": 1,
        "tables": len(result.tables),
        "columns": sum(len(table.columns) for table in result.tables),
    }
    verified = {}

    def check_target(tx):
        current = _read_target(neo4j_client, normalize_connection(config), tx=tx)
        if current != expected_target:
            raise LiveDbError(changed)
        _reserve_target(tx, current)

    def verify_before_commit(tx):
        verified.update(_verify_three_layers(database_id, expected, tx=tx))
        if connection_store is not None:
            connection_store.require_tested_snapshot(config)

    if connection_store is not None:
        connection_store.require_tested_snapshot(config)
    options = {"preflight": check_target} if expected_target is not None else {}
    with neo4j_client.atomic_writes(validator=verify_before_commit, **options):
        written = Neo4jGraphBuilder(neo4j_client).build(result)
    return {
        "extract": expected,
        "load": written,
        "verified": verified,
        "relationships": 0,
    }
