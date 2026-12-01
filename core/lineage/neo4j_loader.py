"""血缘 Neo4j 幂等导入器（方案 §7）。

- 先建唯一约束（§7.1），全部写入走 UNWIND + MERGE（§7.3 导入顺序），
  重复导入不产生重复节点/关系（§1.3）；
- 血缘边带证据属性（§7.5/§9.2）：lineage_group_id / relation_type /
  expression / process_id / sql_version_id / confidence /
  verification_status / lineage_source / parser_status / is_current /
  created_at；
- 全部写操作包在 client.atomic_writes() 原子批次内，任一失败整批回滚
  （与 core.graph_builder 装载语义一致）。
"""
from __future__ import annotations

from typing import Any, Dict, List

from loguru import logger

from .knowledge_base import clear_lineage_edges_for_db
from .models import LineageDocument, utc_now_iso

_HIVE_LAYERS = {
    "ODS": ("原始数据层", 1),
    "DIM": ("维度数据层", 2),
    "DWD": ("明细数据层", 2),
    "DWM": ("轻度汇总层", 3),
    "DWS": ("汇总数据层", 3),
    "ADS": ("应用数据层", 4),
}

_CONSTRAINTS = [
    ("layer_id_unique", "Layer"),
    ("domain_id_unique", "Domain"),
    ("database_id_unique", "Database"),
    ("table_id_unique", "Table"),
    ("column_id_unique", "Column"),
    ("process_id_unique", "Process"),
    ("sql_version_id_unique", "SqlVersion"),
]

_BATCH = 500


class LineageNeo4jLoader:
    """标准血缘 JSON → Neo4j（幂等）。"""

    def __init__(self, neo4j_client):
        if not getattr(neo4j_client, "driver", None):
            raise ConnectionError("Neo4j 客户端未连接，无法装载血缘图谱")
        self.client = neo4j_client

    # ==================== 约束与索引 ====================

    def ensure_constraints(self) -> None:
        for name, label in _CONSTRAINTS:
            self.client.execute_query(
                f"CREATE CONSTRAINT {name} IF NOT EXISTS "
                f"FOR (n:{label}) REQUIRE n.id IS UNIQUE"
            )
        for name, label, prop in (
            ("table_name_index", "Table", "name"),
            ("table_qualified_name_index", "Table", "qualified_name"),
            ("column_name_index", "Column", "name"),
            ("process_task_id_index", "Process", "task_id"),
        ):
            self.client.execute_query(
                f"CREATE INDEX {name} IF NOT EXISTS "
                f"FOR (n:{label}) ON (n.{prop})"
            )

    # ==================== 主入口 ====================

    def load(self, doc: LineageDocument,
             target_database: Dict[str, Any] | None = None,
             replace_existing: bool = False) -> Dict[str, int]:
        """装载血缘；指定目标库时统一挂载，覆盖与写入处于同一原子批次。"""
        target = self._normalize_target(target_database)
        if replace_existing and target is None:
            raise ValueError("覆盖血缘关系时必须指定目标知识库")
        self.ensure_constraints()
        stats: Dict[str, int] = {"written": 0}

        def collect(delta: Dict[str, int]) -> None:
            stats["written"] += delta.get("written", 0)

        with self.client.atomic_writes():
            if target is not None and replace_existing:
                clear_lineage_edges_for_db(self.client, target["id"])
            collect(self._load_layers(doc, target))
            collect(self._load_nodes(doc))
            collect(self._load_contains(doc, target))
            collect(self._load_process_edges(doc))
            collect(self._load_table_lineage(doc))
            collect(self._load_column_lineage(doc))
            collect(self._load_dependencies(doc))
        logger.info(f"血缘装载完成：{stats}")
        return stats

    @staticmethod
    def _normalize_target(target: Dict[str, Any] | None) -> Dict[str, Any] | None:
        if target is None:
            return None
        db_id = str(target.get("id") or target.get("database_id") or "").strip()
        if not db_id:
            raise ValueError("目标知识库 ID 不能为空")
        return {
            "id": db_id,
            "name": str(target.get("name") or db_id).strip(),
            "db_type": str(target.get("db_type") or "hive").lower(),
            "db_language": str(target.get("db_language") or "SQL"),
            "_merge_property": (
                "database_id"
                if target.get("_merge_property") == "database_id" else "id"
            ),
        }

    @staticmethod
    def _hive_layer_id(table) -> str | None:
        name = str(table.database or "").upper()
        return f"layer:{name}" if name in _HIVE_LAYERS else None

    # ---------- 1. Layer / Domain / Database ----------

    def _load_layers(self, doc: LineageDocument,
                     target: Dict[str, Any] | None = None) -> Dict[str, int]:
        layer_rows = [{"id": n.id, "name": n.name, "name_cn": n.name_cn,
                       "level": n.level} for n in doc.layers]
        if target is not None:
            known = {row["id"] for row in layer_rows}
            for table in doc.tables:
                layer_name = str(table.database or "").upper()
                layer_id = self._hive_layer_id(table)
                if layer_id and layer_id not in known:
                    name_cn, level = _HIVE_LAYERS[layer_name]
                    layer_rows.append({
                        "id": layer_id, "name": layer_name,
                        "name_cn": name_cn, "level": level,
                    })
                    known.add(layer_id)
        stats = self._unwind("""
            UNWIND $rows AS row
            MERGE (n:Layer {id: row.id})
            SET n.name = row.name, n.name_cn = row.name_cn, n.level = row.level
        """, layer_rows)
        rows = [{"id": n.id, "name": n.name, "name_cn": n.name_cn}
                for n in doc.domains]
        stats.update(self._unwind("""
            UNWIND $rows AS row
            MERGE (n:Domain {id: row.id})
            SET n.name = row.name, n.name_cn = row.name_cn
        """, rows))
        if target is not None:
            # 按现有节点实际主键 MERGE，补齐另一套 ID 而不新建重复节点。
            rows = [{
                **target,
                "catalog": doc.metadata.catalog,
                "environment": doc.metadata.environment,
            }]
            merge_key = target["_merge_property"]
            stats.update(self._unwind(f"""
                UNWIND $rows AS row
                MERGE (n:Database {{{merge_key}: row.id}})
                SET n.id = coalesce(n.id, row.id),
                    n.database_id = coalesce(n.database_id, row.id),
                    n.name = row.name,
                    n.db_type = row.db_type, n.db_language = row.db_language,
                    n.catalog = row.catalog, n.environment = row.environment
            """, rows))
        else:
            rows = [{"id": n.id, "catalog": n.catalog, "environment": n.environment,
                     "name": n.name} for n in doc.databases]
            stats.update(self._unwind("""
                UNWIND $rows AS row
                MERGE (n:Database {id: row.id})
                SET n.catalog = row.catalog, n.environment = row.environment,
                    n.name = row.name
            """, rows))
        return stats

    # ---------- 2. Table / Column / Process / SqlVersion ----------

    def _load_nodes(self, doc: LineageDocument) -> Dict[str, int]:
        now = utc_now_iso()
        trows = [{
            "id": t.id, "qualified_name": t.qualified_name,
            "catalog": t.catalog, "environment": t.environment,
            "database": t.database, "name": t.name, "comment": t.comment,
            "layer_id": t.layer_id, "domain_id": t.domain_id,
            "table_type": t.table_type, "storage_format": t.storage_format,
            "data_grain": t.data_grain,
            "partition_keys": t.partition_keys,
            "database_node_id": f"database:{t.catalog}:{t.environment}:{t.database}",
            "updated_at": now,
        } for t in doc.tables]
        stats = self._unwind("""
            UNWIND $rows AS row
            MERGE (n:Table {id: row.id})
            SET n.qualified_name = row.qualified_name, n.catalog = row.catalog,
                n.environment = row.environment, n.database = row.database,
                n.name = row.name, n.comment = row.comment,
                n.layer_id = row.layer_id, n.domain_id = row.domain_id,
                n.table_type = row.table_type,
                n.storage_format = row.storage_format,
                n.data_grain = row.data_grain,
                n.partition_keys = row.partition_keys,
                n.updated_at = row.updated_at
        """, trows)

        crows: List[Dict[str, Any]] = []
        for t in doc.tables:
            for c in t.columns:
                crows.append({
                    "id": c.id, "name": c.name, "comment": c.comment,
                    "data_type": c.data_type,
                    "ordinal_position": c.ordinal_position,
                    "is_primary_key": c.is_primary_key,
                    "is_partition_key": c.is_partition_key,
                    "is_nullable": c.is_nullable,
                    "semantic_type": c.semantic_type,
                    "table_id": t.id,
                })
        stats.update(self._unwind("""
            UNWIND $rows AS row
            MERGE (n:Column {id: row.id})
            SET n.name = row.name, n.comment = row.comment,
                n.data_type = row.data_type,
                n.ordinal_position = row.ordinal_position,
                n.is_primary_key = row.is_primary_key,
                n.is_partition_key = row.is_partition_key,
                n.is_nullable = row.is_nullable,
                n.semantic_type = row.semantic_type
        """, crows))

        prows = [{
            "id": p.id, "name": p.name, "platform": p.platform,
            "project_id": p.project_id, "task_id": p.task_id,
            "engine": p.engine, "owner": p.owner,
        } for p in doc.processes]
        stats.update(self._unwind("""
            UNWIND $rows AS row
            MERGE (n:Process {id: row.id})
            SET n.name = row.name, n.platform = row.platform,
                n.project_id = row.project_id, n.task_id = row.task_id,
                n.engine = row.engine, n.owner = row.owner
        """, prows))

        srows = [{
            "id": s.id, "process_id": s.process_id, "sql_hash": s.sql_hash,
            "sql_text": s.sql_text, "parser_version": s.parser_version,
            "parse_status": s.parse_status.value,
        } for s in doc.sql_versions]
        stats.update(self._unwind("""
            UNWIND $rows AS row
            MERGE (n:SqlVersion {id: row.id})
            SET n.process_id = row.process_id, n.sql_hash = row.sql_hash,
                n.sql_text = row.sql_text,
                n.parser_version = row.parser_version,
                n.parse_status = row.parse_status
        """, srows))
        return stats

    # ---------- 3. 包含关系 ----------

    def _load_contains(self, doc: LineageDocument,
                       target: Dict[str, Any] | None = None) -> Dict[str, int]:
        if target is None:
            # 旧行为：parser 产出的最小表节点按物理库补齐 Database。
            stats = self._unwind("""
                UNWIND $rows AS row
                MERGE (d:Database {id: row.database_id})
                ON CREATE SET d.catalog = row.catalog, d.environment = row.environment,
                              d.name = row.database
            """, [{
                "database_id": f"database:{t.catalog}:{t.environment}:{t.database}",
                "catalog": t.catalog, "environment": t.environment,
                "database": t.database,
            } for t in doc.tables])
        else:
            stats = {"written": 0}

        rows = [{
            "layer_id": t.layer_id or (self._hive_layer_id(t) if target else None),
            "table_id": t.id,
        } for t in doc.tables if t.layer_id or (target and self._hive_layer_id(t))]
        stats = self._unwind("""
            UNWIND $rows AS row
            MATCH (l:Layer {id: row.layer_id}), (t:Table {id: row.table_id})
            MERGE (l)-[r:CONTAINS]->(t)
        """, rows)
        rows = [{"domain_id": t.domain_id, "table_id": t.id}
                for t in doc.tables if t.domain_id]
        stats.update(self._unwind("""
            UNWIND $rows AS row
            MATCH (d:Domain {id: row.domain_id}), (t:Table {id: row.table_id})
            MERGE (d)-[r:CONTAINS]->(t)
        """, rows))
        rows = [{
            "database_id": (
                target["id"] if target is not None
                else f"database:{t.catalog}:{t.environment}:{t.database}"
            ),
            "table_id": t.id,
        } for t in doc.tables]
        stats.update(self._unwind("""
            UNWIND $rows AS row
            MATCH (d:Database), (t:Table {id: row.table_id})
            WHERE d.id = row.database_id OR d.database_id = row.database_id
            MERGE (d)-[r:CONTAINS]->(t)
        """, rows))
        rows = [{"table_id": t.id, "column_id": c.id, "pos": c.ordinal_position}
                for t in doc.tables for c in t.columns]
        stats.update(self._unwind("""
            UNWIND $rows AS row
            MATCH (t:Table {id: row.table_id}), (c:Column {id: row.column_id})
            MERGE (t)-[r:CONTAINS]->(c)
            SET r.ordinal_position = row.pos
        """, rows))
        return stats

    # ---------- 4. Process 读写关系 ----------

    def _load_process_edges(self, doc: LineageDocument) -> Dict[str, int]:
        reads = set()
        writes = {}
        for e in doc.table_lineage:
            if e.process_id:
                reads.add((e.process_id, e.source_table_id))
                writes[(e.process_id, e.target_table_id)] = e.sql_version_id
        stats = self._unwind("""
            UNWIND $rows AS row
            MATCH (p:Process {id: row.process_id}), (t:Table {id: row.table_id})
            MERGE (p)-[r:READS]->(t)
        """, [{"process_id": p, "table_id": t} for p, t in sorted(reads)])
        stats.update(self._unwind("""
            UNWIND $rows AS row
            MATCH (p:Process {id: row.process_id}), (t:Table {id: row.table_id})
            MERGE (p)-[r:WRITES]->(t)
            SET r.sql_version_id = row.sql_version_id
        """, [{"process_id": p, "table_id": t, "sql_version_id": sv}
              for (p, t), sv in sorted(writes.items())]))
        stats.update(self._unwind("""
            UNWIND $rows AS row
            MATCH (p:Process {id: row.process_id}),
                  (s:SqlVersion {id: row.sql_version_id})
            MERGE (p)-[r:HAS_SQL_VERSION]->(s)
        """, [{"process_id": s.process_id, "sql_version_id": s.id}
              for s in doc.sql_versions]))
        return stats

    # ---------- 5-7. 血缘与依赖 ----------

    def _load_table_lineage(self, doc: LineageDocument) -> Dict[str, int]:
        rows = [{
            "id": e.id, "source": e.source_table_id,
            "target": e.target_table_id, "process_id": e.process_id,
            "sql_version_id": e.sql_version_id, "operation": e.operation,
            "confidence": e.confidence, "is_current": True,
            "lineage_source": "SQL_PARSE",
            "created_at": utc_now_iso(),
        } for e in doc.table_lineage]
        return self._unwind("""
            UNWIND $rows AS row
            MATCH (s:Table {id: row.source}), (t:Table {id: row.target})
            MERGE (s)-[r:DERIVES_TO {id: row.id}]->(t)
            SET r.process_id = row.process_id,
                r.sql_version_id = row.sql_version_id,
                r.operation = row.operation, r.confidence = row.confidence,
                r.is_current = row.is_current,
                r.lineage_source = row.lineage_source,
                r.created_at = row.created_at
        """, rows)

    def _load_column_lineage(self, doc: LineageDocument) -> Dict[str, int]:
        rows: List[Dict[str, Any]] = []
        for e in doc.column_lineage:
            # 多源字段拆成多条边，共用 lineage_group_id（§7.5）
            sources = e.source_column_ids or [None]
            for idx, sid in enumerate(sources):
                rows.append({
                    "id": f"{e.id}#{idx}" if len(sources) > 1 else e.id,
                    "source": sid, "target": e.target_column_id,
                    "lineage_group_id": e.lineage_group_id,
                    "relation_type": e.relation_type.value,
                    "expression": e.expression,
                    "process_id": e.process_id,
                    "sql_version_id": e.sql_version_id,
                    "confidence": e.confidence,
                    "verification_status": e.verification_status.value,
                    "is_current": True,
                    "lineage_source": "SQL_PARSE",
                    "created_at": utc_now_iso(),
                })
        return self._unwind("""
            UNWIND $rows AS row
            MATCH (s:Column {id: row.source}), (t:Column {id: row.target})
            MERGE (s)-[r:DERIVES_TO {id: row.id}]->(t)
            SET r.lineage_group_id = row.lineage_group_id,
                r.relation_type = row.relation_type,
                r.expression = row.expression,
                r.process_id = row.process_id,
                r.sql_version_id = row.sql_version_id,
                r.confidence = row.confidence,
                r.verification_status = row.verification_status,
                r.is_current = row.is_current,
                r.lineage_source = row.lineage_source,
                r.created_at = row.created_at
        """, rows)

    def _load_dependencies(self, doc: LineageDocument) -> Dict[str, int]:
        rows = [{
            "id": e.id, "source": e.source_column_id,
            "target": e.target_table_id, "dtype": e.dependency_type.value,
            "expression": e.expression, "process_id": e.process_id,
            "confidence": e.confidence, "is_current": True,
            "created_at": utc_now_iso(),
        } for e in doc.dependency_lineage]
        return self._unwind("""
            UNWIND $rows AS row
            MATCH (s:Column {id: row.source}), (t:Table {id: row.target})
            MERGE (s)-[r:DEPENDS_ON {id: row.id}]->(t)
            SET r.dependency_type = row.dtype, r.expression = row.expression,
                r.process_id = row.process_id, r.confidence = row.confidence,
                r.is_current = row.is_current, r.created_at = row.created_at
        """, rows)

    # ==================== 批次工具 ====================

    def _unwind(self, cypher: str, rows: List[Dict[str, Any]]) -> Dict[str, int]:
        """分批 UNWIND；返回 {写入行数} 统计（空批次直接返回 0）。"""
        if not rows:
            return {"written": 0}
        written = 0
        # 真实客户端在 atomic_writes 中通过 _execute_write 收集写入；
        # 测试/轻量客户端没有该方法时保持 execute_query 接口兼容。
        writer = getattr(self.client, "_execute_write", self.client.execute_query)
        for i in range(0, len(rows), _BATCH):
            chunk = rows[i:i + _BATCH]
            writer(cypher, {"rows": chunk})
            written += len(chunk)
        return {"written": written}
