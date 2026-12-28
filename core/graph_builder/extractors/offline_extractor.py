"""从离线 DDL 抽取数据库、表和字段，不执行上传文件中的 SQL。"""
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

from loguru import logger
from sqlglot import Dialect, ErrorLevel, TokenType, exp
from sqlglot.errors import SqlglotError
from sqlparse import lexer, tokens

from core.sql.validator import _parse_dialect

from .base import BaseExtractor, max_database_id
from .ddl_changes import DDLChanges, _DDLProblem, _DESTRUCTIVE, _UNSUPPORTED, normalize_alter
from ..models import SchemaExtractResult, DatabaseIR, TableIR, ColumnIR


@dataclass
class DDLDiagnostic:
    number: int
    line: int
    status: Literal["success", "skipped", "failed"] = "success"
    statement: str = ""
    target: str = ""
    detail: str = ""

    def fail(self, exc: Exception) -> None:
        self.status = "failed"
        self.detail = str(exc) if isinstance(exc, _DDLProblem) else "DDL 无法完整解析，请核对数据库类型和语法"


@dataclass
class DDLPreview:
    result: SchemaExtractResult
    diagnostics: list[DDLDiagnostic]

    @property
    def errors(self) -> list[DDLDiagnostic]:
        return [d for d in self.diagnostics if d.status == "failed"]

    def require_valid(self) -> SchemaExtractResult:
        if errors := self.errors:
            first = errors[0]
            raise ValueError(f"第 {first.number} 条（第 {first.line} 行）{first.detail}，共 {len(errors)} 条失败")
        return self.result


class OfflineExtractor(BaseExtractor):
    """离线 DDL 抽取器"""

    def __init__(self, ddl_path: Optional[str] = None, database_name: str = "default",
                 db_type: str = "mysql", neo4j_client=None, **kwargs):
        super().__init__(**kwargs)
        self.ddl_path = ddl_path
        self.database_name = database_name
        self.db_type = db_type
        self.neo4j_client = neo4j_client
        self._db_id_counter = max_database_id(neo4j_client)
        self._dialect = Dialect.get_or_raise(_parse_dialect(db_type))

    def _ensure_database(self, result: SchemaExtractResult, name: str) -> DatabaseIR:
        """按名称查找或创建数据库节点，返回对应 DatabaseIR。"""
        db = next((d for d in result.databases if d.name == name), None)
        if db is None:
            db_id = self._get_next_db_id()
            db = DatabaseIR(
                id=db_id,
                database_id=db_id,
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
        content = ""
        if self.ddl_path and Path(self.ddl_path).is_file():
            content = Path(self.ddl_path).read_text(encoding="utf-8-sig")
        return self.preview(content).require_valid()

    def preview(self, content: str) -> DDLPreview:
        """逐条诊断，为预览保留可解析的表。出错的预览绝不能作为写入结果。"""
        result = SchemaExtractResult(metadata={"source_type": "offline", "db_type": self.db_type})
        preview = DDLPreview(result, [])
        # 先收集所有库声明，保证后面的声明也能使无前缀、无 USE 的表产生歧义。
        pending = []
        declared = set()
        changes = DDLChanges(self)
        statements = self._split_sql_statements(content.removeprefix("\ufeff"))
        for number, (line, sql) in enumerate(statements, 1):
            row = DDLDiagnostic(number, line)
            preview.diagnostics.append(row)
            try:
                statement = self._parse_statement(sql, row)
                if statement is None:
                    row.status = "skipped"
                    row.detail = "仅处理建库、选库、建表及受支持的表结构和说明变更"
                    continue
                if isinstance(statement, exp.Create):
                    row.statement = f"CREATE {statement.kind}"
                if isinstance(statement, exp.Create) and statement.kind in ("DATABASE", "SCHEMA"):
                    name = self._database_name(statement, changes)
                    if name in declared:
                        raise _DDLProblem("重复声明数据库")
                    declared.add(name)
                    db_id = self._get_next_db_id()
                    result.databases.append(DatabaseIR(
                        id=db_id, database_id=db_id, name=name, db_type=self.db_type,
                        db_language="SQL", create_statement=sql, description=self._comment(statement),
                    ))
                    row.target = name
                else:
                    pending.append((row, sql, statement))
            except Exception as exc:
                row.fail(exc)
                if row.statement == "USE":
                    pending.append((row, sql, None))

        fallback = None
        if not result.databases:
            fallback = self._ensure_database(result, self.database_name)

        current_database = None
        references = []
        for row, sql, statement in pending:
            try:
                if statement is None:
                    current_database = ""
                    continue
                if isinstance(statement, exp.Use):
                    # 无效的 USE 之后不能沿用旧库来展示未限定的表。
                    current_database = ""
                    current_database = self._database_name(statement, changes)
                    self._ensure_database(result, current_database)
                    row.target = current_database
                    continue
                if isinstance(statement, (exp.Comment, exp.Alter)):
                    row.target, table = changes.apply(statement, sql, current_database)
                else:
                    table = self._table(statement, sql, result, current_database, changes)
                    changes.register(statement, table)
                    result.tables.append(table)
                    row.target = f"{table.database}.{table.name}"
                references.extend((row, table, ref) for ref in statement.find_all(exp.Reference))
            except Exception as exc:
                row.fail(exc)

        # USE 或限定表名可能让默认库完全未被使用，不能把它纳入后续写入范围。
        # 显式 CREATE DATABASE 声明的空库始终保留。
        if fallback is not None:
            if any(table.database_id == fallback.id for table in result.tables):
                result.metadata["default_database"] = True
            else:
                result.databases.remove(fallback)

        reserved, seen = set(), set()
        for row, table, ref in references:
            try:
                rel = changes.resolve_foreign_key(table, ref, reserved)
                if rel is None:
                    row.detail = "已保留表结构。跨库、自引用、目标表未声明或复合外键不生成单字段 JOIN"
                    continue
                key = (rel.from_database, rel.from_table, rel.from_column, rel.to_table, rel.to_column)
                if key not in seen:
                    result.relationships.append(rel)
                    seen.add(key)
            except Exception as exc:
                row.fail(exc)
        error_count = len(preview.errors)
        if error_count:
            result.metadata["ddl_errors"] = error_count
        for relationship in self._infer_relationships_from_schema(result):
            if (relationship.from_database, relationship.from_table, relationship.from_column) not in reserved:
                relationship.source = "ddl_rule"
                result.relationships.append(relationship)
        logger.info("DDL 预览完成 - 数据库：{}，表：{}，关系：{}，失败：{}",
                    len(result.databases), len(result.tables), len(result.relationships), error_count)
        return preview

    def _table(self, statement: exp.Create, sql: str, result: SchemaExtractResult,
               current_database: str | None, changes: DDLChanges) -> TableIR:
        schema = statement.this
        if (not isinstance(schema, exp.Schema) or not isinstance(schema.this, exp.Table)
                or statement.expression is not None):
            raise _DDLProblem("CREATE TABLE 缺少明确的字段定义，请提供完整建表语句")
        target = schema.this
        if not target.name.strip() or target.catalog:
            raise _DDLProblem("CREATE TABLE 需要表名或库名限定的表名")
        if not target.db and current_database == "":
            raise _DDLProblem("上方 USE 语句无效，请核对目标数据库")
        database = changes.database_name(target.args["db"]) if target.db else current_database
        if not database:
            if len(result.databases) != 1:
                raise _DDLProblem("存在未限定的表，请使用 USE 或库名限定表名")
            database = result.databases[0].name
        if not database.strip():
            raise _DDLProblem("数据库名称不能为空")
        columns = self._columns(statement)
        db = self._ensure_database(result, database)
        return TableIR(
            name=target.name, database=database, database_id=db.id,
            description=self._comment(statement), create_statement=sql, columns=columns,
        )

    @staticmethod
    def _split_sql_statements(content: str) -> Iterator[tuple[int, str]]:
        """首个非注释、非空白词法单元所在行为起始行。只切分字符串外的分号。"""
        line = 1
        start = None
        parts = []
        for kind, value in lexer.tokenize(content):
            if kind in tokens.Comment:
                parts.append(" ")
            elif kind in tokens.Punctuation and value == ";":
                if start is not None:
                    yield start, "".join(parts).strip() + ";"
                parts.clear()
                start = None
            else:
                if start is None and value.strip():
                    start = line
                parts.append(value)
            line += value.count("\n") + value.count("\r") - value.count("\r\n")
        if start is not None:
            yield start, "".join(parts).strip() + ";"

    def _parse_statement(self, sql: str, row: DDLDiagnostic) -> exp.Create | exp.Use | exp.Alter | exp.Comment | None:
        """跳过数据和索引语句。建表解析降级为 Command 也要阻止整批装载。"""
        if sql[:3].upper() == "USE" and not sql[3:4].isalnum():
            row.statement = "USE"
        try:
            items = self._dialect.tokenize(sql)
            if not items:
                return None
            first = items[0].token_type
            row.statement = first.name
            targets = (TokenType.TABLE, TokenType.DATABASE, TokenType.SCHEMA)
            destructive = (TokenType.DROP, TokenType.TRUNCATE, TokenType.RENAME)
            if first in destructive:
                raise _DDLProblem(_DESTRUCTIVE)
            if first == TokenType.ALTER:
                row.statement = "ALTER TABLE"
                if any(t.token_type in destructive for t in items[1:]):
                    raise _DDLProblem(_DESTRUCTIVE)
                normalized = normalize_alter(sql, items, self._dialect)
                if normalized != sql:
                    sql = normalized
                    items = self._dialect.tokenize(sql)
            if first not in (TokenType.CREATE, TokenType.USE, TokenType.ALTER, TokenType.COMMENT):
                if first == TokenType.SHOW:
                    return None
                if any(t.token_type in (*destructive, TokenType.CREATE, TokenType.ALTER)
                       or (t.token_type == TokenType.COMMENT and items[i + 1].token_type == TokenType.ON)
                       for i, t in enumerate(items[1:-1], 1)):
                    raise _DDLProblem("请检查 DDL 语句前是否缺少分号")
                if first == TokenType.VAR and any(t.token_type in targets for t in items[1:]):
                    raise _DDLProblem("无法识别 CREATE 语句类型，请核对语法")
                return None
            if first == TokenType.CREATE and not any(t.token_type in targets for t in items):
                if len(items) < 2 or items[1].token_type == TokenType.SEMICOLON:
                    raise _DDLProblem("无法识别 CREATE 语句类型，请核对语法")
                if items[1].token_type == TokenType.VAR:
                    if items[1].text.upper() not in ("USER", "ROLE", "EXTENSION"):
                        raise _DDLProblem("无法识别 CREATE 语句类型，请核对语法")
                else:
                    row.statement = f"CREATE {items[1].token_type.name}"
                return None
            # SQLGlot 会忽略列表中空的项目，不能据此判定字段完整。
            if any(
                (a.token_type == TokenType.L_PAREN and b.token_type == TokenType.COMMA)
                or (a.token_type == TokenType.COMMA and b.token_type in (
                    TokenType.COMMA, TokenType.R_PAREN, TokenType.SEMICOLON,
                ))
                for a, b in zip(items, items[1:])
            ):
                raise _DDLProblem("DDL 存在空的字段或参数")
            # SQLGlot 解析不了的子句默认会向日志输出 SQL 片段，禁止带出上传内容。
            parser = self._dialect.parser(error_level=ErrorLevel.IMMEDIATE, error_message_context=0)
            parsed = parser.parse(items, sql)
        except (SqlglotError, RecursionError):
            parsed = []
        if len(parsed) == 1:
            node = parsed[0]
            if isinstance(node, exp.Create) and node.args.get("replace"):
                raise _DDLProblem(_DESTRUCTIVE)
            if isinstance(node, exp.Alter) and node.kind == "TABLE" and isinstance(node.this, exp.Table):
                return node
            if isinstance(node, exp.Comment) and (
                (node.args.get("kind") == "TABLE" and isinstance(node.this, exp.Table))
                or (node.args.get("kind") == "COLUMN" and isinstance(node.this, exp.Column))
            ):
                if first == TokenType.COMMENT:
                    row.statement = f"COMMENT ON {node.args['kind']}"
                return node
            if isinstance(node, exp.Use) or (
                isinstance(node, exp.Create) and node.kind in ("DATABASE", "SCHEMA", "TABLE")
            ):
                return node
        if row.statement == "ALTER TABLE":
            raise _DDLProblem(_UNSUPPORTED)
        raise _DDLProblem("DDL 无法完整解析，请核对数据库类型和语法")

    @staticmethod
    def _database_name(statement: exp.Create | exp.Use, changes: DDLChanges) -> str:
        target = statement.this
        if not isinstance(target, exp.Table) or len(target.parts) != 1 or not target.parts[0].name.strip():
            raise _DDLProblem("语句无法确定数据库，请核对库名或 USE 语句")
        return changes.database_name(target.parts[0])

    @staticmethod
    def _comment(statement: exp.Create) -> str | None:
        prop = statement.find(exp.SchemaCommentProperty)
        return prop.this.name if prop and prop.this else None

    def _column_key(self, identifier: exp.Expr) -> str:
        # MySQL 的字段名不区分大小写。其他方言按各自的引号和大小写规则匹配主键。
        if self._dialect == "mysql":
            return identifier.name.casefold()
        return self._dialect.normalize_identifier(identifier.copy()).name

    def _columns(self, statement: exp.Create) -> list[ColumnIR]:
        columns: dict[str, ColumnIR] = {}
        primary_keys = []
        for item in statement.this.expressions:
            if isinstance(item, exp.ColumnDef):
                key = self._column_key(item.this)
                if not key.strip() or key in columns:
                    raise _DDLProblem("CREATE TABLE 字段名为空或重复")
                columns[key] = self._column(item)
                continue
            # 命名约束会包装一层 CONSTRAINT，主键可能出现在字段声明之前。
            constraints = item.expressions if isinstance(item, exp.Constraint) else [item]
            for constraint in constraints:
                if isinstance(constraint, exp.PrimaryKey):
                    if not constraint.expressions:
                        raise _DDLProblem("CREATE TABLE 的主键缺少字段")
                    if primary_keys:
                        raise _DDLProblem("CREATE TABLE 存在多个主键定义")
                    primary_keys.extend(constraint.expressions)
                elif not isinstance(constraint, (
                    exp.ForeignKey, exp.UniqueColumnConstraint, exp.CheckColumnConstraint,
                    exp.IndexColumnConstraint,
                )):
                    raise _DDLProblem("CREATE TABLE 存在无法识别的字段或约束")
        if not columns:
            raise _DDLProblem("CREATE TABLE 未解析到任何字段")
        if sum(c.is_primary_key for c in columns.values()) + bool(primary_keys) > 1:
            raise _DDLProblem("CREATE TABLE 存在多个主键定义")
        for field in primary_keys:
            column = columns.get(self._column_key(field))
            if column is None:
                raise _DDLProblem("CREATE TABLE 的主键引用了未声明的字段")
            if column.is_primary_key:
                raise _DDLProblem("CREATE TABLE 的主键重复引用字段")
            column.is_primary_key = True
            column.is_nullable = False

        # Hive 可在 PARTITIONED BY 中另行定义字段，Spark 则可引用已有字段。
        partition = statement.find(exp.PartitionedByProperty)
        if partition and isinstance(partition.this, exp.Schema):
            for field in partition.this.expressions:
                if isinstance(field, exp.ColumnDef):
                    key = self._column_key(field.this)
                    if key in columns:
                        raise _DDLProblem("CREATE TABLE 重复声明分区字段")
                    columns[key] = self._column(field)
                elif isinstance(field, exp.Identifier):
                    key = self._column_key(field)
                    if key not in columns:
                        raise _DDLProblem("CREATE TABLE 引用了未声明的分区字段")
                else:
                    raise _DDLProblem("CREATE TABLE 存在无法识别的分区字段")
                columns[key].is_partition = True
        return list(columns.values())

    def _column(self, field: exp.ColumnDef) -> ColumnIR:
        if not isinstance(field.kind, exp.DataType):
            raise _DDLProblem("CREATE TABLE 字段缺少数据类型")
        # 先按来源方言渲染。若提前删掉长度，MySQL 的 VARCHAR 会被渲染成 TEXT。
        data_type = field.kind.sql(dialect=self._dialect)
        if not field.kind.args.get("nested"):
            data_type = data_type.partition("(")[0].strip()
        column = ColumnIR(name=field.name, data_type=data_type)
        for constraint in field.constraints:
            detail = constraint.kind
            if isinstance(detail, exp.PrimaryKeyColumnConstraint):
                column.is_primary_key = True
            elif isinstance(detail, exp.NotNullColumnConstraint) and not detail.args.get("allow_null"):
                column.is_nullable = False
            elif isinstance(detail, exp.CommentColumnConstraint):
                if column.description is not None:
                    raise _DDLProblem("重复设置同一张表或字段的说明")
                column.description = detail.this.name
            elif isinstance(detail, exp.DefaultColumnConstraint):
                column.default_value = detail.this.sql(dialect=self._dialect)
        if column.is_primary_key:
            column.is_nullable = False
        return column
