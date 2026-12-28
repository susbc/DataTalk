"""只在同一份 DDL 中对已经声明的表应用可验证的增量定义，不执行 SQL。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlglot import TokenType, exp

from ..models import ColumnIR, RelationshipIR, TableIR

if TYPE_CHECKING:
    from .offline_extractor import OfflineExtractor


class _DDLProblem(ValueError):
    """仅包含可展示的诊断，不包含用户 SQL、底层解析器或驱动错误。"""


_UNSUPPORTED = "不支持该 ALTER TABLE 变更，请提供包含最终字段定义的 CREATE TABLE"
_DESTRUCTIVE = "不支持删除、重命名、清空或替换对象，请提供变更后的完整建表语句"
_UNKNOWN = "目标表未在本次 DDL 前文声明，请先建表并核对库名"
_COMMENT = "说明必须是非空字符串，不支持清除说明或使用表达式"


def normalize_alter(sql: str, tokens, dialect) -> str:
    """SQLGlot 会将 MySQL 表注释和括号式 ADD 降为 Command，仅转换严格匹配的词法结构。"""
    if dialect != "mysql" or len(tokens) < 6 or tokens[1].token_type != TokenType.TABLE:
        return sql
    start = 5 if tokens[3].token_type == TokenType.DOT else 3
    if len(tokens) <= start + 2:
        return sql
    target = sql[tokens[2].start:tokens[start - 1].end + 1]
    action = tokens[start]
    rest = tokens[start + 1:-1]
    if action.token_type == TokenType.COMMENT:
        if rest and rest[0].token_type == TokenType.EQ:
            rest = rest[1:]
        if len(rest) == 1 and rest[0].token_type == TokenType.STRING:
            return f"COMMENT ON TABLE {target} IS {sql[rest[0].start:rest[0].end + 1]};"
    if action.text.upper() == "ADD":
        if rest and rest[0].token_type == TokenType.COLUMN:
            rest = rest[1:]
        if rest and rest[0].token_type == TokenType.L_PAREN:
            return f"ALTER TABLE {target} ADD COLUMNS {sql[rest[0].start:]}"
    return sql


@dataclass
class _Declared:
    table: TableIR
    columns: dict[str, ColumnIR]
    definitions: dict[str, exp.ColumnDef]
    annotated: set[str | None] = field(default_factory=set)


class DDLChanges:
    def __init__(self, extractor: OfflineExtractor):
        self.extractor = extractor
        self.tables: dict[tuple[str, str], _Declared] = {}
        self.declared: dict[tuple[str, str], _Declared] = {}
        self.database_names = {}

    def _table_key(self, identifier: exp.Identifier) -> str:
        if not isinstance(identifier, exp.Identifier) or not identifier.name.strip():
            raise _DDLProblem(_UNKNOWN)
        return self.extractor._dialect.normalize_identifier(identifier.copy()).name

    def database_name(self, identifier: exp.Identifier, *, register=True) -> str:
        """保留首次声明的显示名称。带引号的库名不能被同形的未加引号标识误认。"""
        key = self._table_key(identifier)
        if key in self.database_names:
            return self.database_names[key]
        if identifier.name in self.database_names.values():
            raise _DDLProblem("库名的引号或大小写存在歧义，请统一使用相同限定名")
        if register:
            self.database_names[key] = identifier.name
        return identifier.name

    def register(self, statement: exp.Create, table: TableIR) -> None:
        if table.database not in self.database_names.values():
            self.database_name(exp.to_identifier(table.database, quoted=False))
        key = (table.database, self._table_key(statement.this.this.this))
        if key in self.tables or (table.database, table.name) in self.declared:
            raise _DDLProblem("同一数据库中重复声明表")
        fields = list(statement.this.expressions)
        partition = statement.find(exp.PartitionedByProperty)
        if partition and isinstance(partition.this, exp.Schema):
            fields.extend(partition.this.expressions)
        definitions = {self.extractor._column_key(c.this): c for c in fields if isinstance(c, exp.ColumnDef)}
        by_name = {column.name: column for column in table.columns}
        columns = {key: by_name[c.name] for key, c in definitions.items() if c.name in by_name}
        if len(by_name) != len(table.columns) or len(columns) != len(table.columns):
            raise _DDLProblem("CREATE TABLE 字段名为空或重复")
        self.tables[key] = _Declared(table, columns, definitions)
        self.declared[table.database, table.name] = self.tables[key]

    def _target(self, node: exp.Table | exp.Column, current: str | None) -> _Declared:
        if not isinstance(node, (exp.Table, exp.Column)) or node.catalog:
            raise _DDLProblem(_UNKNOWN)
        name = self._table_key(node.args.get("table") if isinstance(node, exp.Column) else node.this)
        database = self.database_name(node.args["db"], register=False) if node.db else current
        if database == "":
            raise _DDLProblem("上方 USE 语句无效，请核对目标数据库")
        if database is not None:
            target = self.tables.get((database, name))
            if not target:
                raise _DDLProblem(_UNKNOWN)
            return target
        matches = [t for (db, key), t in self.tables.items() if key == name]
        if not matches:
            raise _DDLProblem(_UNKNOWN)
        if len(matches) != 1:
            raise _DDLProblem("同名表属于多个库，请用 USE 或库名限定变更目标")
        return matches[0]

    @staticmethod
    def _constraint(action: exp.AddConstraint):
        constraints = action.expressions
        if len(constraints) == 1 and isinstance(constraints[0], exp.Constraint):
            constraints = constraints[0].expressions
        if (len(constraints) != 1 or not isinstance(constraints[0], (exp.PrimaryKey, exp.ForeignKey))
                or not constraints[0].expressions):
            raise _DDLProblem(_UNSUPPORTED)
        return constraints[0]

    def _comment_only(self, action, state: _Declared):
        if isinstance(action, exp.AlterColumn):
            if not action.args.get("comment") or any(
                v for k, v in action.args.items() if k not in ("this", "comment")
            ):
                raise _DDLProblem(_UNSUPPORTED)
            return action.this, action.args.get("comment")
        if isinstance(action, exp.AlterSet):
            props = action.expressions
            if len(props) == 1 and isinstance(props[0], exp.Properties):
                items = props[0].expressions
                if len(items) == 1 and isinstance(items[0], exp.Property) and items[0].name.lower() == "comment":
                    return None, items[0].args.get("value")
        # MySQL MODIFY 会替换字段定义，只有类型、长度和其他约束完全一致时才是纯注释变更。
        if isinstance(action, exp.ModifyColumn) and not action.args.get("rename_from"):
            col = action.this
            if isinstance(col, exp.ColumnDef) and not col.args.get("position"):
                previous = state.definitions.get(self.extractor._column_key(col.this))
                def constraints(definition):
                    return [c for c in definition.constraints if not isinstance(c.kind, exp.CommentColumnConstraint)]
                comments = [c.kind.this for c in col.constraints if isinstance(c.kind, exp.CommentColumnConstraint)]
                if (previous and previous.kind == col.kind and len(comments) == 1
                        and constraints(previous) == constraints(col)):
                    return col.this, comments[0]
        raise _DDLProblem(_UNSUPPORTED)

    def _add_column(self, definition, columns, definitions) -> None:
        if not isinstance(definition, exp.ColumnDef) or not isinstance(definition.this, exp.Identifier):
            raise _DDLProblem(_UNSUPPORTED)
        key = self.extractor._column_key(definition.this)
        if not key.strip() or key in columns or any(c.name == definition.name for c in columns.values()):
            raise _DDLProblem("ALTER TABLE 新增字段名为空或重复")
        column = self.extractor._column(definition)
        position = definition.args.get("position")
        if position:
            if position.args.get("position") == "FIRST":
                index = 0
            elif (position.args.get("position") == "AFTER" and isinstance(position.this, exp.Column)
                    and not position.this.table):
                anchor = self.extractor._column_key(position.this.this)
                if anchor not in columns:
                    raise _DDLProblem("ALTER TABLE 指定的字段位置不存在")
                index = list(columns).index(anchor) + 1
            else:
                raise _DDLProblem(_UNSUPPORTED)
        elif self.extractor._dialect == "hive":
            # Hive 的分区列在普通字段之后。
            index = next((i for i, c in enumerate(columns.values()) if c.is_partition), len(columns))
        else:
            index = len(columns)
        if index == len(columns):
            columns[key] = column
        else:
            ordered = list(columns.items())
            ordered.insert(index, (key, column))
            columns.clear()
            columns.update(ordered)
        definitions[key] = definition

    def apply(self, statement: exp.Comment | exp.Alter, sql: str, current: str | None) -> tuple[str, TableIR]:
        state = self._target(statement.this, current)
        columns, definitions = state.columns.copy(), state.definitions.copy()
        comments, primary = {}, []
        target = f"{state.table.database}.{state.table.name}"

        def annotate(identifier, value):
            key = None if identifier is None else self.extractor._column_key(identifier)
            if key is not None and key not in columns:
                raise _DDLProblem("说明引用了未声明的字段")
            if key in comments or key in state.annotated:
                raise _DDLProblem("重复设置同一张表或字段的说明")
            if not isinstance(value, exp.Literal) or not value.is_string or not value.this.strip():
                raise _DDLProblem(_COMMENT)
            comments[key] = value.this

        if isinstance(statement, exp.Comment):
            column = isinstance(statement.this, exp.Column)
            annotate(statement.this.this if column else None, statement.expression)
            if column:
                target += "." + statement.this.name
        else:
            if (not statement.args.get("actions") or any(
                v for k, v in statement.args.items() if k not in ("this", "kind", "actions", "exists", "only")
            )):
                raise _DDLProblem(_UNSUPPORTED)
            for action in statement.args["actions"]:
                if isinstance(action, (exp.ColumnDef, exp.Schema)):
                    additions = action.expressions if isinstance(action, exp.Schema) else [action]
                    if not additions:
                        raise _DDLProblem(_UNSUPPORTED)
                    for definition in additions:
                        self._add_column(definition, columns, definitions)
                elif isinstance(action, exp.AddConstraint):
                    constraint = self._constraint(action)
                    if isinstance(constraint, exp.ForeignKey):
                        continue  # 全部表解析完后统一验证，支持向后引用。
                    if primary:
                        raise _DDLProblem("ALTER TABLE 存在多个主键定义")
                    primary = constraint.expressions
                else:
                    annotate(*self._comment_only(action, state))

        existing_key = any(c.is_primary_key for c in state.columns.values())
        new_keys = sum(c.is_primary_key for k, c in columns.items() if k not in state.columns)
        if existing_key + new_keys + bool(primary) > 1:
            raise _DDLProblem("ALTER TABLE 存在多个主键定义")
        keys = set()
        for item in primary:
            if not isinstance(item, exp.Identifier):
                raise _DDLProblem(_UNSUPPORTED)
            key = self.extractor._column_key(item)
            if key not in columns or key in keys:
                raise _DDLProblem("ALTER TABLE 主键字段未声明或重复")
            keys.add(key)

        # 一条语句全部校验通过后再修改原对象，避免预览中出现只生效一半的 ALTER。
        for key in keys:
            columns[key].is_primary_key = True
            columns[key].is_nullable = False
        for key, value in comments.items():
            if key is None:
                state.table.description = value
            else:
                columns[key].description = value
        state.annotated.update(comments)
        state.columns, state.definitions = columns, definitions
        state.table.columns = list(columns.values())
        state.table.create_statement += "\n" + sql
        return target, state.table

    def resolve_foreign_key(self, table, reference, reserved):
        """按约束所在表的库来解析，不能沿用文件末尾的 USE。"""
        parent = reference.parent
        if isinstance(parent, exp.ForeignKey):
            fields = parent.expressions
        elif isinstance(parent, exp.ColumnConstraint) and isinstance(parent.parent, exp.ColumnDef):
            fields = [parent.parent.this]
        else:
            raise _DDLProblem("无法确认外键的源字段")
        source = self.declared[table.database, table.name]
        left = [source.columns.get(self.extractor._column_key(f)) for f in fields]
        if not left or not all(left):
            raise _DDLProblem("外键引用了未声明的源字段")
        reserved.update((table.database, table.name, c.name) for c in left)
        schema = reference.this
        dest = schema.this if isinstance(schema, exp.Schema) else schema
        if not isinstance(dest, exp.Table) or dest.catalog:
            raise _DDLProblem("外键的目标表无法识别")
        if dest.db and self.database_name(dest.args["db"], register=False) != table.database:
            return None
        target = self.tables.get((table.database, self._table_key(dest.this)))
        if not target or target is source:
            return None
        if isinstance(schema, exp.Schema):
            right = [target.columns.get(self.extractor._column_key(f)) for f in schema.expressions]
        else:
            right = [c for c in target.columns.values() if c.is_primary_key]
        if len(left) != len(right) or not all(right):
            raise _DDLProblem("外键的目标字段未声明或两侧字段数量不一致")
        if len(left) > 1:
            return None  # CONNECTS 只能表示一个等值键，不能拆开复合约束。
        return RelationshipIR(
            from_database=table.database, from_database_id=table.database_id,
            from_table=table.name, from_column=left[0].name,
            to_database=target.table.database, to_database_id=target.table.database_id,
            to_table=target.table.name, to_column=right[0].name, source="ddl_foreign_key",
        )
