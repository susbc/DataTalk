"""元数据服务数据模型。

所有元数据结果必须携带来源、更新时间与完整性标记，避免将图谱子集误认为真实数据库全集。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class MetadataSource(str, Enum):
    LIVE_DB = "live_db"          # 真实数据库连接反射
    NEO4J = "neo4j"              # Neo4j 知识图谱
    SQLITE_CACHE = "sqlite_cache"  # SQLite 本地元数据缓存
    RAG = "rag"                  # RAG 检索结果（仅补充，不用于精确统计）
    UNKNOWN = "unknown"


@dataclass
class SourceInfo:
    """来源标注。

    ``updated_at`` 是兼容 E2/E3 协议的观测时间（observed_at）别名，绝不表示
    源端 DDL 最后修改时间。后者由独立 Metadata Snapshot 的 source_updated_at
    表达；源端未提供时必须为 null。Neo4j 与 SQLite 的完整性也只描述各自来源。
    """

    source: MetadataSource
    updated_at: Optional[float] = None
    is_complete: bool = False  # 是否可视为该来源的全量数据
    note: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source.value,
            "updated_at": self.updated_at,
            "is_complete": self.is_complete,
            "note": self.note,
        }


@dataclass
class DatabaseInfo:
    database_id: str
    name: str
    db_type: Optional[str] = None
    description: Optional[str] = None
    source_info: SourceInfo = field(default_factory=lambda: SourceInfo(MetadataSource.UNKNOWN))
    properties: Dict[str, Any] = field(default_factory=dict)


@dataclass
class TableInfo:
    table_id: str
    name: str
    database_id: Optional[str] = None
    comment: Optional[str] = None
    data_grain: Optional[str] = None
    partition_keys: List[str] = field(default_factory=list)
    source_info: SourceInfo = field(default_factory=lambda: SourceInfo(MetadataSource.UNKNOWN))


@dataclass
class ColumnInfo:
    column_id: str
    name: str
    table_name: Optional[str] = None
    data_type: Optional[str] = None
    comment: Optional[str] = None
    is_primary_key: bool = False
    is_nullable: Optional[bool] = None
    is_partition_key: bool = False
    ordinal_position: Optional[int] = None
    source_info: SourceInfo = field(default_factory=lambda: SourceInfo(MetadataSource.UNKNOWN))


@dataclass
class TableSchema:
    table: TableInfo
    columns: List[ColumnInfo] = field(default_factory=list)
    source_info: SourceInfo = field(default_factory=lambda: SourceInfo(MetadataSource.UNKNOWN))


@dataclass
class RelationInfo:
    from_table: str
    to_table: str
    relationship_type: Optional[str] = None
    join_type: Optional[str] = None
    from_column: Optional[str] = None
    to_column: Optional[str] = None
    weight: Optional[float] = None
    extra_condition: Optional[str] = None
    source_info: SourceInfo = field(default_factory=lambda: SourceInfo(MetadataSource.UNKNOWN))


@dataclass
class LineageInfo:
    table_id: str
    direction: str  # upstream / downstream
    depth: int
    related_tables: List[TableInfo] = field(default_factory=list)
    source_info: SourceInfo = field(default_factory=lambda: SourceInfo(MetadataSource.UNKNOWN))


@dataclass
class ColumnLineageInfo:
    column_id: str
    upstream_columns: List[Dict[str, Any]] = field(default_factory=list)
    downstream_tables: List[Dict[str, Any]] = field(default_factory=list)
    source_info: SourceInfo = field(default_factory=lambda: SourceInfo(MetadataSource.UNKNOWN))


@dataclass
class GraphStats:
    databases: int = 0
    tables: int = 0
    columns: int = 0
    relationships: int = 0
    source_info: SourceInfo = field(default_factory=lambda: SourceInfo(MetadataSource.UNKNOWN))


@dataclass
class MetadataQueryResult:
    """统一元数据查询返回，强制携带来源与完整性说明。"""

    data: Any
    source_info: SourceInfo
    message: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        data = self.data
        if hasattr(data, "__dataclass_fields__"):
            data = _dataclass_to_dict(data)
        elif isinstance(data, list):
            data = [_dataclass_to_dict(item) if hasattr(item, "__dataclass_fields__") else item for item in data]
        return {
            "data": data,
            "source_info": self.source_info.to_dict(),
            "message": self.message,
        }


def _dataclass_to_dict(obj: Any) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in obj.__dict__.items():
        if hasattr(value, "__dataclass_fields__"):
            result[key] = _dataclass_to_dict(value)
        elif isinstance(value, list):
            result[key] = [
                _dataclass_to_dict(item) if hasattr(item, "__dataclass_fields__") else item
                for item in value
            ]
        elif isinstance(value, Enum):
            result[key] = value.value
        else:
            result[key] = value
    return result


def now_source(source: MetadataSource, *, is_complete: bool = False, note: Optional[str] = None) -> SourceInfo:
    """标记本次读取的观测时间，不推断或伪造源端最后更新时间。"""
    return SourceInfo(source=source, updated_at=time.time(), is_complete=is_complete, note=note)
