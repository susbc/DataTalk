"""Hive SQL AST 血缘解析器（方案 §6）。

基于 sqlglot 的 Hive 方言 AST + optimizer.scope 做作用域解析，禁止用正则
充当血缘主方案（§2.2）。覆盖首期语法（§6.2）：INSERT INTO / OVERWRITE SELECT、
CTAS、普通 SELECT、JOIN/CTE/子查询、字段别名、CASE WHEN、聚合、CAST、
WHERE/HAVING/GROUP BY、UNION ALL、窗口函数、静态/动态分区。

可信度规则（§9.2）：AST 可明确解析的边 confidence=1.0；同名字段歧义、
SELECT *、UDF 黑盒等无法可靠解析的场景只记录 parse_issues 并置 PARTIAL，
**不生成猜测关系**（§1.3）。
"""
from __future__ import annotations

import hashlib
from typing import Dict, List, Optional, Set, Tuple

import sqlglot
from loguru import logger
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

from .models import (
    ColumnLineageEdge,
    ColumnNode,
    DatabaseNode,
    DependencyEdge,
    DependencyType,
    LineageDocument,
    ParseIssue,
    ParseStatus,
    ProcessNode,
    RelationType,
    SqlVersionNode,
    TableLineageEdge,
    TableNode,
    column_id,
    process_id as make_process_id,
    sql_version_id as make_sql_version_id,
    table_id as make_table_id,
)

# 表级操作枚举（§4.2 operation 字段）
_OP_INSERT_OVERWRITE = "INSERT_OVERWRITE"
_OP_INSERT_INTO = "INSERT_INTO"
_OP_CREATE_AS = "CREATE_AS"
_OP_SELECT = "SELECT"

# 聚合函数名单（§6.5 AGGREGATION）
_AGGREGATES = {"SUM", "COUNT", "AVG", "MIN", "MAX"}


class HiveSqlLineageParser:
    """Hive SQL → 标准血缘 JSON（单任务多语句）。

    Args:
        catalog / environment: 写入稳定 ID（§3.4）。
        schema_hint: 可选的 {qualified_or_table_name: {column: data_type}}
            已知表结构，用于 SELECT * 展开、未限定字段消歧和 INSERT
            目标字段按位置对齐。不提供时相关场景一律标记 PARTIAL，
            绝不猜测（§6.4）。
    """

    def __init__(self, catalog: str = "hive", environment: str = "prod",
                 parser_version: str = "0.1.0", platform: str = "studio",
                 project_id: str = "0",
                 schema_hint: Optional[Dict[str, Dict[str, str]]] = None):
        self.catalog = catalog
        self.environment = environment
        self.parser_version = parser_version
        self.platform = platform
        self.project_id = project_id
        self.schema_hint = schema_hint or {}
        # 同脚本内 CREATE TABLE DDL 累积的 schema，供后续语句消歧/目标对齐
        self._runtime_hints: Dict[str, Dict[str, str]] = {}

    # ==================== 入口 ====================

    def parse(self, sql_text: str, *, task_id: str = "0",
              process_name: Optional[str] = None,
              engine: str = "HIVE") -> LineageDocument:
        proc_id = make_process_id(self.platform, self.project_id, task_id)
        doc = LineageDocument()
        doc.metadata.catalog = self.catalog
        doc.metadata.environment = self.environment
        doc.metadata.parser.version = self.parser_version
        doc.metadata.collected_at = None  # 由导出方填充采集时间

        process = ProcessNode(
            id=proc_id, name=process_name or f"task_{task_id}",
            platform=self.platform, project_id=self.project_id,
            task_id=task_id, engine=engine,
        )
        doc.processes.append(process)

        statements = self._safe_parse(sql_text)
        if statements is None:
            doc.sql_versions.append(self._sql_version(
                proc_id, sql_text, ParseStatus.FAILED,
            ))
            doc.parse_issues.append(ParseIssue(
                issue_code="SQL_PARSE_ERROR", severity="ERROR",
                statement_index=0, expression=sql_text[:200],
                message="SQL 整体无法解析",
            ))
            return doc

        for idx, statement in enumerate(statements):
            self._parse_statement(statement, proc_id, sql_text, idx, doc)
        return doc

    def _sql_version(self, proc_id: str, sql_text: str,
                     status: ParseStatus) -> SqlVersionNode:
        """未进入语句级解析时的兜底 SqlVersion 节点。"""
        normalized = sql_text.strip()
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
        return SqlVersionNode(
            id=make_sql_version_id(proc_id, digest),
            process_id=proc_id, sql_hash=digest,
            sql_text=normalized, parser_version=self.parser_version,
            parse_status=status,
        )

    def _finish_statement(self, doc: LineageDocument, sv_id: str,
                          proc_id: str, sql_hash: str,
                          statement: exp.Expression,
                          status: ParseStatus) -> ParseStatus:
        """登记 SqlVersion 并返回状态（SET 等无血缘语句的收尾）。"""
        doc.sql_versions.append(SqlVersionNode(
            id=sv_id, process_id=proc_id, sql_hash=sql_hash,
            sql_text=statement.sql(dialect="hive"),
            parser_version=self.parser_version,
            parse_status=status,
        ))
        return status

    def _parse_create_database(self, statement: exp.Create, proc_id: str,
                               sql_hash: str, stmt_index: int,
                               doc: LineageDocument) -> ParseStatus:
        """CREATE DATABASE → Database 节点（真实数仓脚本常见建库段）。"""
        table = statement.this
        if not isinstance(table, exp.Table) or not table.name:
            doc.parse_issues.append(ParseIssue(
                issue_code="UNSUPPORTED_STATEMENT", severity="ERROR",
                statement_index=stmt_index,
                expression=statement.sql(dialect="hive")[:200],
                message="无法识别 CREATE DATABASE 的库名",
            ))
            return self._finish_statement(
                doc, make_sql_version_id(proc_id, sql_hash), proc_id,
                sql_hash, statement, ParseStatus.FAILED)
        db_id = f"database:{self.catalog}:{self.environment}:{table.name}"
        if db_id not in {d.id for d in doc.databases}:
            doc.databases.append(DatabaseNode(
                id=db_id, catalog=self.catalog,
                environment=self.environment, name=table.name,
            ))
        return self._finish_statement(
            doc, make_sql_version_id(proc_id, sql_hash), proc_id,
            sql_hash, statement, ParseStatus.SUCCESS)

    # ==================== 语句级解析 ====================

    def _parse_statement(self, statement: exp.Expression, proc_id: str,
                         raw_sql: str, stmt_index: int,
                         doc: LineageDocument) -> ParseStatus:
        sql_hash = self._sql_hash(statement)
        sv_id = make_sql_version_id(proc_id, sql_hash)

        target_info = self._extract_target(statement)

        # 会话级 SET 配置：与血缘无关，SUCCESS 但不产生任何边
        if isinstance(statement, exp.Set):
            return self._finish_statement(
                doc, sv_id, proc_id, sql_hash, statement, ParseStatus.SUCCESS)

        # CREATE DATABASE：注册库节点（§3.4 database 稳定 ID）
        if (isinstance(statement, exp.Create)
                and str(statement.args.get("kind") or "").upper() == "DATABASE"):
            return self._parse_create_database(
                statement, proc_id, sql_hash, stmt_index, doc)

        # CREATE TABLE 元数据 DDL（非 CTAS）：注册表结构并沉淀为同脚本 schema
        if (isinstance(statement, exp.Create)
                and not isinstance(statement.expression, (exp.Select, exp.Union))):
            return self._parse_ddl(statement, proc_id, sql_hash, stmt_index, doc)

        select_roots = self._select_roots(statement)
        if not select_roots:
            doc.sql_versions.append(SqlVersionNode(
                id=sv_id, process_id=proc_id, sql_hash=sql_hash,
                sql_text=statement.sql(dialect="hive"),
                parser_version=self.parser_version,
                parse_status=ParseStatus.FAILED,
            ))
            doc.parse_issues.append(ParseIssue(
                issue_code="UNSUPPORTED_STATEMENT", severity="ERROR",
                statement_index=stmt_index,
                expression=statement.sql(dialect="hive")[:200],
                message="仅支持 CREATE DATABASE / CREATE TABLE / CREATE AS / "
                        "INSERT（含 UNION 多分支）/ SELECT 语句",
            ))
            return ParseStatus.FAILED

        # ---- 目标表（UNION 多分支共用同一目标） ----
        target_table: Optional[exp.Table] = None
        operation = _OP_SELECT
        static_partitions: Dict[str, str] = {}
        dynamic_partition_cols: List[str] = []
        if isinstance(statement, exp.Insert):
            target_table, dynamic_partition_cols, static_partitions = target_info
            operation = (_OP_INSERT_OVERWRITE
                       if statement.args.get("overwrite")
                       else _OP_INSERT_INTO)
        elif isinstance(statement, exp.Create):
            target_table, _, _ = target_info
            operation = _OP_CREATE_AS

        issues_before = len(doc.parse_issues)

        # ---- 逐分支解析（UNION ALL 的每个 SELECT 独立作用域） ----
        source_tables: Dict[Tuple[str, str], exp.Table] = {}
        column_edges = 0
        for branch, root_select in enumerate(select_roots):
            scope = build_scope(root_select)
            if scope is None:
                doc.parse_issues.append(ParseIssue(
                    issue_code="SCOPE_BUILD_FAILED", severity="ERROR",
                    statement_index=stmt_index,
                    expression=root_select.sql(dialect="hive")[:200],
                    message=f"分支 {branch} 作用域树构建失败",
                ))
                continue
            # 输入表（物理表，穿透 CTE/子查询）
            for sc in scope.traverse():
                for name, source in sc.sources.items():
                    if isinstance(source, exp.Table):
                        key = (source.db or "default", source.name)
                        source_tables.setdefault(key, source)
            column_edges += self._column_lineage(
                scope, statement, target_table, dynamic_partition_cols,
                static_partitions, proc_id, sv_id, stmt_index, doc,
                branch=branch,
            )
            self._dependency_lineage(
                scope, statement, target_table, proc_id, sv_id,
                stmt_index, static_partitions, doc, branch=branch,
            )

        # ---- 表级血缘（上游→下游，全分支源表并集去重） ----
        # 源表节点始终落库（含纯 SELECT，保留 READS 语义可见性）
        for (db, name), tbl in source_tables.items():
            self._ensure_table_node(doc, self._table_ref(tbl))
        if target_table is not None:
            tgt_ref = self._table_ref(target_table)
            self._ensure_table_node(doc, tgt_ref)
            existing = {e.id for e in doc.table_lineage}
            for (db, name), tbl in source_tables.items():
                edge_id = (f"table-lineage:{sv_id}:{db}.{name}"
                           f"->{tgt_ref[1]}.{tgt_ref[2]}")
                if edge_id in existing:
                    continue
                doc.table_lineage.append(TableLineageEdge(
                    id=edge_id,
                    source_table_id=make_table_id(self.catalog, self.environment, db, name),
                    target_table_id=make_table_id(
                        self.catalog, self.environment, tgt_ref[1], tgt_ref[2]),
                    process_id=proc_id, sql_version_id=sv_id,
                    operation=operation,
                ))

        has_error = any(
            i.severity == "ERROR"
            for i in doc.parse_issues[issues_before:]
        )
        # 有未解析问题 → PARTIAL；有目标表却连不出任何字段边 → PARTIAL；否则 SUCCESS
        if has_error:
            status = ParseStatus.PARTIAL
        elif target_table is not None and column_edges == 0:
            status = ParseStatus.PARTIAL
        else:
            status = ParseStatus.SUCCESS

        doc.sql_versions.append(SqlVersionNode(
            id=sv_id, process_id=proc_id, sql_hash=sql_hash,
            sql_text=statement.sql(dialect="hive"),
            parser_version=self.parser_version,
            parse_status=status,
        ))
        return status

    # ==================== 目标表与分区 ====================

    def _extract_target(self, statement: exp.Expression
                        ) -> Tuple[Optional[exp.Table], List[str], Dict[str, str]]:
        """返回 (目标表, 动态分区列, {静态分区列: 值})。"""
        this = statement.this if isinstance(statement, (exp.Insert, exp.Create)) else None
        if this is None:
            return None, [], {}
        table: exp.Expression = this.this if isinstance(this, exp.Schema) else this
        dynamic_cols: List[str] = []
        static_parts: Dict[str, str] = {}
        # 分区子句挂在 Table.args['partition']：PARTITION(dt) 动态，
        # PARTITION(dt='2024-01-01') 静态（EQ），可混合
        partition = table.args.get("partition") if isinstance(table, exp.Table) else None
        if partition is not None:
            for part in partition.expressions:
                if isinstance(part, exp.EQ) and isinstance(part.left, exp.Column):
                    val = part.right
                    static_parts[part.left.name] = (
                        val.sql(dialect="hive") if val is not None else "")
                elif isinstance(part, exp.Column):
                    dynamic_cols.append(part.name)
        if isinstance(table, exp.Table):
            return table, dynamic_cols, static_parts
        return None, dynamic_cols, static_parts

    # ==================== CREATE TABLE 元数据 DDL ====================

    def _parse_ddl(self, statement: exp.Create, proc_id: str,
                   sql_hash: str, stmt_index: int,
                   doc: LineageDocument) -> ParseStatus:
        """CREATE TABLE（非 CTAS）→ 表/字段节点 + 同脚本 schema 沉淀。

        真实数仓脚本常「先 DDL 后 INSERT」：把 DDL 注册进文档，
        后续语句的 INSERT 目标对齐与未限定字段消歧直接可用（§6.4）。
        """
        schema = statement.this
        table = schema.this if isinstance(schema, exp.Schema) else None
        if not isinstance(table, exp.Table):
            doc.sql_versions.append(SqlVersionNode(
                id=make_sql_version_id(proc_id, sql_hash),
                process_id=proc_id, sql_hash=sql_hash,
                sql_text=statement.sql(dialect="hive"),
                parser_version=self.parser_version,
                parse_status=ParseStatus.FAILED,
            ))
            doc.parse_issues.append(ParseIssue(
                issue_code="UNSUPPORTED_STATEMENT", severity="ERROR",
                statement_index=stmt_index,
                expression=statement.sql(dialect="hive")[:200],
                message="仅支持 CREATE TABLE 结构定义 / CREATE AS / INSERT / SELECT",
            ))
            return ParseStatus.FAILED

        ref = self._table_ref(table)
        tid = make_table_id(ref[0], self.environment, ref[1], ref[2])
        self._ensure_table_node(doc, ref)
        node = doc.table_index()[tid]

        # 分区键：PARTITIONED BY (col type, ...)
        partition_defs: Dict[str, exp.ColumnDef] = {}
        props = statement.args.get("properties")
        if props is not None:
            for p in props.expressions:
                if isinstance(p, exp.PartitionedByProperty) and p.this is not None:
                    for c in p.this.expressions:
                        if isinstance(c, exp.ColumnDef) and c.name:
                            partition_defs[c.name] = c
                elif isinstance(p, exp.SchemaCommentProperty):
                    node.comment = node.comment or p.name
                elif isinstance(p, exp.FileFormatProperty):
                    node.storage_format = node.storage_format or p.name
        partition_keys = list(partition_defs)

        # 列定义（去重：dt 同时写在列列表与 PARTITIONED BY 时只登记一次）
        seen = {c.name for c in node.columns}
        ordinal = len(node.columns)
        runtime: Dict[str, str] = {}
        for c in schema.expressions if isinstance(schema, exp.Schema) else []:
            if not isinstance(c, exp.ColumnDef) or not c.name:
                continue
            dtype = c.args["kind"].sql(dialect="hive") if c.args.get("kind") else None
            runtime[c.name] = dtype or ""
            if c.name in seen:
                col = next(x for x in node.columns if x.name == c.name)
                if dtype and not col.data_type:
                    col.data_type = dtype
            else:
                ordinal += 1
                is_null = True
                comment = None
                for cs in c.args.get("constraints") or []:
                    kind = getattr(cs, "args", {}).get("kind")
                    if isinstance(kind, exp.NotNullColumnConstraint):
                        is_null = False
                    elif isinstance(kind, exp.CommentColumnConstraint):
                        comment = kind.name
                node.columns.append(ColumnNode(
                    id=column_id(ref[0], self.environment, ref[1], ref[2], c.name),
                    name=c.name, comment=comment, data_type=dtype,
                    ordinal_position=ordinal, is_nullable=is_null,
                    is_partition_key=c.name in partition_keys,
                ))
                seen.add(c.name)

        # 分区列未写在主列列表（Hive 标准形态）：补登记为分区字段节点
        for c in partition_defs.values():
            if c.name in seen:
                continue
            dtype = c.args["kind"].sql(dialect="hive") if c.args.get("kind") else None
            ordinal += 1
            runtime[c.name] = dtype or ""
            node.columns.append(ColumnNode(
                id=column_id(ref[0], self.environment, ref[1], ref[2], c.name),
                name=c.name, data_type=dtype, ordinal_position=ordinal,
                is_nullable=True, is_partition_key=True,
            ))
            seen.add(c.name)

        if partition_keys:
            node.partition_keys = partition_keys
            for col in node.columns:  # 补齐分区标记
                col.is_partition_key = col.name in partition_keys

        # 沉淀同脚本 schema（三级键，与 _hint_columns 查找顺序一致）
        for key in (f"{ref[0]}.{self.environment}.{ref[1]}.{ref[2]}",
                    f"{ref[1]}.{ref[2]}", ref[2]):
            self._runtime_hints.setdefault(key, {}).update(runtime)

        doc.sql_versions.append(SqlVersionNode(
            id=make_sql_version_id(proc_id, sql_hash),
            process_id=proc_id, sql_hash=sql_hash,
            sql_text=statement.sql(dialect="hive"),
            parser_version=self.parser_version,
            parse_status=ParseStatus.SUCCESS,
        ))
        return ParseStatus.SUCCESS

    @classmethod
    def _select_roots(cls, statement: exp.Expression) -> List[exp.Select]:
        """语句的 SELECT 根列表：UNION 多分支展平（§6.2 UNION ALL）。"""
        if isinstance(statement, (exp.Insert, exp.Create)):
            query = statement.expression
        else:
            query = statement
        if query is None:
            return []
        return cls._flatten_union(query)

    @classmethod
    def _flatten_union(cls, query: exp.Expression) -> List[exp.Select]:
        if isinstance(query, exp.Union):
            return (cls._flatten_union(query.this)
                    + cls._flatten_union(query.expression))
        if isinstance(query, exp.Select):
            return [query]
        return []

    # ==================== 字段级血缘 ====================

    def _column_lineage(self, scope: Scope, statement: exp.Expression,
                        target_table: Optional[exp.Table],
                        dynamic_partition_cols: List[str],
                        static_partitions: Dict[str, str],
                        proc_id: str, sv_id: str, stmt_index: int,
                        doc: LineageDocument, branch: int = 0) -> int:
        projections = self._projections(scope, statement)
        if not projections:
            return 0

        # 目标字段对齐（§6.4：显式列表优先；否则按已知 Schema 顺序；无法确认不猜）
        target_cols: Optional[List[str]] = None
        if target_table is not None:
            explicit = self._explicit_target_columns(statement)
            if explicit is not None:
                target_cols = explicit
            else:
                hint = self._hint_columns(target_table)
                if hint is not None:
                    # 分区列不在 SELECT 提供的目标列里：静态分区整体剔除，
                    # 动态分区在 SELECT 尾部，对齐后追加回列尾
                    excluded = set(dynamic_partition_cols) | set(static_partitions)
                    target_cols = [c for c in hint if c not in excluded]
                    if dynamic_partition_cols:
                        target_cols = target_cols + dynamic_partition_cols
                elif dynamic_partition_cols and static_partitions:
                    doc.parse_issues.append(ParseIssue(
                        issue_code="INSERT_TARGET_UNRESOLVED", severity="ERROR",
                        statement_index=stmt_index,
                        message="INSERT 无显式目标字段列表且目标表 Schema 未知，"
                                "无法按位置对齐",
                        suggestion="提供标准 JSON 元数据、在 INSERT 中写明目标字段，"
                                   "或在脚本前部附目标表的 CREATE TABLE DDL",
                    ))
                    return 0
                elif dynamic_partition_cols:
                    # 动态分区且无静态分区：按 SELECT 尾部对齐动态分区列
                    target_cols = None  # 逐投影取别名，下面回退处理
                else:
                    doc.parse_issues.append(ParseIssue(
                        issue_code="INSERT_TARGET_UNRESOLVED", severity="ERROR",
                        statement_index=stmt_index,
                        message="INSERT 无显式目标字段列表且目标表 Schema 未知",
                        suggestion="提供标准 JSON 元数据、在 INSERT 中写明目标字段，"
                                   "或在脚本前部附目标表的 CREATE TABLE DDL",
                    ))
                    return 0

        edges = 0
        for pos, proj in enumerate(projections):
            expression_sql = proj.sql(dialect="hive")
            if isinstance(proj, exp.Star):
                # SELECT *（§6.4）：单源 + Schema 已知才可展开
                edges += self._expand_star(
                    proj, scope, target_table, target_cols, pos, proc_id,
                    sv_id, stmt_index, doc, branch=branch,
                )
                continue

            target_col: Optional[str] = None
            if target_table is not None:
                if target_cols is not None and pos < len(target_cols):
                    target_col = target_cols[pos]
                else:
                    target_col = proj.alias_or_name or None
                if target_col is None:
                    doc.parse_issues.append(ParseIssue(
                        issue_code="TARGET_COLUMN_UNRESOLVED", severity="ERROR",
                        statement_index=stmt_index, expression=expression_sql,
                        message="无法确定该投影对应的目标字段",
                    ))
                    continue

            relation = self._classify(proj)
            sources, unresolved = self._resolve_expression_columns(proj, scope)

            if unresolved:
                for msg in unresolved:
                    doc.parse_issues.append(ParseIssue(
                        issue_code="AMBIGUOUS_COLUMN_REFERENCE",
                        severity="ERROR", statement_index=stmt_index,
                        expression=expression_sql, message=msg,
                        suggestion="请使用表别名限定字段",
                    ))
                continue  # 歧义不连边（§6.4）

            if target_table is None:
                continue  # 纯 SELECT：本 MVP 不产出字段级边，只留表级 READS 语义

            tgt_ref = self._table_ref(target_table)
            target_col_id = column_id(
                self.catalog, self.environment,
                tgt_ref[1], tgt_ref[2], target_col,
            )
            self._ensure_column_node(doc, tgt_ref, target_col)
            source_ids: List[str] = []
            for db, tbl, col in sources:
                self._ensure_table_node(doc, (self.catalog, db, tbl))
                self._ensure_column_node(doc, (self.catalog, db, tbl), col)
                source_ids.append(column_id(
                    self.catalog, self.environment, db, tbl, col,
                ))

            doc.column_lineage.append(ColumnLineageEdge(
                id=f"column-lineage:{sv_id}:b{branch}:{pos}:{target_col}",
                lineage_group_id=f"group:{sv_id}:b{branch}:{pos}",
                source_column_ids=source_ids,
                target_column_id=target_col_id,
                relation_type=relation,
                expression=expression_sql,
                process_id=proc_id, sql_version_id=sv_id,
            ))
            edges += 1
        return edges

    def _expand_star(self, proj: exp.Star, scope: Scope,
                     target_table: Optional[exp.Table],
                     target_cols: Optional[List[str]], pos: int,
                     proc_id: str, sv_id: str, stmt_index: int,
                     doc: LineageDocument, branch: int = 0) -> int:
        sources = [s for s in scope.sources.values() if isinstance(s, exp.Table)]
        if len(sources) != 1:
            doc.parse_issues.append(ParseIssue(
                issue_code="SELECT_STAR_UNRESOLVED", severity="ERROR",
                statement_index=stmt_index, expression="SELECT *",
                message="多表场景无法可靠展开 SELECT *，不生成字段级血缘",
                suggestion="改写为显式字段列表",
            ))
            return 0
        tbl = sources[0]
        ref = self._table_ref(tbl)
        hint = self._hint_columns(tbl)
        if hint is None:
            doc.parse_issues.append(ParseIssue(
                issue_code="SELECT_STAR_UNRESOLVED", severity="ERROR",
                statement_index=stmt_index, expression="SELECT *",
                message="输入表 Schema 未知，无法展开 SELECT *",
                suggestion="提供标准 JSON 元数据或改写为显式字段列表",
            ))
            return 0
        edges = 0
        base = pos
        for offset, col_name in enumerate(hint):
            if target_table is None:
                break
            tgt_col = (target_cols[base + offset]
                       if target_cols and base + offset < len(target_cols)
                       else col_name)
            tgt_ref = self._table_ref(target_table)
            self._ensure_column_node(doc, tgt_ref, tgt_col)
            self._ensure_column_node(doc, ref, col_name)
            doc.column_lineage.append(ColumnLineageEdge(
                id=f"column-lineage:{sv_id}:b{branch}:star:{base + offset}:{tgt_col}",
                lineage_group_id=f"group:{sv_id}:b{branch}:star:{base + offset}",
                source_column_ids=[column_id(
                    self.catalog, self.environment,
                    ref[1], ref[2], col_name)],
                target_column_id=column_id(
                    self.catalog, self.environment,
                    tgt_ref[1], tgt_ref[2], tgt_col),
                relation_type=RelationType.DIRECT,
                expression=col_name,
                process_id=proc_id, sql_version_id=sv_id,
            ))
            edges += 1
        return edges

    # ==================== 控制依赖 ====================

    def _dependency_lineage(self, scope: Scope, statement: exp.Expression,
                            target_table: Optional[exp.Table],
                            proc_id: str, sv_id: str, stmt_index: int,
                            static_partitions: Dict[str, str],
                            doc: LineageDocument, branch: int = 0) -> None:
        if target_table is None:
            return
        tgt_ref = self._table_ref(target_table)
        target_table_id = make_table_id(
            self.catalog, self.environment, tgt_ref[1], tgt_ref[2])
        seq = 0  # 分支内序号，保证依赖边 ID 唯一（UNION 多分支/同列多条件）

        def emit(condition: exp.Expression, dtype: DependencyType) -> None:
            nonlocal seq
            # 窗口 partition_by 等参数在 sqlglot 中是列表，逐项展开
            conditions = condition if isinstance(condition, list) else [condition]
            for cond in conditions:
                if cond is None:
                    continue
                for col in cond.find_all(exp.Column):
                    resolved, _ = self._resolve_column(col, scope)
                    for db, tbl, name in resolved:
                        seq += 1
                        self._ensure_table_node(doc, (self.catalog, db, tbl))
                        self._ensure_column_node(doc, (self.catalog, db, tbl), name)
                        doc.dependency_lineage.append(DependencyEdge(
                            id=(f"dependency:{sv_id}:b{branch}:{seq}:"
                                f"{dtype.value}:{db}.{tbl}.{name}"),
                            source_column_id=column_id(
                                self.catalog, self.environment, db, tbl, name),
                            target_table_id=target_table_id,
                            dependency_type=dtype,
                            expression=cond.sql(dialect="hive")[:500],
                            process_id=proc_id,
                        ))

        for join in scope.expression.find_all(exp.Join):
            if join.args.get("on") is not None:
                emit(join.args["on"], DependencyType.JOIN_KEY)
        where = scope.expression.args.get("where")
        if where is not None:
            emit(where, DependencyType.FILTER)
        having = scope.expression.args.get("having")
        if having is not None:
            emit(having, DependencyType.HAVING)
        group = scope.expression.args.get("group")
        if group is not None:
            emit(group, DependencyType.GROUP_BY)
        for window in scope.expression.find_all(exp.Window):
            partition = window.args.get("partition_by")
            if partition is not None:
                emit(partition, DependencyType.WINDOW_PARTITION)
            order = window.args.get("order")
            if order is not None:
                emit(order, DependencyType.WINDOW_ORDER)
        # 静态分区值（§6.4 分区字段区分）：语句级，多分支只在首分支登记一次
        if branch == 0:
            for part_col, part_val in static_partitions.items():
                doc.dependency_lineage.append(DependencyEdge(
                    id=f"dependency:{sv_id}:STATIC_PARTITION:{part_col}",
                    source_column_id=column_id(
                        self.catalog, self.environment,
                        tgt_ref[1], tgt_ref[2], part_col),
                    target_table_id=target_table_id,
                    dependency_type=DependencyType.PARTITION_FILTER,
                    expression=f"{part_col}={part_val}",
                    process_id=proc_id,
                ))
                self._ensure_column_node(doc, tgt_ref, part_col)

    # ==================== 表达式工具 ====================

    @staticmethod
    def _projections(scope: Scope, statement: exp.Expression
                     ) -> List[exp.Expression]:
        select = scope.expression
        if not isinstance(select, exp.Select):
            return []
        return list(select.expressions)

    def _explicit_target_columns(self, statement: exp.Expression
                                 ) -> Optional[List[str]]:
        """INSERT 显式目标字段列表。"""
        if not isinstance(statement, exp.Insert):
            return None
        # 显式目标字段列表：sqlglot 解析为 Schema 内的 Identifier/Column
        this = statement.this
        if isinstance(this, exp.Schema):
            cols = [e.name for e in this.expressions
                    if isinstance(e, (exp.Column, exp.Identifier))]
            if cols:
                return cols
        columns = statement.args.get("columns")
        if isinstance(columns, list) and columns:
            return [c.name for c in columns if isinstance(c, exp.Column)]
        return None

    @staticmethod
    def _classify(proj: exp.Expression) -> RelationType:
        """表达式分类（§6.5）。聚合 > CASE > CAST > 窗口 > 常量 > UDF > 其它。"""
        node = proj.unalias()
        if isinstance(node, exp.Column):
            return RelationType.DIRECT
        if node.find(exp.Case):
            return RelationType.CONDITIONAL
        if isinstance(node, exp.Cast) or node.find(exp.Cast) and not any(
            isinstance(n, (exp.AggFunc, exp.Case, exp.Window))
            for n in node.walk()
        ):
            return RelationType.CAST
        if node.find(exp.Window):
            return RelationType.WINDOW
        if isinstance(node, exp.Anonymous):
            return RelationType.UDF
        if node.find(exp.AggFunc):
            agg = node.find(exp.AggFunc)
            if isinstance(agg, exp.Anonymous) and agg.name.upper() not in _AGGREGATES:
                return RelationType.UDF
            return RelationType.AGGREGATION
        if isinstance(node, exp.Literal):
            return RelationType.CONSTANT
        if node.find(exp.Anonymous):
            return RelationType.UDF
        if isinstance(node, exp.Binary) or node.find(exp.Binary):
            return RelationType.EXPRESSION
        if node.find(exp.Column):
            return RelationType.EXPRESSION
        if isinstance(node, exp.Literal) or isinstance(node, exp.Boolean):
            return RelationType.CONSTANT
        return RelationType.UNKNOWN

    # ==================== 列解析（作用域穿透 + 消歧） ====================

    def _resolve_expression_columns(self, proj: exp.Expression,
                                      scope: Scope
                                      ) -> Tuple[List[Tuple[str, str, str]], List[str]]:
        """解析投影表达式里的物理源字段；歧义时返回错误消息列表且不连边。"""
        sources: List[Tuple[str, str, str]] = []
        unresolved: List[str] = []
        for col in proj.find_all(exp.Column):
            resolved, errors = self._resolve_column(col, scope)
            sources.extend(resolved)
            unresolved.extend(errors)
        # 去重保序
        seen: Set[Tuple[str, str, str]] = set()
        unique = [s for s in sources if not (s in seen or seen.add(s))]
        return unique, unresolved

    def _resolve_column(self, col: exp.Column, scope: Scope
                        ) -> Tuple[List[Tuple[str, str, str]], List[str]]:
        qualifier = col.table or ""
        if qualifier:
            source = scope.sources.get(qualifier)
            if isinstance(source, exp.Table):
                return [(source.db or "default", source.name, col.name)], []
            if isinstance(source, Scope):
                return self._resolve_through_scope(col.name, source)
            return [], [f"未知表别名 {qualifier!r}"]

        # 未限定字段：当前作用域实际 FROM/JOIN 的源里唯一才可解析。
        # 注意：sqlglot 的 CTE 作用域会把兄弟 CTE 也挂进 sources（供引用），
        # 直接遍历全部 sources 会把兄弟 CTE 的同名列误判为歧义（§6.4）
        candidates: List[Tuple[str, str, str]] = []
        for key in self._from_source_keys(scope):
            source = scope.sources[key]
            if isinstance(source, exp.Table):
                hint = self._hint_columns(source)
                if hint is not None:
                    if col.name in hint:
                        candidates.append(
                            (source.db or "default", source.name, col.name))
                else:
                    candidates.append((source.db or "default", source.name, col.name))
            elif isinstance(source, Scope):
                found, _ = self._resolve_through_scope(col.name, source, quiet=True)
                candidates.extend(found)
        unique: List[Tuple[str, str, str]] = []
        seen: Set[Tuple[str, str, str]] = set()
        for c in candidates:
            if c not in seen:
                seen.add(c)
                unique.append(c)
        if len(unique) == 1:
            return unique, []
        if len(unique) > 1:
            tables = sorted({f"{db}.{t}" for db, t, _ in unique})
            return [], [
                f"未限定字段 {col.name!r} 在多个输入表存在："
                f"{', '.join(tables)}，无法确定来源"
            ]
        return [], [f"未限定字段 {col.name!r} 无法解析到任何输入表"]

    @staticmethod
    def _from_source_keys(scope: Scope) -> List[str]:
        """当前 SELECT 实际 FROM/JOIN 引用的 source 键（剔除继承的兄弟 CTE）。

        取不到 FROM 信息时回退为全部 sources（保守，不丢解析能力）。
        """
        select = scope.expression
        if not isinstance(select, exp.Select):
            return list(scope.sources)

        def key_of(node: exp.Expression) -> str:
            return getattr(node, "alias", None) or getattr(node, "name", "") or ""

        keys: List[str] = []
        from_ = select.args.get("from_")
        if from_ is not None and from_.this is not None:
            keys.append(key_of(from_.this))
        for join in select.args.get("joins") or []:
            if join.this is not None:
                keys.append(key_of(join.this))
        resolved = [k for k in keys if k in scope.sources]
        return resolved or list(scope.sources)

    def _resolve_through_scope(self, name: str, scope: Scope, quiet: bool = False
                               ) -> Tuple[List[Tuple[str, str, str]], List[str]]:
        """穿透 CTE/子查询：按输出列名/别名找到内部表达式再递归。"""
        select = scope.expression
        if not isinstance(select, exp.Select):
            return [], [] if quiet else [f"无法穿透非 SELECT 作用域 {name!r}"]
        for proj in select.expressions:
            out_name = proj.alias_or_name
            if out_name != name:
                continue
            if isinstance(proj, exp.Star):
                # CTE 内 *：继续向下穿透
                nested: List[Tuple[str, str, str]] = []
                for s in scope.sources.values():
                    if isinstance(s, Scope):
                        found, _ = self._resolve_through_scope(name, s, quiet=True)
                        nested.extend(found)
                    elif isinstance(s, exp.Table):
                        hint = self._hint_columns(s)
                        if hint is None or name in hint:
                            nested.append((s.db or "default", s.name, name))
                return nested, []
            return self._resolve_expression_columns(proj, scope)
        return [], [] if quiet else [f"作用域中不存在输出列 {name!r}"]

    # ==================== 表/列节点 ====================

    def _table_ref(self, table: exp.Table) -> Tuple[str, str, str]:
        """(catalog, database, table) — catalog 缺省用解析器默认。"""
        return (table.catalog or self.catalog,
                table.db or "default", table.name)

    def _hint_columns(self, table: exp.Table) -> Optional[Dict[str, str]]:
        """已知 Schema 提示：显式 hint 与同脚本 DDL 沉淀，三级键查找。"""
        db, name = table.db or "default", table.name
        keys = (
            f"{table.catalog or self.catalog}.{self.environment}.{db}.{name}",
            f"{db}.{name}", name,
        )
        for key in keys:
            if key in self.schema_hint:
                return self.schema_hint[key]
            if key in self._runtime_hints:
                return self._runtime_hints[key]
        return None

    @staticmethod
    def _ensure_table_node(doc: LineageDocument, ref: Tuple[str, str, str]) -> None:
        catalog, db, name = ref
        tid = make_table_id(catalog, doc.metadata.environment, db, name)
        if tid not in doc.table_index():
            doc.tables.append(TableNode(
                id=tid,
                qualified_name=f"{catalog}.{doc.metadata.environment}.{db}.{name}",
                catalog=catalog, environment=doc.metadata.environment,
                database=db, name=name,
            ))

    def _ensure_column_node(self, doc: LineageDocument,
                            ref: Tuple[str, str, str], column: str) -> None:
        catalog, db, name = ref
        tid = make_table_id(catalog, self.environment, db, name)
        table = doc.table_index().get(tid)
        if table is None:
            self._ensure_table_node(doc, ref)
            table = doc.table_index()[tid]
        cid = column_id(catalog, self.environment, db, name, column)
        if cid not in {c.id for c in table.columns}:
            hint = self.schema_hint.get(
                f"{catalog}.{self.environment}.{db}.{name}"
            ) or self.schema_hint.get(f"{db}.{name}") or self.schema_hint.get(
                name
            ) or self._runtime_hints.get(
                f"{catalog}.{self.environment}.{db}.{name}"
            ) or self._runtime_hints.get(f"{db}.{name}") or self._runtime_hints.get(
                name
            )
            table.columns.append(ColumnNode(
                id=cid, name=column,
                data_type=hint.get(column) if hint else None,
                ordinal_position=len(table.columns) + 1,
            ))

    # ==================== Hash ====================

    @staticmethod
    def _sql_hash(statement: exp.Expression) -> str:
        """SQL 规范化 Hash（§10.1）：保留语义内容，不删过滤/字段顺序。"""
        normalized = statement.sql(dialect="hive", normalize=True)
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _safe_parse(sql_text: str) -> Optional[List[exp.Expression]]:
        try:
            statements = sqlglot.parse(sql_text, read="hive")
        except Exception as exc:
            logger.warning(f"Hive SQL 解析失败：{exc}")
            return None
        return [s for s in statements if s is not None]
