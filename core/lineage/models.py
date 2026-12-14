"""血缘标准 JSON 数据模型（方案 §3/§4）。

- 节点用稳定 ID（catalog/environment/database/table 全限定），不用中文注释
  或字段顺序当 ID（§3.1）。
- 枚举集中定义（§4.3 字段生成关系、§4.3 控制依赖、§9.1 解析状态、
  §9.2 证据状态），pydantic 校验非法取值直接拒收。
- 每条血缘带证据属性：process_id / sql_version_id / confidence /
  verification_status / lineage_source（§3.3/§9.2）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


# ==================== 枚举（§4.3 / §9） ====================

class RelationType(str, Enum):
    """字段生成关系类型（§4.3）。"""

    DIRECT = "DIRECT"
    EXPRESSION = "EXPRESSION"
    AGGREGATION = "AGGREGATION"
    CONDITIONAL = "CONDITIONAL"
    WINDOW = "WINDOW"
    CONSTANT = "CONSTANT"
    CAST = "CAST"
    UDF = "UDF"
    UNKNOWN = "UNKNOWN"


class DependencyType(str, Enum):
    """控制依赖类型（§4.3）。"""

    JOIN_KEY = "JOIN_KEY"
    FILTER = "FILTER"
    HAVING = "HAVING"
    GROUP_BY = "GROUP_BY"
    WINDOW_PARTITION = "WINDOW_PARTITION"
    WINDOW_ORDER = "WINDOW_ORDER"
    PARTITION_FILTER = "PARTITION_FILTER"
    UNION_BRANCH = "UNION_BRANCH"


class ParseStatus(str, Enum):
    """SQL 解析状态（§9.1）。"""

    SUCCESS = "SUCCESS"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"


class VerificationStatus(str, Enum):
    """血缘人工验证状态（§9.2）。"""

    VERIFIED = "VERIFIED"
    PENDING = "PENDING"
    REJECTED = "REJECTED"


class LineageSource(str, Enum):
    """血缘来源（§9.2）：解析 / 目录 / 人工 / 推断，必须分开标记。"""

    SQL_PARSE = "SQL_PARSE"
    CATALOG = "CATALOG"
    MANUAL = "MANUAL"
    INFERENCE = "INFERENCE"


# ==================== 稳定 ID（§3.4） ====================

def table_id(catalog: str, environment: str, database: str, table: str) -> str:
    return f"table:{catalog}:{environment}:{database}.{table}"


def column_id(catalog: str, environment: str, database: str,
             table: str, column: str) -> str:
    return f"column:{catalog}:{environment}:{database}.{table}.{column}"


def process_id(platform: str, project_id: str, task_id: str) -> str:
    return f"process:{platform}:{project_id}:{task_id}"


def sql_version_id(proc_id: str, sql_hash: str) -> str:
    return f"sql:{proc_id}:{sql_hash}"


# ==================== 节点模型 ====================

class ParserInfo(BaseModel):
    name: str = "datatalk-lineage"
    version: str = "0.1.0"


class DocumentMetadata(BaseModel):
    schema_version: str = "1.0.0"
    catalog: str = "hive"
    environment: str = "prod"
    collected_at: Optional[datetime] = None
    parser: ParserInfo = Field(default_factory=ParserInfo)


class LayerNode(BaseModel):
    id: str
    name: str
    name_cn: Optional[str] = None
    level: int = 0


class DomainNode(BaseModel):
    id: str
    name: str
    name_cn: Optional[str] = None


class DatabaseNode(BaseModel):
    id: str
    catalog: str
    environment: str
    name: str


class ColumnNode(BaseModel):
    id: str
    name: str
    comment: Optional[str] = None
    data_type: Optional[str] = None
    ordinal_position: int = 0
    is_primary_key: bool = False
    is_partition_key: bool = False
    is_nullable: bool = True
    semantic_type: Optional[str] = None


class TableNode(BaseModel):
    id: str
    qualified_name: str
    catalog: str
    environment: str
    database: str
    name: str
    comment: Optional[str] = None
    layer_id: Optional[str] = None
    domain_id: Optional[str] = None
    table_type: Optional[str] = None
    storage_format: Optional[str] = None
    data_grain: Optional[str] = None
    partition_keys: List[str] = Field(default_factory=list)
    columns: List[ColumnNode] = Field(default_factory=list)


class ProcessNode(BaseModel):
    id: str
    name: Optional[str] = None
    platform: str = "unknown"
    project_id: str = "0"
    task_id: str = "0"
    engine: str = "HIVE"
    owner: Optional[str] = None


class SqlVersionNode(BaseModel):
    id: str
    process_id: str
    sql_hash: str
    sql_text: Optional[str] = None
    parser_version: str = "0.1.0"
    parse_status: ParseStatus = ParseStatus.SUCCESS


# ==================== 关系模型 ====================

class TableLineageEdge(BaseModel):
    id: str
    source_table_id: str
    target_table_id: str
    process_id: Optional[str] = None
    sql_version_id: Optional[str] = None
    operation: str = "INSERT_OVERWRITE"
    confidence: float = 1.0


class ColumnLineageEdge(BaseModel):
    """目标字段 N:M 源字段：一个目标字段的多源关系共用 lineage_group_id。"""

    id: str
    lineage_group_id: str
    source_column_ids: List[str]
    target_column_id: str
    relation_type: RelationType = RelationType.DIRECT
    expression: Optional[str] = None
    process_id: Optional[str] = None
    sql_version_id: Optional[str] = None
    confidence: float = 1.0
    verification_status: VerificationStatus = VerificationStatus.PENDING


class DependencyEdge(BaseModel):
    """JOIN/FILTER/GROUP/PARTITION 等控制依赖（字段→表，§3.3）。"""

    id: str
    source_column_id: str
    target_table_id: str
    dependency_type: DependencyType
    expression: Optional[str] = None
    process_id: Optional[str] = None
    confidence: float = 1.0


class ParseIssue(BaseModel):
    """未解析问题（§9.1）：明确标记，不允许猜测后伪装成事实。"""

    issue_code: str
    severity: Literal["ERROR", "WARNING", "INFO"] = "ERROR"
    statement_index: int = 0
    expression: Optional[str] = None
    message: str = ""
    suggestion: Optional[str] = None


# ==================== 文档根 ====================

class LineageDocument(BaseModel):
    """血缘标准 JSON 根对象（§4.1 顶层结构）。"""

    metadata: DocumentMetadata = Field(default_factory=DocumentMetadata)
    layers: List[LayerNode] = Field(default_factory=list)
    domains: List[DomainNode] = Field(default_factory=list)
    databases: List[DatabaseNode] = Field(default_factory=list)
    tables: List[TableNode] = Field(default_factory=list)
    processes: List[ProcessNode] = Field(default_factory=list)
    sql_versions: List[SqlVersionNode] = Field(default_factory=list)
    table_lineage: List[TableLineageEdge] = Field(default_factory=list)
    column_lineage: List[ColumnLineageEdge] = Field(default_factory=list)
    dependency_lineage: List[DependencyEdge] = Field(default_factory=list)
    parse_issues: List[ParseIssue] = Field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "LineageDocument":
        return cls.model_validate(data)

    def to_dict(self) -> Dict[str, Any]:
        # 导出的 SQL 血缘可能重新导入已有图谱，未提供的列属性不能补成显式的覆盖值。
        data = self.model_dump(mode="json", exclude={"tables": {"__all__": {"columns"}}})
        for row, table in zip(data["tables"], self.tables):
            row["columns"] = [c.model_dump(mode="json", exclude_unset=True) for c in table.columns]
        return data

    # ---------- 索引辅助 ----------

    def table_index(self) -> Dict[str, TableNode]:
        return {t.id: t for t in self.tables}

    def column_index(self) -> Dict[str, ColumnNode]:
        return {
            c.id: c
            for t in self.tables
            for c in t.columns
        }

    def process_index(self) -> Dict[str, ProcessNode]:
        return {p.id: p for p in self.processes}

    def sql_version_index(self) -> Dict[str, SqlVersionNode]:
        return {s.id: s for s in self.sql_versions}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
