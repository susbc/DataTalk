"""
离线文件抽取器
从 DDL 文件抽取元数据，支持 CREATE DATABASE 和 CREATE TABLE 语句
"""
import re
from pathlib import Path
from typing import Optional
from loguru import logger
from sqlparse import lexer, tokens

from .base import BaseExtractor, max_database_id
from ..models import SchemaExtractResult, DatabaseIR, TableIR, ColumnIR


class OfflineExtractor(BaseExtractor):
    """离线 DDL 抽取器"""

    DDL_TYPE_MAP = {
        "int": "INT", "integer": "INT", "bigint": "BIGINT",
        "varchar": "VARCHAR", "char": "CHAR", "text": "TEXT",
        "datetime": "DATETIME", "timestamp": "TIMESTAMP",
        "decimal": "DECIMAL", "float": "FLOAT", "double": "DOUBLE",
        "boolean": "BOOLEAN", "bool": "BOOLEAN",
        "json": "JSON", "blob": "BLOB", "binary": "BINARY",
        "date": "DATE", "time": "TIME", "year": "YEAR",
        "tinyint": "TINYINT", "smallint": "SMALLINT", "mediumint": "MEDIUMINT",
        "real": "REAL", "double precision": "DOUBLE", "numeric": "NUMERIC",
        "character": "CHAR", "nvarchar": "NVARCHAR", "nchar": "NCHAR",
        "clob": "CLOB", "longtext": "LONGTEXT", "mediumtext": "MEDIUMTEXT",
    }

    def __init__(self, ddl_path: Optional[str] = None, database_name: str = "default",
                 db_type: str = "mysql", neo4j_client=None, **kwargs):
        super().__init__(**kwargs)
        self.ddl_path = ddl_path
        self.database_name = database_name
        self.db_type = db_type
        self.neo4j_client = neo4j_client
        self._db_id_counter = max_database_id(neo4j_client)
        # 当前 USE 上下文数据库（按 DDL 语句出现顺序切换）
        self._current_db_name: Optional[str] = None

    def _ensure_database(self, result: SchemaExtractResult, name: str) -> DatabaseIR:
        """按名称查找或创建数据库节点，返回对应 DatabaseIR。"""
        db = next((d for d in result.databases if d.name == name), None)
        if db is None:
            db_id = self._get_next_db_id()
            db = DatabaseIR(
                id=db_id,
                database_id=db_id,  # 同时设置 database_id
                name=name,
                db_type=self.db_type,
                db_language="SQL"
            )
            result.databases.append(db)
        return db

    def _get_next_db_id(self) -> int:
        """获取下一个数据库 ID（自增）"""
        self._db_id_counter += 1
        return self._db_id_counter

    def extract(self) -> SchemaExtractResult:
        result = SchemaExtractResult()
        result.metadata["source_type"] = "offline"
        result.metadata["db_type"] = self.db_type

        # 两次解析共用同一份语句，避免文件变动或上一次 USE 改变表归属。
        self._current_db_name = None
        statements = []
        if self.ddl_path and Path(self.ddl_path).is_file():
            statements = self._split_sql_statements(Path(self.ddl_path).read_text(encoding="utf-8-sig"))
            self._parse_create_database(statements, result)

        # 如果没有解析到数据库，则使用默认配置
        if not result.databases:
            db_id = self._get_next_db_id()
            db = DatabaseIR(
                id=db_id,
                database_id=db_id,  # 同时设置 database_id
                name=self.database_name,
                db_type=self.db_type,
                db_language="SQL"
            )
            result.databases.append(db)
            result.metadata["default_database"] = True

        # 解析 DDL 文件中的 CREATE TABLE 语句
        self._parse_ddl(statements, result)

        # 为所有表设置数据库 ID
        for table in result.tables:
            db = next((d for d in result.databases if d.name == table.database), None)
            if db:
                table.database_id = db.id

        relationships = self._infer_relationships_from_schema(result)
        result.relationships = relationships

        logger.info(f"抽取完成 - 数据库：{len(result.databases)}, 表：{len(result.tables)}, 关系：{len(result.relationships)}")
        return result

    def _parse_create_database(self, statements: list[str], result: SchemaExtractResult):
        # 匹配 CREATE DATABASE 语句
        db_pattern = r'CREATE\s+(?:DATABASE|SCHEMA)\s+(?:IF\s+NOT\s+EXISTS\s+)?[`"]?(\w+)[`"]?\s*(?:DEFAULT\s+)?(?:CHARACTER\s+SET\s+\w+)?(?:COLLATE\s+\w+)?\s*(?:COMMENT\s+[\'"](.+?)[\'"])?\s*;'

        for create_stmt in statements:
            match = re.fullmatch(db_pattern, create_stmt, re.IGNORECASE | re.DOTALL)
            if not match:
                continue
            db_name, db_comment = match.groups()

            # 提取数据库类型（从 CHARACTER SET 或其他线索）
            detected_type = self.db_type
            if create_stmt:
                if 'CHARACTER SET utf8' in create_stmt or 'CHARSET=utf8' in create_stmt:
                    detected_type = "mysql"
                elif 'ENCODING' in create_stmt.upper():
                    detected_type = "postgresql"

            db_id = self._get_next_db_id()
            db = DatabaseIR(
                id=db_id,
                database_id=db_id,  # 同时设置 database_id
                name=db_name,
                description=db_comment,
                db_type=detected_type,
                db_language="SQL",
                create_statement=create_stmt
            )
            result.databases.append(db)

    def _parse_ddl(self, statements: list[str], result: SchemaExtractResult):
        for stmt in statements:
            if re.match(r'USE\s', stmt, re.IGNORECASE):
                match = re.fullmatch(r'USE\s+[`"]?(\w+)[`"]?\s*;', stmt, re.IGNORECASE)
                if not match:
                    raise ValueError("无法确定 USE 指定的数据库，请核对 DDL")
                self._current_db_name = match.group(1)
                self._ensure_database(result, self._current_db_name)
            elif re.match(r'CREATE\s+TABLE\b', stmt, re.IGNORECASE):
                table = self._parse_create_table(stmt, result)
                if table:
                    result.tables.append(table)

    @staticmethod
    def _split_sql_statements(content: str) -> list[str]:
        """只切分字符串外的分号，保留注释字面量中的标点。"""
        statements, parts = [], []
        for kind, value in lexer.tokenize(content):
            if kind in tokens.Comment:
                parts.append(" ")
            elif kind in tokens.Punctuation and value == ";":
                if stmt := "".join(parts).strip():
                    statements.append(stmt + ";")
                parts.clear()
            else:
                parts.append(value)
        if stmt := "".join(parts).strip():
            statements.append(stmt + ";")
        return statements

    def _parse_create_table(self, stmt: str, result: SchemaExtractResult) -> Optional[TableIR]:
        """解析 CREATE TABLE 语句（支持 `db.table` 限定名与 USE 上下文）"""
        # 匹配可选的数据库前缀、表名和列定义
        match = re.search(
            r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:[`"]?(\w+)[`"]?\.)?[`"]?(\w+)[`"]?\s*\((.*)\)\s*(?:ENGINE\s*=\s*\w+)?\s*(?:DEFAULT\s+CHARSET\s*=\s*\w+)?\s*(?:COLLATE\s*=\s*\w+)?\s*(?:COMMENT\s*=\s*[\'"](.+?)[\'"])?\s*;',
            stmt, re.IGNORECASE | re.DOTALL
        )

        if not match:
            # 尝试简化匹配
            simple_match = re.search(
                r'CREATE\s+TABLE\s+(?:[`"]?(\w+)[`"]?\.)?[`"]?(\w+)[`"]?\s*\((.*)\)',
                stmt, re.IGNORECASE | re.DOTALL
            )
            if not simple_match:
                return None
            db_prefix = simple_match.group(1)
            table_name = simple_match.group(2)
            columns_part = simple_match.group(3)
            table_comment = None
        else:
            db_prefix = match.group(1)
            table_name = match.group(2)
            columns_part = match.group(3)
            table_comment = match.group(4) if match.group(4) else None

        # 确定所属数据库：限定名前缀 > USE 上下文 > 唯一数据库
        if db_prefix:
            database = db_prefix
            self._ensure_database(result, database)
        elif self._current_db_name:
            database = self._current_db_name
        elif len(result.databases) == 1:
            database = result.databases[0].name
        elif result.databases:
            raise ValueError("多个数据库中存在未限定的表，请使用 USE 或库名限定表名")
        else:
            database = self.database_name

        db = self._ensure_database(result, database)
        database_id = db.id

        table = TableIR(
            name=table_name,
            database=database,
            database_id=database_id,
            description=table_comment,
            create_statement=stmt.strip()
        )

        # 解析字段
        col_defs = self._split_columns(columns_part)
        for col_def in col_defs:
            col_def = col_def.strip()
            if not col_def:
                continue
            # 跳过约束定义
            upper_def = col_def.upper()
            if upper_def.startswith(('PRIMARY KEY', 'FOREIGN KEY', 'CONSTRAINT', 'INDEX', 'KEY', 'UNIQUE', 'CHECK', 'FULLTEXT')):
                # 处理 PRIMARY KEY
                if 'PRIMARY KEY' in upper_def:
                    pk_match = re.search(r'PRIMARY\s+KEY\s*\(([^)]+)\)', col_def, re.IGNORECASE)
                    if pk_match:
                        pk_cols = [c.strip().strip('`"') for c in pk_match.group(1).split(',')]
                        for col in table.columns:
                            if col.name in pk_cols:
                                col.is_primary_key = True
                continue

            column = self._parse_column(col_def)
            if column:
                table.columns.append(column)

        logger.debug("已解析表，字段数 {}", len(table.columns))
        return table

    def _split_columns(self, columns_part: str) -> list:
        """分割字段定义（处理嵌套括号）"""
        columns = []
        current = ""
        paren_count = 0

        for char in columns_part:
            if char == '(':
                paren_count += 1
                current += char
            elif char == ')':
                paren_count -= 1
                current += char
            elif char == ',' and paren_count == 0:
                if current.strip():
                    columns.append(current.strip())
                current = ""
            else:
                current += char

        if current.strip():
            columns.append(current.strip())

        return columns

    def _parse_column(self, col_def: str) -> Optional[ColumnIR]:
        """解析单个字段定义"""
        parts = col_def.split()
        if len(parts) < 2:
            return None

        col_name = parts[0].strip('`"')

        # 解析数据类型（可能包含长度和精度）
        data_type_part = parts[1]
        # 检查是否有括号（如 VARCHAR(100), DECIMAL(18,2)）
        if '(' in data_type_part:
            # 找到完整的类型定义
            paren_end = data_type_part.find(')')
            if paren_end == -1:
                # 括号在后续部分
                type_parts = [data_type_part]
                for p in parts[2:]:
                    type_parts.append(p)
                    if ')' in p:
                        break
                data_type_raw = ' '.join(type_parts).upper()
            else:
                data_type_raw = data_type_part.upper()
        else:
            data_type_raw = data_type_part.upper()

        # 规范化数据类型
        base_type = re.sub(r'\([^)]*\)', '', data_type_raw).upper().strip()
        normalized_type = self.DDL_TYPE_MAP.get(base_type.lower(), base_type)

        # 检查约束：显式 NOT NULL 或主键均为不可空；显式 NULL / DEFAULT NULL 仍为可空
        is_pk = 'PRIMARY KEY' in col_def.upper()
        is_nullable = (
            re.search(r'\bNOT\s+NULL\b', col_def, re.IGNORECASE) is None
            and not is_pk
        )

        # 检查默认值
        default_match = re.search(r'DEFAULT\s+([\'"]?\w+[\'"]?|\d+|NULL|CURRENT_TIMESTAMP(?:\(\d+\))?|\([^)]+\))', col_def, re.IGNORECASE)
        default_value = default_match.group(1) if default_match else None

        # 提取注释
        comment_match = re.search(r'COMMENT\s+[\'"](.+?)[\'"]', col_def, re.IGNORECASE)
        comment = comment_match.group(1) if comment_match else None

        return ColumnIR(
            name=col_name,
            data_type=normalized_type,
            description=comment,
            is_primary_key=is_pk,
            is_nullable=is_nullable,
            default_value=default_value
        )
