"""
活体数据库抽取器
"""
from pathlib import Path
from typing import Optional

from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import make_url
from loguru import logger

from core.sqlite_tables import SQLITE_APP_TABLES

from .base import BaseExtractor
from ..models import SchemaExtractResult, DatabaseIR, TableIR, ColumnIR, RelationshipIR


class LiveDBExtractor(BaseExtractor):
    """活体数据库抽取器（SQLite-only；其他方言走离线 DDL/JSON 通道）"""

    def __init__(self, db_uri: str, db_type: str = "sqlite", schema: Optional[str] = None, **kwargs):
        super().__init__(**kwargs)
        self.db_uri = db_uri
        self.db_type = db_type
        self.schema = schema
        self.engine = None

    def connect(self) -> bool:
        try:
            self.engine = create_engine(self.db_uri, pool_pre_ping=True)
            logger.info(f"成功连接到 {self.db_type} 数据库")
            return True
        except Exception as e:
            if self.engine is not None:
                self.engine.dispose()
                self.engine = None
            logger.error("数据库连接失败 ({})", type(e).__name__)
            return False

    def close(self):
        if self.engine:
            self.engine.dispose()
            self.engine = None

    def extract(self) -> SchemaExtractResult:
        if self.db_type != "sqlite":
            raise ValueError(f"活体数据库抽取暂不支持 {self.db_type}，当前仅支持 sqlite")

        self._ensure_sqlite_file_exists()

        if not self.engine and not self.connect():
            raise ConnectionError(f"无法连接到 {self.db_type} 数据库")

        result = SchemaExtractResult()
        result.metadata["source_type"] = "live_db"
        result.metadata["db_type"] = self.db_type

        # SQLite 单文件库的 schema 恒为 main（与 SQLiteClient.database 一致）。
        db = DatabaseIR(name=self.schema or "main", db_type=self.db_type)
        result.databases.append(db)

        self._extract_sqlite(result)
        return result

    def _ensure_sqlite_file_exists(self):
        """文件型 SQLite URI 必须指向已存在的库文件。

        抽取是只读操作：缺文件时直接报错，避免连接时静默创建空库文件。
        :memory: 与 file: URI（如 file::memory:?uri=true）不做文件检查。
        """
        database = make_url(self.db_uri).database
        if not database or database == ":memory:" or database.startswith("file:"):
            return
        if not Path(database).is_file():
            raise FileNotFoundError(f"SQLite 数据库文件不存在：{database}")

    def _extract_sqlite(self, result: SchemaExtractResult):
        """SQLite 活体抽取：SQLAlchemy inspect 原生反射（sqlite_master/PRAGMA）。

        仅抽取业务表（排除应用表，大小写归一）；SQLite 无表/列注释来源，
        description 留空。主键列强制 NOT NULL：INTEGER PRIMARY KEY 是 rowid 别名，
        PRAGMA notnull 可能为 0，但语义上不可空（与 MySQL IS_NULLABLE 对齐）。
        关系：优先采用声明的外键，其余沿用与 MySQL 一致的命名启发式推断。
        """
        inspector = inspect(self.engine)
        db_name = result.databases[0].name

        table_names = [n for n in inspector.get_table_names() if n.lower() not in SQLITE_APP_TABLES]
        for table_name in table_names:
            pk_cols = set(inspector.get_pk_constraint(table_name).get("constrained_columns") or [])
            table = TableIR(name=table_name, database=db_name)
            for col in inspector.get_columns(table_name):
                is_pk = col["name"] in pk_cols
                table.columns.append(ColumnIR(
                    name=col["name"],
                    data_type=str(col["type"]).split("(")[0].strip().upper(),
                    is_nullable=False if is_pk else bool(col.get("nullable", True)),
                    is_primary_key=is_pk,
                ))
            result.tables.append(table)

        fk_relationships, fk_columns = self._sqlite_fk_relationships(inspector, result)
        inferred = self._infer_relationships_from_schema(result)
        # 声明外键是其源列的权威关系；启发式只补充没有声明外键的列
        result.relationships = fk_relationships + [
            r for r in inferred if (r.from_table, r.from_column) not in fk_columns
        ]

    def _sqlite_fk_relationships(self, inspector, result: SchemaExtractResult):
        """声明外键 → RelationshipIR；仅保留指向已抽取业务表的外键（排除应用表/自环）。"""
        db_name = result.databases[0].name
        extracted = {t.name.lower(): t for t in result.tables}
        relationships, reserved = [], set()
        for table in result.tables:
            for fk in inspector.get_foreign_keys(table.name):
                constrained = fk.get("constrained_columns") or []
                reserved.update((table.name, name) for name in constrained)
                referred = fk.get("referred_table")
                if not referred or referred.lower() == table.name.lower():
                    continue
                target = extracted.get(referred.lower())
                if target is None:  # 指向应用表或未抽取的表
                    continue
                # SQLite 允许省略被引用列（默认指向对方主键）
                referred_cols = fk.get("referred_columns") or [
                    c.name for c in target.columns if c.is_primary_key
                ]
                if len(constrained) == len(referred_cols) == 1:
                    from_col, to_col = constrained[0], referred_cols[0]
                    relationships.append(RelationshipIR(
                        from_database=db_name,
                        from_table=table.name,
                        from_column=from_col,
                        to_database=db_name,
                        to_table=target.name,
                        to_column=to_col,
                        relationship_type="foreign_key",
                        join_type="LEFT JOIN",
                    ))
        return relationships, reserved
