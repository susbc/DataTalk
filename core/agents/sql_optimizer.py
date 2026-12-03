"""SQL Optimization Agent：SQL 性能分析、问题诊断与优化。

核心能力：
- 基于 sqlglot AST 的静态性能问题检测。
- 结合 Neo4j Schema、表关系、分区字段进行上下文感知分析。
- LLM 驱动优化建议与优化后 SQL 生成。
- 业务语义一致性检查：不仅对比 AST 结构，还提取语义特征进行等价验证。
- 静态校验：sqlglot + SQLFluff。

约束：
- 没有执行计划或真实性能数据时，不允许编造耗时、扫描量和性能提升百分比。
- 不得将 AST 结构变化作为 SQL 结果等价的证明。
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Set

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger

from core.live_db import LIVE_DB_DIALECTS, parse_live_target
from core.metadata.models import MetadataSource
from core.metadata.service import MetadataServiceError

from ..utils.log_sanitizer import log_safe_exception
from .base import AgentInput, BaseAgent
from .prompts.sql_optimizer import (
    SQL_OPTIMIZATION_HUMAN_PROMPT,
    SQL_OPTIMIZATION_SYSTEM_PROMPT,
)
from .response import AgentResponse, AgentStatus, Artifact


@dataclass
class SQLIssue:
    """SQL 性能问题。"""

    type: str
    severity: str  # high / medium / low
    description: str
    location: str = ""
    suggestion: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SQLChange:
    """优化修改点。"""

    type: str
    description: str
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SemanticSignature:
    """SQL 语义特征签名，用于业务语义一致性检查。

    仅提取影响查询结果集的关键语义要素，不依赖 AST 结构完全相等。
    """

    tables: Set[str] = field(default_factory=set)
    columns: Set[str] = field(default_factory=set)
    joins: Set[str] = field(default_factory=set)  # 规范化 JOIN 条件
    filters: Set[str] = field(default_factory=set)  # WHERE 条件
    group_by: Set[str] = field(default_factory=set)
    aggregations: Set[str] = field(default_factory=set)
    having: Set[str] = field(default_factory=set)
    order_by: Set[str] = field(default_factory=set)
    limit: Optional[str] = None
    distinct: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tables": sorted(self.tables),
            "columns": sorted(self.columns),
            "joins": sorted(self.joins),
            "filters": sorted(self.filters),
            "group_by": sorted(self.group_by),
            "aggregations": sorted(self.aggregations),
            "having": sorted(self.having),
            "order_by": sorted(self.order_by),
            "limit": self.limit,
            "distinct": self.distinct,
        }

    def diff(self, other: "SemanticSignature") -> Dict[str, Any]:
        """对比两个语义签名，返回差异项。"""
        differences = {}
        for key in [
            "tables", "columns", "joins", "filters", "group_by",
            "aggregations", "having", "order_by",
        ]:
            before = getattr(self, key)
            after = getattr(other, key)
            if before != after:
                differences[key] = {
                    "removed": sorted(before - after),
                    "added": sorted(after - before),
                }
        if self.limit != other.limit:
            differences["limit"] = {"before": self.limit, "after": other.limit}
        if self.distinct != other.distinct:
            differences["distinct"] = {"before": self.distinct, "after": other.distinct}
        return differences


class SQLOptimizationAgent(BaseAgent):
    """SQL 优化 Agent。"""

    name = "sql_optimization_agent"
    supported_intents = ("sql_optimize",)

    def execute(self, agent_input: AgentInput) -> AgentResponse:
        params = agent_input.parameters or {}
        sql = self._resolve_sql(agent_input, params)
        if not sql:
            return AgentResponse.clarify_response(
                conversation_id=agent_input.conversation_id,
                message_id=agent_input.message_id,
                question="请提供需要优化的 SQL，或确认是否优化刚才生成的 SQL。",
                intent=agent_input.intent,
                agent=self.name,
            )

        dialect = self._resolve_dialect(agent_input, params)
        optimization_goal = params.get("optimization_goal") or agent_input.user_query
        explain_info = params.get("explain_plan") or ""

        try:
            # 1. 静态分析
            static_issues = self._analyze_sql(sql, dialect)

            # 2. 获取 Schema 上下文
            schema_info, live_schema_used = self._get_schema_context(agent_input, params)

            # 3. LLM 优化
            llm_result = self._llm_optimize(
                sql=sql,
                dialect=dialect,
                schema_info=schema_info,
                explain_info=explain_info,
                optimization_goal=optimization_goal,
                static_issues=static_issues,
            )

            optimized_sql = llm_result.get("optimized_sql") or sql
            llm_issues = self._parse_issues(llm_result.get("issues"))
            changes = self._parse_changes(llm_result.get("changes"))

            # 4. 业务语义一致性检查
            semantic_check = self._check_semantic_equivalence(sql, optimized_sql, dialect)

            # 5. 静态校验优化后的 SQL
            validation = self._validate_optimized_sql(optimized_sql, dialect)

            # 6. 构建响应
            return self._build_response(
                agent_input=agent_input,
                original_sql=sql,
                optimized_sql=optimized_sql,
                dialect=dialect,
                static_issues=static_issues,
                llm_issues=llm_issues,
                changes=changes,
                llm_result=llm_result,
                semantic_check=semantic_check,
                validation=validation,
                live_schema_used=live_schema_used,
            )

        except MetadataServiceError as exc:
            return self._error(agent_input, str(exc))
        except Exception as exc:
            log_safe_exception("sql_optimization", exc, fingerprint_source=sql)
            return self._error(
                agent_input,
                f"SQL 优化失败：{type(exc).__name__}",
                content="SQL 优化暂时不可用，请稍后重试。",
            )

    # ==================== SQL 解析与静态分析 ====================

    def _analyze_sql(self, sql: str, dialect: str) -> List[SQLIssue]:
        """基于 sqlglot AST 的静态性能问题检测。"""
        issues: List[SQLIssue] = []
        try:
            import sqlglot

            parsed = sqlglot.parse_one(sql, read=self._parse_dialect(dialect))
        except Exception as exc:
            logger.warning(f"SQL 解析失败，使用启发式分析：{exc}")
            return self._heuristic_analysis(sql)

        # 1. SELECT * 检测
        if self._has_select_star(parsed):
            issues.append(SQLIssue(
                type="select_star",
                severity="medium",
                description="使用 SELECT * 会读取不必要的字段，增加 IO 和网络传输开销",
                location="SELECT 子句",
                suggestion="明确列出需要的字段，避免读取不必要的数据",
            ))

        # 2. 缺少分区过滤检测
        partition_issues = self._detect_missing_partition_filter(parsed)
        issues.extend(partition_issues)

        # 3. 子查询检测
        subquery_count = self._count_subqueries(parsed)
        if subquery_count > 0:
            issues.append(SQLIssue(
                type="subquery",
                severity="medium",
                description=f"检测到 {subquery_count} 个子查询，部分场景可改写为 JOIN 或 CTE 以提升性能",
                location="FROM/WHERE 子句",
                suggestion="评估是否可将相关子查询改写为 JOIN，或将非相关子查询提取为 CTE",
            ))

        # 4. DISTINCT 使用检测
        if self._has_distinct(parsed):
            issues.append(SQLIssue(
                type="distinct",
                severity="low",
                description="DISTINCT 会触发去重操作，可能涉及全量数据排序或哈希",
                location="SELECT 子句",
                suggestion="确认是否业务上必须去重；如仅因 JOIN 产生重复行，可优化 JOIN 条件",
            ))

        # 5. 大表 JOIN 风险
        join_count = self._count_joins(parsed)
        if join_count >= 3:
            issues.append(SQLIssue(
                type="large_join",
                severity="high",
                description=f"检测到 {join_count} 个 JOIN，多表关联可能导致数据量膨胀和性能下降",
                location="FROM 子句",
                suggestion="检查 JOIN 顺序，优先过滤数据量小的表；确认 JOIN 条件是否使用索引字段",
            ))

        # 6. 无过滤条件的全表扫描风险
        if not self._has_where_clause(parsed) and not self._has_limit(parsed):
            issues.append(SQLIssue(
                type="full_table_scan",
                severity="high",
                description="查询缺少 WHERE 过滤条件和 LIMIT，可能存在全表扫描风险",
                location="WHERE 子句",
                suggestion="添加适当的过滤条件或 LIMIT，避免全表扫描",
            ))

        # 7. ORDER BY 无 LIMIT 检测
        if self._has_order_by(parsed) and not self._has_limit(parsed):
            issues.append(SQLIssue(
                type="order_by_without_limit",
                severity="medium",
                description="ORDER BY 缺少 LIMIT，可能对大量数据进行全量排序",
                location="ORDER BY 子句",
                suggestion="如业务允许，添加 LIMIT 限制返回行数",
            ))

        # 8. 重复扫描检测（同一表出现多次）
        repeated_tables = self._detect_repeated_tables(parsed)
        for table in repeated_tables:
            issues.append(SQLIssue(
                type="repeated_scan",
                severity="medium",
                description=f"表 {table} 在查询中被多次引用，可能导致重复扫描",
                location="FROM/JOIN 子句",
                suggestion="评估是否可通过 CTE 或临时结果复用减少重复扫描",
            ))

        return issues

    def _heuristic_analysis(self, sql: str) -> List[SQLIssue]:
        """SQL 解析失败时的启发式分析。"""
        issues = []
        sql_upper = sql.upper()

        if re.search(r"SELECT\s+\*", sql_upper):
            issues.append(SQLIssue(
                type="select_star",
                severity="medium",
                description="使用 SELECT * 会读取不必要的字段",
                suggestion="明确列出需要的字段",
            ))

        if "WHERE" not in sql_upper and "LIMIT" not in sql_upper:
            issues.append(SQLIssue(
                type="full_table_scan",
                severity="high",
                description="查询缺少 WHERE 过滤条件和 LIMIT，可能存在全表扫描风险",
                suggestion="添加过滤条件或 LIMIT",
            ))

        join_count = len(re.findall(r"\bJOIN\b", sql_upper))
        if join_count >= 3:
            issues.append(SQLIssue(
                type="large_join",
                severity="high",
                description=f"检测到 {join_count} 个 JOIN，多表关联可能导致性能下降",
                suggestion="检查 JOIN 顺序和条件",
            ))

        return issues

    # ==================== AST 检测辅助 ====================

    @staticmethod
    def _has_select_star(parsed) -> bool:
        from sqlglot import expressions as exp
        for select in parsed.find_all(exp.Select):
            for projection in select.expressions:
                if isinstance(projection, exp.Star):
                    return True
        return False

    @staticmethod
    def _detect_missing_partition_filter(parsed) -> List[SQLIssue]:
        # 当前实现为通用检测，具体分区字段需结合 Schema 信息进一步判断
        # 这里仅检测是否包含明显的分区字段过滤（如 dt、date、ds 等）
        issues = []
        from sqlglot import expressions as exp

        partition_keywords = {"dt", "ds", "date", "partition_date", "part_dt"}
        where_columns = set()
        for where in parsed.find_all(exp.Where):
            for column in where.find_all(exp.Column):
                where_columns.add(column.name.lower())

        # 如果查询涉及表但没有 WHERE，在静态分析中已单独报告
        # 这里检测是否使用了常见分区字段
        if where_columns and not any(k in where_columns for k in partition_keywords):
            # 不直接报告，因为并非所有表都有分区字段；由 Schema 上下文进一步判断
            pass
        return issues

    @staticmethod
    def _count_subqueries(parsed) -> int:
        from sqlglot import expressions as exp
        return len(list(parsed.find_all(exp.Subquery)))

    @staticmethod
    def _has_distinct(parsed) -> bool:
        from sqlglot import expressions as exp
        for select in parsed.find_all(exp.Select):
            if select.args.get("distinct"):
                return True
        return False

    @staticmethod
    def _count_joins(parsed) -> int:
        from sqlglot import expressions as exp
        return len(list(parsed.find_all(exp.Join)))

    @staticmethod
    def _has_where_clause(parsed) -> bool:
        from sqlglot import expressions as exp
        return any(True for _ in parsed.find_all(exp.Where))

    @staticmethod
    def _has_limit(parsed) -> bool:
        from sqlglot import expressions as exp
        return any(True for _ in parsed.find_all(exp.Limit))

    @staticmethod
    def _has_order_by(parsed) -> bool:
        from sqlglot import expressions as exp
        return any(True for _ in parsed.find_all(exp.Order))

    @staticmethod
    def _detect_repeated_tables(parsed) -> List[str]:
        from sqlglot import expressions as exp
        table_counts: Dict[str, int] = {}
        for table in parsed.find_all(exp.Table):
            name = table.name
            table_counts[name] = table_counts.get(name, 0) + 1
        return [name for name, count in table_counts.items() if count > 1]

    # ==================== Schema 上下文 ====================

    def _get_schema_context(self, agent_input: AgentInput, params: Dict[str, Any]) -> tuple[str, bool]:
        """获取 Schema 上下文，用于 LLM 优化分析。"""
        metadata_service = getattr(self.context, "metadata_service", None)
        sql = self._resolve_sql(agent_input, params) or ""
        database_id = self._resolve_database_id(agent_input, params)
        live_target = parse_live_target(database_id)
        if live_target:
            return self._get_live_schema_context(metadata_service, database_id, sql, live_target[0])
        if metadata_service is None:
            return "Schema 信息不可用", False

        tables = self._extract_table_names_from_sql(sql)
        if not tables:
            return "未识别到具体表名", False

        lines = []
        for table in tables[:5]:
            try:
                result = metadata_service.get_table_schema(database_id, table)
                if result.data:
                    schema = result.data
                    lines.append(f"表 {table}：")
                    if schema.table.comment:
                        lines.append(f"  注释：{schema.table.comment}")
                    if schema.table.partition_keys:
                        lines.append(f"  分区字段：{', '.join(schema.table.partition_keys)}")
                    for col in schema.columns[:20]:
                        pk = "PRIMARY KEY" if col.is_primary_key else ""
                        lines.append(f"  - {col.name}: {col.data_type} {pk} {col.comment or ''}")
            except Exception as exc:
                logger.warning(f"获取表 {table} Schema 失败：{exc}")

        # 表关系
        try:
            relations_result = metadata_service.get_table_relations(tables[0])
            if relations_result.data:
                lines.append("\n表关系：")
                for rel in relations_result.data[:10]:
                    lines.append(
                        f"  {rel.from_table}.{rel.from_column} = {rel.to_table}.{rel.to_column}"
                        f" (weight={rel.weight})"
                    )
        except Exception:
            pass

        return "\n".join(lines) if lines else "Schema 信息不可用", False

    def _get_live_schema_context(self, metadata_service, database_id: str, sql: str, dialect: str) -> tuple[str, bool]:
        import sqlglot
        from sqlglot import exp

        if metadata_service is None:
            raise MetadataServiceError("无法读取所选活体数据库的实时结构，请检查连接后重试。")
        try:
            statement = sqlglot.parse_one(sql, read=self._parse_dialect(dialect))
        except sqlglot.errors.ParseError:
            raise MetadataServiceError("SQL 无法按所选数据库方言解析，请核对后重试。") from None
        cte_names = {cte.alias_or_name.casefold() for cte in statement.find_all(exp.CTE)}
        tables = list(dict.fromkeys(
            ".".join(part.name for part in table.parts)
            for table in statement.find_all(exp.Table)
            if table.name and (table.db or table.catalog or table.name.casefold() not in cte_names)
        ))
        if not tables:
            return "此语句不引用需要读取结构的数据库表。", False
        if len(tables) > 10:
            raise MetadataServiceError("单次优化最多核对 10 张活体数据库表，请先缩减查询范围。")

        lines = ["Schema 来源：所选活体数据库的实时表结构。"]
        for table in tables:
            result = metadata_service.get_table_schema(database_id, table)
            if (
                result.data is None or result.source_info.source != MetadataSource.LIVE_DB
                or not result.source_info.is_complete
            ):
                raise MetadataServiceError("无法确认 SQL 引用的表均存在于所选活体数据库，请检查表名和连接。")
            lines.append(f"表 {table}：")
            for col in result.data.columns[:30]:
                pk = "PRIMARY KEY" if col.is_primary_key else ""
                lines.append(f"  - {col.name}: {col.data_type} {pk} {col.comment or ''}")
        return "\n".join(lines), True

    @staticmethod
    def _resolve_database_id(agent_input: AgentInput, params: Dict[str, Any]):
        return (
            params.get("database_connection") or params.get("database_id")
            or (agent_input.context.get("current_task") or {}).get("database_connection_id")
        )

    @staticmethod
    def _extract_table_names_from_sql(sql: str) -> List[str]:
        try:
            import sqlglot
            from sqlglot import expressions as exp

            parsed = sqlglot.parse_one(sql)
            tables = []
            for table in parsed.find_all(exp.Table):
                if table.name and table.name not in tables:
                    tables.append(table.name)
            return tables[:10]
        except Exception:
            # 启发式提取
            matches = re.findall(r"\bFROM\s+([a-zA-Z_][a-zA-Z0-9_.]*)", sql, re.IGNORECASE)
            return list(dict.fromkeys(matches))[:10]

    # ==================== LLM 优化 ====================

    def _llm_optimize(
        self,
        *,
        sql: str,
        dialect: str,
        schema_info: str,
        explain_info: str,
        optimization_goal: str,
        static_issues: List[SQLIssue],
    ) -> Dict[str, Any]:
        """调用 LLM 生成优化建议。"""
        llm = getattr(self.context, "llm", None)
        if llm is None:
            # LLM 不可用时，仅返回静态分析结果
            return {
                "issues": [issue.to_dict() for issue in static_issues],
                "optimized_sql": sql,
                "changes": [],
                "expected_benefit": "LLM 不可用，仅提供静态分析建议",
                "requires_validation": ["所有优化建议需人工评估"],
                "semantic_equivalence_note": "未修改 SQL",
            }

        issues_text = "\n".join(
            f"- [{i.severity}] {i.type}: {i.description}" for i in static_issues
        ) or "无"

        prompt = SQL_OPTIMIZATION_HUMAN_PROMPT.format(
            sql=sql,
            dialect=dialect,
            schema_info=schema_info,
            explain_info=explain_info or "（未提供执行计划）",
            optimization_goal=optimization_goal,
        )
        prompt += f"\n\n静态分析已识别的问题：\n{issues_text}"

        try:
            response = llm.invoke([
                SystemMessage(content=SQL_OPTIMIZATION_SYSTEM_PROMPT),
                HumanMessage(content=prompt),
            ])
            return self._extract_json(response.content or "")
        except Exception as exc:
            log_safe_exception("sql_optimization_llm", exc, fingerprint_source=sql)
            return {
                "issues": [issue.to_dict() for issue in static_issues],
                "optimized_sql": sql,
                "changes": [],
                "expected_benefit": "LLM 调用失败，仅提供静态分析建议",
                "requires_validation": ["所有优化建议需人工评估"],
                "semantic_equivalence_note": "未修改 SQL",
            }

    @staticmethod
    def _extract_json(text: str) -> Dict[str, Any]:
        if not text:
            raise ValueError("LLM 返回空内容")
        match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        if match:
            candidate = match.group(1)
        else:
            start = text.find("{")
            end = text.rfind("}")
            if start == -1 or end == -1 or end <= start:
                raise ValueError("LLM 输出中未找到 JSON 对象")
            candidate = text[start : end + 1]
        payload = json.loads(candidate)
        if not isinstance(payload, dict):
            raise ValueError("优化结果不是 JSON 对象")
        return payload

    @staticmethod
    def _parse_issues(raw_issues: Any) -> List[SQLIssue]:
        issues = []
        for item in raw_issues or []:
            if isinstance(item, dict):
                issues.append(SQLIssue(
                    type=str(item.get("type") or "unknown"),
                    severity=str(item.get("severity") or "medium"),
                    description=str(item.get("description") or ""),
                    location=str(item.get("location") or ""),
                    suggestion=str(item.get("suggestion") or ""),
                ))
        return issues

    @staticmethod
    def _parse_changes(raw_changes: Any) -> List[SQLChange]:
        changes = []
        for item in raw_changes or []:
            if isinstance(item, dict):
                changes.append(SQLChange(
                    type=str(item.get("type") or "unknown"),
                    description=str(item.get("description") or ""),
                    reason=str(item.get("reason") or ""),
                ))
        return changes

    # ==================== 业务语义一致性检查 ====================

    def _check_semantic_equivalence(
        self, original_sql: str, optimized_sql: str, dialect: str
    ) -> Dict[str, Any]:
        """检查优化前后 SQL 的业务语义一致性。

        不仅对比 AST 结构，还提取语义特征签名进行对比：
        - 查询的表、字段
        - JOIN 条件
        - WHERE 过滤条件
        - GROUP BY / 聚合 / HAVING
        - ORDER BY / LIMIT / DISTINCT

        如果语义特征发生变化，明确标注差异并给出风险警告。
        """
        if original_sql.strip() == optimized_sql.strip():
            return {
                "equivalent": True,
                "risk_level": "none",
                "differences": {},
                "note": "SQL 未修改",
            }

        try:
            original_sig = self._extract_semantic_signature(original_sql, dialect)
            optimized_sig = self._extract_semantic_signature(optimized_sql, dialect)
            differences = original_sig.diff(optimized_sig)

            if not differences:
                return {
                    "equivalent": True,
                    "risk_level": "low",
                    "differences": {},
                    "note": "语义特征一致，仅结构或写法优化",
                    "original_signature": original_sig.to_dict(),
                    "optimized_signature": optimized_sig.to_dict(),
                }

            # 评估风险等级
            high_risk_keys = {"tables", "filters", "joins", "aggregations", "group_by", "having", "limit", "distinct"}
            medium_risk_keys = {"columns", "order_by"}
            risk_level = "low"
            if any(key in differences for key in high_risk_keys):
                risk_level = "high"
            elif any(key in differences for key in medium_risk_keys):
                risk_level = "medium"

            return {
                "equivalent": False,
                "risk_level": risk_level,
                "differences": differences,
                "note": (
                    "检测到语义特征差异，优化后的 SQL 可能改变查询结果。"
                    "请人工确认这些修改是否符合业务预期。"
                ),
                "original_signature": original_sig.to_dict(),
                "optimized_signature": optimized_sig.to_dict(),
            }

        except Exception as exc:
            logger.warning(f"语义一致性检查失败：{exc}")
            return {
                "equivalent": False,
                "risk_level": "unknown",
                "differences": {},
                "note": f"语义一致性检查失败：{type(exc).__name__}，请人工对比优化前后 SQL",
            }

    def _extract_semantic_signature(self, sql: str, dialect: str) -> SemanticSignature:
        """提取 SQL 语义特征签名。"""
        import sqlglot
        from sqlglot import expressions as exp

        parsed = sqlglot.parse_one(sql, read=self._parse_dialect(dialect))
        sig = SemanticSignature()

        # 表
        for table in parsed.find_all(exp.Table):
            if table.name:
                sig.tables.add(table.name.lower())

        # 字段
        for column in parsed.find_all(exp.Column):
            if column.name:
                sig.columns.add(column.name.lower())

        # JOIN 条件（规范化）
        for join in parsed.find_all(exp.Join):
            join_desc = self._normalize_join(join)
            if join_desc:
                sig.joins.add(join_desc)

        # WHERE 条件（规范化文本）
        for where in parsed.find_all(exp.Where):
            condition = self._normalize_expression(where.this)
            if condition:
                sig.filters.add(condition)

        # GROUP BY
        for group in parsed.find_all(exp.Group):
            for expr in group.expressions:
                normalized = self._normalize_expression(expr)
                if normalized:
                    sig.group_by.add(normalized)

        # 聚合函数
        for agg in parsed.find_all(exp.AggFunc):
            agg_text = self._normalize_expression(agg)
            if agg_text:
                sig.aggregations.add(agg_text)

        # HAVING
        for having in parsed.find_all(exp.Having):
            condition = self._normalize_expression(having.this)
            if condition:
                sig.having.add(condition)

        # ORDER BY
        for order in parsed.find_all(exp.Order):
            for expr in order.expressions:
                normalized = self._normalize_expression(expr)
                if normalized:
                    sig.order_by.add(normalized)

        # LIMIT
        for limit in parsed.find_all(exp.Limit):
            sig.limit = self._normalize_expression(limit.this)

        # DISTINCT
        for select in parsed.find_all(exp.Select):
            if select.args.get("distinct"):
                sig.distinct = True

        return sig

    @staticmethod
    def _normalize_join(join) -> str:
        try:
            table = join.this.sql() if hasattr(join.this, "sql") else str(join.this)
            condition = ""
            if join.args.get("on"):
                condition = join.args["on"].sql()
            join_type = join.args.get("kind") or join.args.get("side") or ""
            return f"{join_type}:{table}:{condition}".lower().replace(" ", "")
        except Exception:
            return ""

    @staticmethod
    def _normalize_expression(expr) -> str:
        try:
            if hasattr(expr, "sql"):
                return expr.sql().lower().replace(" ", "")
            return str(expr).lower().replace(" ", "")
        except Exception:
            return ""

    # ==================== 静态校验 ====================

    def _validate_optimized_sql(self, sql: str, dialect: str) -> Dict[str, Any]:
        """使用现有 SQL 校验器对优化后的 SQL 做静态校验。"""
        try:
            from core.sql.validator import SQLExecutionValidator, validate_sql

            sqlglot_dialect = self._parse_dialect(dialect)
            sqlfluff_dialect = {
                "spark": "sparksql",
                "sparksql": "sparksql",
            }.get((dialect or "").lower(), sqlglot_dialect)
            # SQLFluff 与 SQLGlot 的 Spark 方言名不同，语法与只读校验必须分别传值。
            syntax_result = validate_sql(
                sql, dialect=sqlfluff_dialect, execution_check=False
            )
            execution_result = SQLExecutionValidator(
                allow_select_only=True, dialect=sqlglot_dialect
            ).validate(sql)
            errors = (syntax_result.get("errors") or []) + (execution_result.get("errors") or [])
            warnings = (syntax_result.get("warnings") or []) + (execution_result.get("warnings") or [])
            return {
                "valid": not errors,
                "errors": list(dict.fromkeys(errors)),
                "warnings": list(dict.fromkeys(warnings)),
            }
        except Exception as exc:
            logger.warning(f"优化后 SQL 校验失败：{exc}")
            return {
                "valid": False,
                "errors": [f"校验失败：{type(exc).__name__}"],
                "warnings": [],
            }

    # ==================== 响应构建 ====================

    def _build_response(
        self,
        *,
        agent_input: AgentInput,
        original_sql: str,
        optimized_sql: str,
        dialect: str,
        static_issues: List[SQLIssue],
        llm_issues: List[SQLIssue],
        changes: List[SQLChange],
        llm_result: Dict[str, Any],
        semantic_check: Dict[str, Any],
        validation: Dict[str, Any],
        live_schema_used: bool = False,
    ) -> AgentResponse:
        # 合并问题清单（静态 + LLM，去重）
        all_issues = self._merge_issues(static_issues, llm_issues)

        # 构建内容
        content_parts = ["## SQL 优化分析报告\n"]
        content_parts.append(f"**数据库方言**：{dialect}\n")
        database_id = self._resolve_database_id(agent_input, agent_input.parameters or {})
        if live_schema_used:
            content_parts.append("**结构来源**：所选活体数据库。\n")

        if all_issues:
            content_parts.append(f"### 发现 {len(all_issues)} 个潜在问题\n")
            for issue in all_issues:
                severity_icon = {"high": "🔴", "medium": "🟡", "low": "🟢"}.get(issue.severity, "⚪")
                content_parts.append(
                    f"{severity_icon} **{issue.type}**（{issue.severity}）\n"
                    f"{issue.description}\n"
                )
                if issue.suggestion:
                    content_parts.append(f"💡 {issue.suggestion}\n")
        else:
            content_parts.append("未发现明显性能问题。\n")

        if changes:
            content_parts.append("\n### 优化修改点\n")
            for change in changes:
                content_parts.append(f"- **{change.type}**：{change.description}")
                if change.reason:
                    content_parts.append(f"  原因：{change.reason}")

        expected_benefit = llm_result.get("expected_benefit") or ""
        if expected_benefit:
            content_parts.append(f"\n### 预期收益\n{expected_benefit}")

        # 语义一致性警告
        if not semantic_check.get("equivalent"):
            risk = semantic_check.get("risk_level", "unknown")
            content_parts.append(
                f"\n### ⚠️ 语义一致性警告（风险：{risk}）\n"
                f"{semantic_check.get('note', '')}\n"
            )
            differences = semantic_check.get("differences") or {}
            if differences:
                content_parts.append("差异项：")
                for key, diff in differences.items():
                    content_parts.append(f"- {key}: {diff}")

        # 校验结果
        if not validation.get("valid"):
            content_parts.append(
                f"\n### ❌ 优化后 SQL 校验失败\n"
                f"{'; '.join(validation.get('errors', []))}"
            )

        requires_validation = llm_result.get("requires_validation") or []
        if requires_validation:
            content_parts.append("\n### 需要实际执行验证\n")
            for item in requires_validation:
                content_parts.append(f"- {item}")

        content = "\n".join(content_parts)

        # 构建 artifacts
        optimization_report = {
            "original_sql": original_sql,
            "optimized_sql": optimized_sql,
            "dialect": dialect,
            "issues": [issue.to_dict() for issue in all_issues],
            "changes": [change.to_dict() for change in changes],
            "expected_benefit": expected_benefit,
            "requires_validation": requires_validation,
            "semantic_check": semantic_check,
            "validation": validation,
        }

        # 只有通过静态校验且语义特征一致的候选才进入 SQL 执行卡片。
        # 语义特征一致仍不是结果等价证明，执行层还会重新做只读与授权校验。
        can_return_executable_sql = bool(
            optimized_sql
            and optimized_sql != original_sql
            and validation.get("valid")
            and semantic_check.get("equivalent")
            and semantic_check.get("risk_level") in {"none", "low"}
        )
        optimization_report["execution_candidate"] = can_return_executable_sql
        artifacts = [
            Artifact(type=Artifact.OPTIMIZATION_REPORT, data=optimization_report),
        ]
        if can_return_executable_sql:
            sql_data = {
                "sql": optimized_sql,
                "dialect": dialect,
                "validation": validation,
            }
            if database_id is not None:
                sql_data["database_id"] = database_id
            # 多任务场景继承上游生成 SQL 的授权上下文；执行层仍会重新授权。
            for artifact in reversed(agent_input.upstream_artifacts or []):
                if artifact.get("type") != Artifact.SQL:
                    continue
                upstream_data = artifact.get("data") or {}
                if parse_live_target(database_id) and upstream_data.get("database_id") != database_id:
                    continue
                for key in (
                    "history_id", "allowed_tables", "allowed_schemas", "user_query",
                    "semantic_version", "content_sha256",
                ):
                    if upstream_data.get(key) is not None:
                        sql_data[key] = upstream_data[key]
                break
            artifacts.append(Artifact(type=Artifact.SQL, data=sql_data))

        # 状态：语义不一致或校验失败时仍返回 completed，但附带警告
        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.COMPLETED,
            content=content,
            data=optimization_report,
            artifacts=artifacts,
            suggestions=[
                "执行优化后的 SQL 验证结果",
                "对比优化前后的执行计划",
            ] if can_return_executable_sql else ["人工核对优化候选与业务语义", "提供执行计划以进一步分析"],
            context_update={
                "task": {
                    "intent": agent_input.intent,
                    "agent": self.name,
                    "sql": optimized_sql,
                    "dialect": dialect,
                    **({"database_connection_id": database_id} if database_id is not None else {}),
                }
            },
            diagnostics={
                "static_issue_count": len(static_issues),
                "llm_issue_count": len(llm_issues),
                "semantic_equivalent": semantic_check.get("equivalent"),
                "semantic_risk": semantic_check.get("risk_level"),
                "validation_valid": validation.get("valid"),
            },
        )

    @staticmethod
    def _merge_issues(static_issues: List[SQLIssue], llm_issues: List[SQLIssue]) -> List[SQLIssue]:
        """合并静态分析与 LLM 识别的问题，按类型去重。"""
        merged = {}
        for issue in [*static_issues, *llm_issues]:
            key = issue.type
            if key not in merged:
                merged[key] = issue
            else:
                # 保留 severity 更高的
                severity_order = {"high": 3, "medium": 2, "low": 1}
                if severity_order.get(issue.severity, 0) > severity_order.get(merged[key].severity, 0):
                    merged[key] = issue
        return list(merged.values())

    # ==================== 工具方法 ====================

    @staticmethod
    def _resolve_sql(agent_input: AgentInput, params: Dict[str, Any]) -> Optional[str]:
        text = agent_input.user_query or ""
        fenced = re.search(r"```(?:sql)?\s*(.*?)```", text, re.IGNORECASE | re.DOTALL)
        if fenced and re.search(r"\b(?:SELECT|WITH)\b", fenced.group(1), re.IGNORECASE):
            explicit_sql = fenced.group(1).strip()
        else:
            match = re.search(r"\b(?:SELECT|WITH)\b[\s\S]*$", text, re.IGNORECASE)
            explicit_sql = match.group(0).strip() if match else None
        if explicit_sql and parse_live_target(agent_input.context.get("target_database_id")):
            return explicit_sql
        if params.get("sql"):
            return str(params["sql"]).strip()
        current_sql = agent_input.context.get("current_task", {}).get("sql")
        if current_sql:
            return str(current_sql).strip()
        for artifact in reversed(agent_input.upstream_artifacts or []):
            data = artifact.get("data") or {}
            if data.get("sql"):
                return str(data["sql"]).strip()
            if data.get("optimized_sql"):
                return str(data["optimized_sql"]).strip()
            if data.get("converted_sql"):
                return str(data["converted_sql"]).strip()
        return explicit_sql

    @staticmethod
    def _resolve_dialect(agent_input: AgentInput, params: Dict[str, Any]) -> str:
        return (
            params.get("source_dialect")
            or params.get("dialect")
            or agent_input.context.get("current_task", {}).get("dialect")
            or "mysql"
        )

    @staticmethod
    def _parse_dialect(dialect: str) -> str:
        """映射到 sqlglot 支持的方言名。"""
        if dialect in LIVE_DB_DIALECTS:
            return LIVE_DB_DIALECTS[dialect].parse_dialect
        mapping = {
            "sparksql": "spark",
            "spark": "spark",
            "starrocks": "mysql",  # StarRocks 兼容 MySQL 协议，sqlglot 暂用 mysql 解析
            "postgresql": "postgres",
            "postgres": "postgres",
        }
        return mapping.get((dialect or "").lower(), (dialect or "mysql").lower())
