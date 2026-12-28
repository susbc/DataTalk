"""
Extractor 基类
"""
from abc import ABC, abstractmethod
from typing import List
from loguru import logger

from ..models import SchemaExtractResult, RelationshipIR


def max_database_id(client) -> int:
    """在线分配编号必须先读取当前上限，兼容旧版 id 和非数字库标识。"""
    if not client or not getattr(client, "driver", None):
        return 0
    try:
        row, = client.execute_query(
            "MATCH (d:Database) RETURN coalesce(max(toIntegerOrNull(coalesce(d.database_id, d.id))), 0) AS max_id",
            raise_on_error=True,
        )
        return int(row["max_id"])
    except Exception:
        raise ValueError("无法核对现有数据库 ID，请检查连接后重试") from None


class BaseExtractor(ABC):
    """数据抽取器抽象基类"""

    def __init__(self, **kwargs):
        self.config = kwargs
        logger.info(f"{self.__class__.__name__} 初始化完成")

    @abstractmethod
    def extract(self) -> SchemaExtractResult:
        """执行数据抽取"""
        pass

    @staticmethod
    def _infer_relationships_from_schema(result: SchemaExtractResult) -> List[RelationshipIR]:
        """自动发布只接受单一主键及精确表名或常见复数。宽松匹配交给人工审核。"""
        from core.knowledge.join_discovery import compatible_types

        relationships = []
        db_tables = {}

        for table in result.tables:
            if table.database not in db_tables:
                db_tables[table.database] = []
            db_tables[table.database].append(table)

        for table in result.tables:
            for col in table.columns:
                if not col.name.lower().endswith("_id") or col.is_primary_key or col.is_partition:
                    continue
                name = col.name[:-3].lower()
                if not name:
                    continue
                names = {name, name + "s"}
                if name.endswith("y"):
                    names.add(name[:-1] + "ies")
                targets = [
                    t for t in db_tables[table.database]
                    if t.database_id == table.database_id and t.name != table.name and t.name.lower() in names
                ]
                if len(targets) != 1:
                    continue
                target = targets[0]
                keys = [c for c in target.columns if c.is_primary_key]
                if len(keys) != 1 or keys[0].is_partition:
                    continue
                # SQLite 原生反射支持动态类型。仅在同名整数主键对应 TEXT 时保留旧版提示。
                sqlite_affinity = (
                    result.metadata.get("source_type") == "live_db" and result.metadata.get("db_type") == "sqlite"
                    and col.name == keys[0].name and col.data_type == "TEXT" and keys[0].data_type == "INTEGER"
                )
                if not sqlite_affinity and not compatible_types(col.data_type, keys[0].data_type):
                    continue
                relationships.append(RelationshipIR(
                    from_database=table.database, from_database_id=table.database_id,
                    from_table=table.name, from_column=col.name,
                    to_database=target.database, to_database_id=target.database_id,
                    to_table=target.name, to_column=keys[0].name,
                    relationship_type="foreign_key", join_type="LEFT JOIN",
                ))
        return relationships
