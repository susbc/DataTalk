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
from uuid import uuid4

from loguru import logger

from .knowledge_base import clear_lineage_edges_for_db
from .models import LineageDocument, utc_now_iso
from .validator import LineageValidator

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
                f"FOR (n:{label}) REQUIRE n.id IS UNIQUE", raise_on_error=True,
            )
        for name, label, prop in (
            ("table_name_index", "Table", "name"),
            ("table_qualified_name_index", "Table", "qualified_name"),
            ("column_name_index", "Column", "name"),
            ("process_task_id_index", "Process", "task_id"),
        ):
            self.client.execute_query(
                f"CREATE INDEX {name} IF NOT EXISTS "
                f"FOR (n:{label}) ON (n.{prop})", raise_on_error=True,
            )

    # ==================== 主入口 ====================

    def load(self, doc: LineageDocument,
             target_database: Dict[str, Any] | None = None,
             replace_existing: bool = False) -> Dict[str, int]:
        """装载血缘；指定目标库时统一挂载，覆盖与写入处于同一原子批次。"""
        target = self._normalize_target(target_database)
        if replace_existing and target is None:
            raise ValueError("覆盖血缘关系时必须指定目标知识库")
        errors = LineageValidator().validate(doc, replace_existing=replace_existing)["errors"]
        if errors:
            raise ValueError("血缘文档包含重复 ID 或无效引用，或不满足覆盖条件，未写入。" + errors[0])
        self.ensure_constraints()

        def verify_revision(tx) -> None:
            # 在同一事务内复核，任何冲突都会回滚之前的删除和全部新写入。
            targets = list(tx.run("""
                MATCH (d:Database)
                WHERE coalesce(d.database_id, d.id) = $db
                RETURN d.lineage_revision AS revision, d.snapshot_managed AS managed
            """, {"db": target["id"]}))
            if any(row.get("managed") for row in targets):
                raise ValueError("目标知识库由快照管理，不能手动导入血缘。")
            if [row["revision"] for row in targets] != [target["revision"]]:
                raise ValueError("目标知识库或血缘关系已变更，请核对后重新导入。")
            # MERGE 按全局 ID 匹配。若已有节点属于别的库，整批回滚，避免改写其属性。
            conflicts = tx.run("""
                MATCH (other:Database)-[:HAS_TABLE|CONTAINS]->(t:Table)
                WHERE (coalesce(other.database_id, other.id) IS NULL OR coalesce(other.database_id, other.id) <> $db) AND (
                    t.id IN $tables
                    OR EXISTS {
                        MATCH (t)-[:HAS_COLUMN|CONTAINS]->(c:Column) WHERE c.id IN $columns
                    }
                    OR EXISTS {
                        MATCH (p:Process)-[:READS|WRITES]->(t)
                        WHERE p.id IN $processes OR EXISTS {
                            MATCH (p)-[:HAS_SQL_VERSION]->(v:SqlVersion) WHERE v.id IN $versions
                        }
                    }
                )
                RETURN 1 AS conflict LIMIT 1
            """, {
                "db": target["id"], "tables": list(doc.table_index()),
                "columns": list(doc.column_index()), "processes": list(doc.process_index()),
                "versions": list(doc.sql_version_index()),
            })
            if any(conflicts):
                raise ValueError("血缘节点 ID 已用于其他知识库，请核对来源与目标后重试。")

            conflicts = tx.run("""
                UNWIND $columns AS col
                MATCH (t:Table)-[:HAS_COLUMN|CONTAINS]->(c:Column {id:col.id})
                WHERE t.id IS NULL OR t.id <> col.table OR coalesce(c.snapshot_managed, false)
                   OR (c.database_id IS NOT NULL AND c.database_id <> $db)
                RETURN 1 AS conflict LIMIT 1
                UNION ALL
                UNWIND $versions AS version
                MATCH (p:Process)-[:HAS_SQL_VERSION]->(:SqlVersion {id:version.id})
                WHERE p.id IS NULL OR p.id <> version.process
                RETURN 1 AS conflict LIMIT 1
                UNION ALL
                UNWIND $tables AS tid
                MATCH (t:Table {id:tid})
                WHERE coalesce(t.snapshot_managed, false)
                   OR (t.database_id IS NOT NULL AND t.database_id <> $db)
                RETURN 1 AS conflict LIMIT 1
            """, {
                "db": target["id"], "tables": list(doc.table_index()),
                "columns": [{"id": c.id, "table": t.id} for t in doc.tables for c in t.columns],
                "versions": [{"id": v.id, "process": v.process_id} for v in doc.sql_versions],
            })
            if any(conflicts):
                raise ValueError("血缘节点已有其他归属或受快照管理，请核对来源与目标。")

        options = {"validator": verify_revision} if target else {}
        with self.client.atomic_writes(**options):
            if target is not None and replace_existing:
                clear_lineage_edges_for_db(self.client, target["id"])
            written = self._load_layers(doc, target)
            written += self._load_nodes(doc)
            written += self._load_contains(doc, target)
            written += self._load_process_edges(doc)
            written += self._load_table_lineage(doc)
            written += self._load_column_lineage(doc)
            written += self._load_dependencies(doc)
        logger.info("血缘装载完成，处理 {} 行", written)
        return {"written": written}

    @staticmethod
    def _normalize_target(target: Dict[str, Any] | None) -> Dict[str, Any] | None:
        if target is None:
            return None
        db_id = target.get("id")
        if db_id is None:
            db_id = target.get("database_id")
        if db_id is None or not str(db_id).strip():
            raise ValueError("目标知识库 ID 不能为空")
        return {
            "id": db_id,
            # 选择已有库时携带读取到的版本，旧图谱为 ""，明确新建为 None。
            "guarded": "_lineage_revision" in target,
            "expected_revision": target.get("_lineage_revision"),
            "revision": uuid4().hex,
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
                     target: Dict[str, Any] | None = None) -> int:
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
            MERGE (n:Layer {id: row.id})
            SET n.name = row.name, n.name_cn = row.name_cn, n.level = row.level
        """, layer_rows)
        rows = [{"id": n.id, "name": n.name, "name_cn": n.name_cn}
                for n in doc.domains]
        stats += self._unwind("""
            MERGE (n:Domain {id: row.id})
            SET n.name = row.name, n.name_cn = row.name_cn
        """, rows)
        if target is not None:
            # 按现有节点实际主键 MERGE，补齐另一套 ID 而不新建重复节点。
            rows = [{
                **target,
                "catalog": doc.metadata.catalog,
                "environment": doc.metadata.environment,
            }]
            merge_key = target["_merge_property"]
            stats += self._unwind(f"""
                MERGE (n:Database {{{merge_key}: row.id}})
                ON CREATE SET n.lineage_revision = CASE
                    WHEN row.expected_revision IS NULL THEN row.revision END
                ON MATCH SET n.lineage_revision = CASE
                    WHEN NOT row.guarded OR coalesce(n.lineage_revision, '') = row.expected_revision
                    THEN row.revision ELSE n.lineage_revision END
                SET n.id = coalesce(n.id, row.id),
                    n.database_id = coalesce(n.database_id, row.id),
                    n.name = row.name,
                    n.db_type = row.db_type, n.db_language = row.db_language,
                    n.catalog = row.catalog, n.environment = row.environment
            """, rows)
        else:
            rows = [{"id": n.id, "catalog": n.catalog, "environment": n.environment,
                     "name": n.name} for n in doc.databases]
            stats += self._unwind("""
                MERGE (n:Database {id: row.id})
                SET n.catalog = row.catalog, n.environment = row.environment,
                    n.name = row.name
            """, rows)
        return stats

    # ---------- 2. Table / Column / Process / SqlVersion ----------

    def _load_nodes(self, doc: LineageDocument) -> int:
        now = utc_now_iso()
        # SQL 解析得到的最小节点通常没有注释、类型或分区信息。不能用缺省值清空目录。
        trows = [{
            "id": t.id,
            "props": t.model_dump(exclude={"columns", "id"}, exclude_defaults=True, exclude_none=True),
            "updated_at": now,
        } for t in doc.tables]
        stats = self._unwind("""
            MERGE (n:Table {id: row.id})
            ON CREATE SET n.partition_keys = []
            SET n += row.props, n.updated_at = row.updated_at
        """, trows)

        crows: List[Dict[str, Any]] = []
        for t in doc.tables:
            for c in t.columns:
                crows.append({
                    "id": c.id,
                    "props": c.model_dump(exclude={"id"}, exclude_unset=True, exclude_none=True),
                })
        stats += self._unwind("""
            MERGE (n:Column {id: row.id})
            ON CREATE SET n.ordinal_position = 0, n.is_primary_key = false,
                          n.is_partition_key = false, n.is_nullable = true
            SET n += row.props
        """, crows)

        prows = [{
            "id": p.id, "name": p.name, "platform": p.platform,
            "project_id": p.project_id, "task_id": p.task_id,
            "engine": p.engine, "owner": p.owner,
        } for p in doc.processes]
        stats += self._unwind("""
            MERGE (n:Process {id: row.id})
            SET n.name = coalesce(row.name, n.name), n.platform = row.platform,
                n.project_id = row.project_id, n.task_id = row.task_id,
                n.engine = row.engine, n.owner = coalesce(row.owner, n.owner)
        """, prows)

        srows = [{
            "id": s.id, "process_id": s.process_id, "sql_hash": s.sql_hash,
            "sql_text": s.sql_text, "parser_version": s.parser_version,
            "parse_status": s.parse_status.value,
        } for s in doc.sql_versions]
        stats += self._unwind("""
            MERGE (n:SqlVersion {id: row.id})
            SET n.process_id = row.process_id, n.sql_hash = row.sql_hash,
                n.sql_text = coalesce(row.sql_text, n.sql_text),
                n.parser_version = row.parser_version,
                n.parse_status = row.parse_status
        """, srows)
        return stats

    # ---------- 3. 包含关系 ----------

    def _load_contains(self, doc: LineageDocument,
                       target: Dict[str, Any] | None = None) -> int:
        if target is None:
            # 旧行为：parser 产出的最小表节点按物理库补齐 Database。
            stats = self._unwind("""
                MERGE (d:Database {id: row.database_id})
                ON CREATE SET d.catalog = row.catalog, d.environment = row.environment,
                              d.name = row.database
            """, [{
                "database_id": f"database:{t.catalog}:{t.environment}:{t.database}",
                "catalog": t.catalog, "environment": t.environment,
                "database": t.database,
            } for t in doc.tables])
        else:
            stats = 0

        # UNKNOWN 占位只保留为属性，不与库中恰好同名的其他层或域建立关系。
        layers = {layer.id for layer in doc.layers}
        domains = {domain.id for domain in doc.domains}
        rows = [{
            "layer_id": t.layer_id or self._hive_layer_id(t), "table_id": t.id,
        } for t in doc.tables if t.layer_id in layers or (
            not t.layer_id and target and self._hive_layer_id(t)
        )]
        stats += self._unwind("""
            MATCH (l:Layer {id: row.layer_id}), (t:Table {id: row.table_id})
            MERGE (l)-[r:CONTAINS]->(t)
        """, rows)
        rows = [{"domain_id": t.domain_id, "table_id": t.id}
                for t in doc.tables if t.domain_id in domains]
        stats += self._unwind("""
            MATCH (d:Domain {id: row.domain_id}), (t:Table {id: row.table_id})
            MERGE (d)-[r:CONTAINS]->(t)
        """, rows)
        rows = [{
            "database_id": (
                target["id"] if target is not None
                else f"database:{t.catalog}:{t.environment}:{t.database}"
            ),
            "table_id": t.id,
        } for t in doc.tables]
        stats += self._unwind("""
            MATCH (d:Database), (t:Table {id: row.table_id})
            WHERE coalesce(d.database_id, d.id) = row.database_id
            MERGE (d)-[r:CONTAINS]->(t)
        """, rows)
        rows = [{"table_id": t.id, "column_id": c.id, "pos": c.ordinal_position}
                for t in doc.tables for c in t.columns]
        stats += self._unwind("""
            MATCH (t:Table {id: row.table_id}), (c:Column {id: row.column_id})
            MERGE (t)-[r:CONTAINS]->(c)
            SET r.ordinal_position = row.pos
        """, rows)
        return stats

    # ---------- 4. Process 读写关系 ----------

    def _load_process_edges(self, doc: LineageDocument) -> int:
        reads = set()
        writes = {}
        for e in doc.table_lineage:
            if e.process_id:
                reads.add((e.process_id, e.source_table_id))
                writes[(e.process_id, e.target_table_id)] = e.sql_version_id
        stats = self._unwind("""
            MATCH (p:Process {id: row.process_id}), (t:Table {id: row.table_id})
            MERGE (p)-[r:READS]->(t)
        """, [{"process_id": p, "table_id": t} for p, t in sorted(reads)])
        stats += self._unwind("""
            MATCH (p:Process {id: row.process_id}), (t:Table {id: row.table_id})
            MERGE (p)-[r:WRITES]->(t)
            SET r.sql_version_id = row.sql_version_id
        """, [{"process_id": p, "table_id": t, "sql_version_id": sv}
              for (p, t), sv in sorted(writes.items())])
        stats += self._unwind("""
            MATCH (p:Process {id: row.process_id}),
                  (s:SqlVersion {id: row.sql_version_id})
            MERGE (p)-[r:HAS_SQL_VERSION]->(s)
        """, [{"process_id": s.process_id, "sql_version_id": s.id}
              for s in doc.sql_versions])
        return stats

    # ---------- 5-7. 血缘与依赖 ----------

    def _load_table_lineage(self, doc: LineageDocument) -> int:
        rows = [{
            "id": e.id, "source": e.source_table_id,
            "target": e.target_table_id, "process_id": e.process_id,
            "sql_version_id": e.sql_version_id, "operation": e.operation,
            "confidence": e.confidence, "is_current": True,
            "lineage_source": "SQL_PARSE",
            "created_at": utc_now_iso(),
        } for e in doc.table_lineage]
        return self._unwind("""
            MATCH (s:Table {id: row.source}), (t:Table {id: row.target})
            MERGE (s)-[r:DERIVES_TO {id: row.id}]->(t)
            SET r.process_id = row.process_id,
                r.sql_version_id = row.sql_version_id,
                r.operation = row.operation, r.confidence = row.confidence,
                r.is_current = row.is_current,
                r.lineage_source = row.lineage_source,
                r.created_at = row.created_at
        """, rows)

    def _load_column_lineage(self, doc: LineageDocument) -> int:
        rows: List[Dict[str, Any]] = []
        for e in doc.column_lineage:
            # 多源字段拆成多条边，共用 lineage_group_id（§7.5）
            sources = e.source_column_ids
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

    def _load_dependencies(self, doc: LineageDocument) -> int:
        rows = [{
            "id": e.id, "source": e.source_column_id,
            "target": e.target_table_id, "dtype": e.dependency_type.value,
            "expression": e.expression, "process_id": e.process_id,
            "confidence": e.confidence, "is_current": True,
            "created_at": utc_now_iso(),
        } for e in doc.dependency_lineage]
        return self._unwind("""
            MATCH (s:Column {id: row.source}), (t:Table {id: row.target})
            MERGE (s)-[r:DEPENDS_ON {id: row.id}]->(t)
            SET r.dependency_type = row.dtype, r.expression = row.expression,
                r.process_id = row.process_id, r.confidence = row.confidence,
                r.is_current = row.is_current, r.created_at = row.created_at
        """, rows)

    # ==================== 批次工具 ====================

    def _unwind(self, cypher: str, rows: List[Dict[str, Any]]) -> int:
        """按输入行编号核对 MATCH 结果，避免漏写和重复命中互相抵消。"""
        if not rows:
            return 0
        query = (
            "UNWIND range(0, size($rows) - 1) AS idx WITH idx, $rows[idx] AS row "
            + cypher
            + " RETURN count(*) AS lineage_rows, count(DISTINCT idx) AS lineage_inputs"
        )
        for i in range(0, len(rows), _BATCH):
            self.client._execute_write(query, {"rows": rows[i:i + _BATCH]})
        return len(rows)
