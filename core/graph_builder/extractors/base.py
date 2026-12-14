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
        """从 Schema 中推断基础关系"""
        relationships = []
        db_tables = {}

        for table in result.tables:
            if table.database not in db_tables:
                db_tables[table.database] = []
            db_tables[table.database].append(table)

        for table in result.tables:
            for col in table.columns:
                if not col.name.endswith("_id") or col.is_primary_key:
                    continue
                name = col.name[:-3].lower()
                targets = [
                    t for t in db_tables[table.database]
                    if t.database_id == table.database_id and t.name != table.name and name in t.name.lower()
                ]
                if len(targets) != 1:
                    continue
                target = targets[0]
                keys = [c.name for c in target.columns if c.is_primary_key]
                if not keys:
                    keys = [c.name for c in target.columns if c.name.lower() == "id"]
                if len(keys) != 1:
                    continue
                relationships.append(RelationshipIR(
                    from_database=table.database, from_database_id=table.database_id,
                    from_table=table.name, from_column=col.name,
                    to_database=target.database, to_database_id=target.database_id,
                    to_table=target.name, to_column=keys[0],
                    relationship_type="foreign_key", join_type="LEFT JOIN",
                ))
        return relationships
