"""
离线 JSON 抽取器
从 JSON 文件抽取元数据
"""
import json
from pathlib import Path
from typing import Dict, List, Optional
from loguru import logger

from core.knowledge.backup import FORMAT as BACKUP_FORMAT, parse_json

from .base import BaseExtractor, max_database_id
from ..models import (
    SchemaExtractResult, DatabaseIR, TableIR, ColumnIR,
    RelationshipIR, BusinessConceptIR
)


class OfflineJSONExtractor(BaseExtractor):
    """离线 JSON 抽取器"""

    def __init__(self, json_path: Optional[str] = None, neo4j_client=None, **kwargs):
        super().__init__(**kwargs)
        self.json_path = json_path
        self.neo4j_client = neo4j_client
        self._db_id_counter = 0

    def _load_max_database_id(self) -> int:
        """从 Neo4j 读取当前最大的 database_id，避免自动分配的 ID 与已有图谱冲突。"""
        return max_database_id(self.neo4j_client)

    def _get_next_db_id(self) -> int:
        """获取下一个数据库 ID（自增，且始终大于已见 ID）。"""
        self._db_id_counter += 1
        return self._db_id_counter

    def extract(self) -> SchemaExtractResult:
        result = SchemaExtractResult()
        result.metadata["source_type"] = "offline_json"

        if not self.json_path:
            logger.error("JSON 文件路径未指定")
            return result

        path = Path(self.json_path)
        if not path.exists():
            logger.error("JSON 文件不存在")
            return result

        try:
            content = path.read_text(encoding="utf-8-sig")
            data = parse_json(content)
        except json.JSONDecodeError as e:
            logger.error("JSON 解析失败，行 {}，列 {}", e.lineno, e.colno)
            return result

        if not isinstance(data, dict) or not isinstance(data.get("metadata", {}), dict):
            raise ValueError("旧版元数据 JSON 顶层和 metadata 必须是对象")
        metadata = data.get("metadata", {})
        # 导出文件可能同时包含旧版兼容数组，不能用不完整的副本替代权威节点与关系。
        if data.get("format") == BACKUP_FORMAT:
            raise ValueError("请在知识库管理中恢复完整图谱备份")
        if "nodes" in data or "edges" in data or (
            data.get("format") == "text2sql_knowledge_graph" and str(data.get("version")).split(".")[0] == "2"
        ):
            raise ValueError("请在知识库管理中导入 V2 图谱 JSON")
        if "schema_version" in metadata or any(
            key in data for key in ("table_lineage", "column_lineage", "dependency_lineage",
                                    "sql_versions", "parse_issues")
        ):
            raise ValueError("请在知识图谱构建中选择目标知识库后导入标准血缘 JSON")
        # 构建流水线依据来源选择目标绑定策略，上传文件无权指定来源。
        result.metadata.update({key: value for key, value in metadata.items() if key != "source_type"})

        # 解析数据库，保留 JSON 中的 database_id/id，支持多数据库。
        # 未显式指定 ID 时从 Neo4j 现有最大 ID 续号，防止撞库归并。
        database_id_by_name: Dict[str, int | str] = {}
        database_name_by_id: Dict[int | str, str] = {}
        databases = data.get("databases", [])
        # 先预留显式 ID，避免前面自动分配的库与后面已声明的库重名或合并。
        declared_ids = []
        for db_data in databases:
            db_id = db_data.get("database_id")
            if db_id is None:
                db_id = db_data.get("id")
            if db_id is not None:
                if type(db_id) not in (int, str) or not str(db_id).strip():
                    raise ValueError("数据库 ID 无效")
                if isinstance(db_id, int) or db_id.isdecimal():
                    self._db_id_counter = max(self._db_id_counter, int(db_id))
            declared_ids.append(db_id)
        if not databases or None in declared_ids:
            self._db_id_counter = max(self._db_id_counter, self._load_max_database_id())
        for db_data, db_id in zip(databases, declared_ids):
            if db_id is None:
                db_id = self._get_next_db_id()
            db_name = db_data.get("name", f"database_{db_id}")
            if db_id in database_name_by_id or db_name in database_id_by_name:
                raise ValueError("数据库 ID 或名称重复，请核对 JSON 中的数据库定义")
            db = DatabaseIR(
                id=db_id,
                database_id=db_id,
                name=db_name,
                description=db_data.get("description"),
                db_type=db_data.get("db_type", "mysql"),
                db_language=db_data.get("db_language", "SQL"),
                create_statement=db_data.get("create_statement"),
                properties=db_data.get("properties", {})
            )
            result.databases.append(db)
            database_id_by_name[db_name] = db_id
            database_name_by_id[db_id] = db_name

        # 如果没有数据库定义，创建默认数据库（ID 从 Neo4j 现有最大 ID 续号）
        if not result.databases:
            default_id = self._get_next_db_id()
            default_db = DatabaseIR(
                id=default_id,
                database_id=default_id,
                name="default",
                db_type="mysql",
                db_language="SQL"
            )
            result.databases.append(default_db)
            database_id_by_name["default"] = default_id
            database_name_by_id[default_id] = "default"

        # 解析表
        for table_data in data.get("tables", []):
            table = self._parse_table(table_data, database_id_by_name, database_name_by_id)
            result.tables.append(table)

        # 解析关系
        tables_by_name: Dict[str, List[TableIR]] = {}
        for table in result.tables:
            tables_by_name.setdefault(table.name, []).append(table)
        for rel_data in data.get("relationships", []):
            rel = self._parse_relationship(
                rel_data, tables_by_name
            )
            result.relationships.append(rel)

        # 解析业务概念
        for concept_data in data.get("concepts", []):
            concept = self._parse_concept(concept_data)
            result.concepts.append(concept)

        logger.info(
            f"JSON 抽取完成 - 数据库：{len(result.databases)}, "
            f"表：{len(result.tables)}, 关系：{len(result.relationships)}, "
            f"概念：{len(result.concepts)}"
        )
        return result

    def _parse_table(self, table_data: dict,
                     database_id_by_name: Dict[str, int | str],
                     database_name_by_id: Dict[int | str, str]) -> TableIR:
        """解析表数据"""
        database_id = table_data.get("database_id")
        database_name = table_data.get("database") or table_data.get("database_name")
        if database_id is None and database_name is None and len(database_name_by_id) == 1:
            database_id = next(iter(database_name_by_id))
        if database_id is None:
            database_id = database_id_by_name.get(database_name)
        if type(database_id) not in (int, str) or database_id not in database_name_by_id:
            raise ValueError("无法确认表的所属数据库，请提供已声明的数据库名称或 ID")
        if database_name is not None and database_name != database_name_by_id[database_id]:
            raise ValueError("表的数据库名称与 ID 不一致")
        database_name = database_name_by_id[database_id]

        columns = []
        for col_data in table_data.get("columns", []):
            col = ColumnIR(
                name=col_data.get("name"),
                name_cn=col_data.get("name_cn"),
                data_type=col_data.get("data_type") or col_data.get("type") or "VARCHAR",
                description=col_data.get("description"),
                is_primary_key=col_data.get("is_primary_key", False),
                is_nullable=col_data.get("is_nullable", True),
                is_partition=col_data.get("is_partition", False),
                default_value=col_data.get("default_value"),
                properties=col_data.get("properties", {})
            )
            columns.append(col)

        return TableIR(
            name=table_data.get("name"),
            name_cn=table_data.get("name_cn"),
            database=database_name,
            database_id=database_id,
            description=table_data.get("description"),
            columns=columns,
            is_view=table_data.get("is_view", False),
            create_statement=table_data.get("create_statement"),
            properties=table_data.get("properties", {})
        )

    @staticmethod
    def _resolve_relationship_database(
        table_name: str,
        database_name: Optional[str],
        database_id: Optional[int | str],
        tables_by_name: Dict[str, List[TableIR]],
    ) -> tuple[str, Optional[int | str]]:
        """补全关系端点的数据库信息，避免多数据库导入后关系无法匹配表。"""
        matches = [
            table for table in tables_by_name.get(table_name, [])
            if (database_name is None or table.database == database_name)
            and (database_id is None or (type(database_id) in (int, str) and table.database_id == database_id))
        ]
        if len(matches) != 1:
            raise ValueError("无法唯一确认关系端点，请核对表名和所属数据库")
        return matches[0].database, matches[0].database_id

    def _parse_relationship(
        self,
        rel_data: dict,
        tables_by_name: Dict[str, List[TableIR]],
    ) -> RelationshipIR:
        """解析关系数据"""
        from_database, from_database_id = self._resolve_relationship_database(
            rel_data.get("from_table"),
            rel_data.get("from_database"),
            rel_data.get("from_database_id"),
            tables_by_name,
        )
        to_database, to_database_id = self._resolve_relationship_database(
            rel_data.get("to_table"),
            rel_data.get("to_database"),
            rel_data.get("to_database_id"),
            tables_by_name,
        )
        return RelationshipIR(
            from_database=from_database,
            from_database_id=from_database_id,
            from_table=rel_data.get("from_table"),
            from_column=rel_data.get("from_column"),
            to_database=to_database,
            to_database_id=to_database_id,
            to_table=rel_data.get("to_table"),
            to_column=rel_data.get("to_column"),
            relationship_type=rel_data.get("relationship_type", "foreign_key"),
            join_type=rel_data.get("join_type", "LEFT JOIN"),
            extra_condition=rel_data.get("extra_condition"),
            join_sql=rel_data.get("join_sql"),
            weight=rel_data.get("weight", 1.0),
            occurrence_count=rel_data.get("occurrence_count", 1),
            source=rel_data.get("source", "manual"),
            properties=rel_data.get("properties", {})
        )

    def _parse_concept(self, concept_data: dict) -> BusinessConceptIR:
        """解析业务概念数据"""
        return BusinessConceptIR(
            name=concept_data.get("name"),
            description=concept_data.get("description"),
            mapped_tables=concept_data.get("mapped_tables") or concept_data.get("related_tables", []),
            tags=concept_data.get("tags", []),
            properties=concept_data.get("properties", {})
        )
