"""Dialect Conversion Agent：基于 AST 与方言能力注册表的 SQL 转换。

流程：源/目标方言识别 → 单语句 AST 解析 → 目标能力检查 → SQLGlot
确定性转换 → 残余兼容项检查 → LLM 辅助（仅必要时）→ 目标语法校验 →
业务语义特征对比。方言转换不等于性能优化，也不构成结果等价证明。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

import sqlglot
from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger
from sqlglot import exp

from ..sql.validator import is_safe_read_query, validate_sql
from ..utils.log_sanitizer import log_safe_exception
from .base import AgentInput, BaseAgent
from .dialect_registry import (
    DEFAULT_DIALECT_REGISTRY,
    CompatibilityIssue,
    DialectCapabilityRegistry,
)
from .prompts.dialect_converter import (
    DIALECT_CONVERSION_HUMAN_PROMPT,
    DIALECT_CONVERSION_SYSTEM_PROMPT,
)
from .response import AgentResponse, AgentStatus, Artifact


class DialectConversionAgent(BaseAgent):
    """SQL 方言转换 Agent。"""

    name = "dialect_conversion_agent"
    supported_intents = ("sql_convert",)

    def __init__(
        self,
        context,
        registry: Optional[DialectCapabilityRegistry] = None,
    ):
        super().__init__(context)
        self.registry = registry or DEFAULT_DIALECT_REGISTRY

    def execute(self, agent_input: AgentInput) -> AgentResponse:
        params = agent_input.parameters or {}
        sql = self._resolve_sql(agent_input)
        if not sql:
            return AgentResponse.clarify_response(
                conversation_id=agent_input.conversation_id,
                message_id=agent_input.message_id,
                question="请提供需要转换的 SQL，或确认是否转换刚才生成的 SQL。",
                intent=agent_input.intent,
                agent=self.name,
            )

        raw_target = params.get("target_dialect")
        if not raw_target:
            return AgentResponse.clarify_response(
                conversation_id=agent_input.conversation_id,
                message_id=agent_input.message_id,
                question="请告诉我要转换成哪种数据库方言，例如 Hive、Spark SQL、MySQL、StarRocks、PostgreSQL、Oracle 或 SQLite。",
                intent=agent_input.intent,
                agent=self.name,
            )

        raw_source = (
            params.get("source_dialect")
            or params.get("dialect")
            or (agent_input.context.get("current_task") or {}).get("dialect")
        )
        if not raw_source:
            return AgentResponse.clarify_response(
                conversation_id=agent_input.conversation_id,
                message_id=agent_input.message_id,
                question="请补充源 SQL 的数据库方言；仅凭 SQL 文本无法可靠推断所有方言特性。",
                intent=agent_input.intent,
                agent=self.name,
            )

        try:
            source = self.registry.normalize(str(raw_source))
            target = self.registry.normalize(str(raw_target))
        except ValueError as exc:
            return self._error(agent_input, str(exc))

        try:
            source_tree = self._parse_single(sql, source)
        except ValueError as exc:
            return self._error(
                agent_input,
                f"源 SQL 解析失败：{exc}",
                content="无法可靠解析源 SQL，请检查语法并确认源方言。",
            )

        source_capability = self.registry.get(source)
        target_capability = self.registry.get(target)
        source_issues = self.registry.analyze(
            source_tree, target, render_dialect=source
        )

        deterministic_repairs: List[str] = []
        try:
            if source == target:
                deterministic_sql = sql.strip()
            else:
                deterministic_sql = source_tree.sql(
                    dialect=target_capability.sqlglot_name,
                    pretty=True,
                )
            deterministic_tree = self._parse_single(deterministic_sql, target)
            deterministic_tree, deterministic_repairs = self._repair_target_ast(
                deterministic_tree, target
            )
            if deterministic_repairs:
                deterministic_sql = deterministic_tree.sql(
                    dialect=target_capability.sqlglot_name,
                    pretty=True,
                )
                deterministic_tree = self._parse_single(deterministic_sql, target)
            deterministic_issues = self.registry.analyze(
                deterministic_tree, target, render_dialect=target
            )
        except Exception as exc:
            log_safe_exception("dialect_ast_conversion", exc, fingerprint_source=sql)
            return self._error(
                agent_input,
                f"AST 方言转换失败：{type(exc).__name__}",
                content="该 SQL 无法完成可靠的自动方言转换，请人工检查。",
            )

        candidate_sql = deterministic_sql
        llm_result: Dict[str, Any] = {}
        llm_attempted = False
        llm_error: Optional[str] = None

        # 只有 AST 转换后仍存在兼容问题时才调用 LLM，避免不必要的业务重写。
        if deterministic_issues and getattr(self.context, "llm", None) is not None:
            llm_attempted = True
            llm_result, llm_error = self._llm_convert(
                sql=sql,
                candidate_sql=deterministic_sql,
                source=source,
                target=target,
                issues=deterministic_issues,
                baseline=target_capability.baseline,
            )
            llm_candidate = str(llm_result.get("converted_sql") or "").strip()
            if llm_candidate:
                candidate_sql = llm_candidate

        try:
            candidate_tree = self._parse_single(candidate_sql, target)
            final_issues = self.registry.analyze(
                candidate_tree, target, render_dialect=target
            )
        except ValueError as exc:
            # 保留 AST 候选，避免 LLM 输出不可解析 SQL 时丢失可用结果。
            candidate_sql = deterministic_sql
            candidate_tree = deterministic_tree
            final_issues = deterministic_issues
            llm_error = f"LLM 候选 SQL 不可解析：{exc}"

        validation = self._validate_target_sql(candidate_sql, target)
        if candidate_sql != deterministic_sql and not validation["valid"]:
            # 宽松 AST 解析可能接受无效表达式，必须再以目标语法校验结果拦截。
            candidate_sql = deterministic_sql
            final_issues = deterministic_issues
            validation = self._validate_target_sql(candidate_sql, target)
            llm_error = "LLM 候选 SQL 未通过目标语法校验，已回退到 AST 候选"
        semantic_check = self._check_business_semantics(sql, candidate_sql, source, target)
        auto_resolved = self._auto_resolved_issues(source_issues, final_issues)
        changes = self._build_changes(llm_result, auto_resolved, source, target)
        changes.extend({
            "type": "syntax",
            "source": "日期字符串字面量与 INTERVAL 运算",
            "target": "显式 DATE/TIMESTAMP CAST 后与 INTERVAL 运算",
            "reason": repair,
            "semantic_difference": "修复 PostgreSQL 实际执行时的未定型字面量解析问题",
        } for repair in deterministic_repairs)

        fully_converted = bool(
            validation["valid"]
            and not final_issues
            and semantic_check["signature_consistent"]
        )
        conversion_status = (
            "unchanged"
            if source == target and candidate_sql.strip() == sql.strip()
            else "converted"
            if fully_converted
            else "partial"
        )

        report = {
            "source_sql": sql,
            "converted_sql": candidate_sql,
            "source_dialect": source,
            "target_dialect": target,
            "conversion_status": conversion_status,
            "method": "sqlglot_ast+llm" if llm_attempted else "sqlglot_ast",
            "changes": changes,
            "compatibility_issues": [issue.to_dict() for issue in final_issues],
            "auto_resolved_issues": [issue.to_dict() for issue in auto_resolved],
            "compatibility_notes": self._compatibility_notes(
                llm_result, target_capability.conditional_features
            ),
            "requires_validation": self._requires_validation(
                llm_result, final_issues, semantic_check
            ),
            "semantic_check": semantic_check,
            "validation": validation,
            "llm": {
                "attempted": llm_attempted,
                "error": llm_error,
            },
            "registry": {
                "version": self.registry.version,
                "source_baseline": source_capability.baseline,
                "target_baseline": target_capability.baseline,
                "coverage": "常见兼容性规则，非目标数据库完整能力证明",
            },
            # 转换结果需要在明确的目标连接上重新授权；此处不提供直接执行授权。
            "executable": False,
        }

        content = self._build_content(report)
        return AgentResponse(
            conversation_id=agent_input.conversation_id,
            message_id=agent_input.message_id,
            intent=agent_input.intent,
            agent=self.name,
            status=AgentStatus.COMPLETED,
            content=content,
            data=report,
            artifacts=[Artifact(type=Artifact.DIALECT_CONVERSION, data=report)],
            suggestions=(
                ["在目标数据库执行 EXPLAIN 并核对结果", "继续优化转换后的 SQL"]
                if conversion_status == "converted"
                else ["根据兼容性说明人工调整候选 SQL", "补充目标数据库版本后重试"]
            ),
            context_update={
                "task": {
                    "intent": agent_input.intent,
                    "agent": self.name,
                    **({"sql": candidate_sql, "dialect": target} if fully_converted else {}),
                    "source_dialect": source,
                    "target_dialect": target,
                    "conversion_status": conversion_status,
                }
            },
            diagnostics={
                "conversion_status": conversion_status,
                "source_issue_count": len(source_issues),
                "unresolved_issue_count": len(final_issues),
                "semantic_signature_consistent": semantic_check["signature_consistent"],
                "validation_valid": validation["valid"],
                "llm_attempted": llm_attempted,
                "registry_version": self.registry.version,
            },
        )

    # ==================== AST 转换与校验 ====================

    def _parse_single(self, sql: str, dialect: str) -> exp.Expression:
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("SQL 为空")
        read = self.registry.get(dialect).sqlglot_name
        try:
            statements = [item for item in sqlglot.parse(sql, read=read) if item is not None]
        except Exception as exc:
            raise ValueError(f"{type(exc).__name__}") from exc
        if len(statements) != 1:
            raise ValueError("仅支持单条 SQL 语句转换")
        statement = statements[0]
        # SQLGlot 对无法识别的文本可能宽松生成 Command；不能将其当作有效转换结果。
        if isinstance(statement, exp.Command):
            raise ValueError("SQL 不是可可靠转换的结构化语句")
        return statement

    def _repair_target_ast(
        self, statement: exp.Expression, target: str
    ) -> Tuple[exp.Expression, List[str]]:
        """修复已知的确定性目标方言问题，不做业务重构。

        SQLGlot 30.18 可能把 MySQL DATE_ADD/DATE_SUB 的日期字符串生成
        ``'YYYY-MM-DD' ± INTERVAL``。PostgreSQL 会把未定型字面量解析成
        INTERVAL，导致实际执行失败；此处仅为 ISO 日期字面量补显式类型。
        """
        if self.registry.normalize(target) != "postgresql":
            return statement, []
        repairs: List[str] = []
        for operator in [*statement.find_all(exp.Add), *statement.find_all(exp.Sub)]:
            left, right = operator.this, operator.expression
            interval = left if isinstance(left, exp.Interval) else right if isinstance(right, exp.Interval) else None
            literal = right if interval is left else left if interval is right else None
            if not isinstance(literal, exp.Literal) or not literal.args.get("is_string"):
                continue
            value = literal.name.strip()
            if not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?)?",
                value,
            ):
                continue
            target_type = "TIMESTAMP" if re.search(r"\d{2}:\d{2}:\d{2}", value) else "DATE"
            literal.replace(exp.Cast(
                this=literal.copy(),
                to=exp.DataType.build(target_type, dialect="postgres"),
            ))
            repairs.append(f"PostgreSQL 日期 INTERVAL 运算补充 {target_type} 显式转换")
        return statement, repairs

    def _validate_target_sql(self, sql: str, target: str) -> Dict[str, Any]:
        """目标方言语法校验；转换阶段不授予数据库执行权限。"""
        capability = self.registry.get(target)
        errors: List[str] = []
        warnings: List[str] = []
        try:
            self._parse_single(sql, target)
        except ValueError as exc:
            errors.append(f"SQLGlot 目标方言解析失败：{exc}")

        # SQLFluff 仅做语法检查，不做执行检查；DDL 类型转换也不会被误判为写操作攻击。
        syntax_result = validate_sql(
            sql,
            dialect=capability.sqlfluff_name,
            execution_check=False,
        )
        errors.extend(syntax_result.get("errors") or [])
        warnings.extend(syntax_result.get("warnings") or [])
        read_only = is_safe_read_query(sql, dialect=capability.sqlglot_name)
        return {
            "valid": not errors,
            "errors": list(dict.fromkeys(errors)),
            "warnings": list(dict.fromkeys(warnings)),
            "read_only": read_only,
            "execution_authorized": False,
        }

    # ==================== LLM 辅助转换 ====================

    def _llm_convert(
        self,
        *,
        sql: str,
        candidate_sql: str,
        source: str,
        target: str,
        issues: List[CompatibilityIssue],
        baseline: str,
    ) -> Tuple[Dict[str, Any], Optional[str]]:
        prompt = DIALECT_CONVERSION_HUMAN_PROMPT.format(
            source_dialect=source,
            target_dialect=target,
            sql=sql,
            candidate_sql=candidate_sql,
            compatibility_issues=json.dumps(
                [issue.to_dict() for issue in issues], ensure_ascii=False, indent=2
            ),
            baseline=baseline,
        )
        try:
            response = self.context.llm.invoke([
                SystemMessage(content=DIALECT_CONVERSION_SYSTEM_PROMPT),
                HumanMessage(content=prompt),
            ])
            return self._extract_json(response.content or ""), None
        except Exception as exc:
            log_safe_exception("dialect_conversion_llm", exc, fingerprint_source=sql)
            return {}, f"{type(exc).__name__}：LLM 辅助转换不可用，保留 AST 候选"

    @staticmethod
    def _extract_json(text: str) -> Dict[str, Any]:
        if not text:
            raise ValueError("LLM 返回空内容")
        match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        if match:
            candidate = match.group(1)
        else:
            start, end = text.find("{"), text.rfind("}")
            if start < 0 or end <= start:
                raise ValueError("LLM 输出中未找到 JSON 对象")
            candidate = text[start : end + 1]
        payload = json.loads(candidate)
        if not isinstance(payload, dict):
            raise ValueError("转换结果不是 JSON 对象")
        return payload

    # ==================== 业务语义特征检查 ====================

    def _check_business_semantics(
        self, source_sql: str, target_sql: str, source: str, target: str
    ) -> Dict[str, Any]:
        """对比关系语义特征；一致也不宣称已证明结果等价。"""
        try:
            before = self._semantic_signature(source_sql, source)
            after = self._semantic_signature(target_sql, target)
            differences: Dict[str, Any] = {}
            for key in (
                "tables", "columns", "joins", "filters", "group_by",
                "aggregations", "having", "order_by",
            ):
                if before[key] != after[key]:
                    differences[key] = {
                        "removed": sorted(set(before[key]) - set(after[key])),
                        "added": sorted(set(after[key]) - set(before[key])),
                    }
            for key in ("limit", "distinct"):
                if before[key] != after[key]:
                    differences[key] = {
                        "before": before[key], "after": after[key]
                    }

            high_risk = {
                "tables", "joins", "filters", "group_by", "aggregations",
                "having", "limit", "distinct",
            }
            consistent = not differences
            risk = "none" if consistent else "high" if high_risk.intersection(differences) else "medium"
            return {
                "signature_consistent": consistent,
                "equivalence_proven": False,
                "risk_level": risk,
                "differences": differences,
                "note": (
                    "关系语义特征一致，但这不构成查询结果等价证明，仍需目标库验证。"
                    if consistent
                    else "检测到业务语义特征差异，候选 SQL 可能改变结果，必须人工核对。"
                ),
                "source_signature": before,
                "target_signature": after,
            }
        except Exception as exc:
            logger.warning(f"方言转换语义检查失败：{exc}")
            return {
                "signature_consistent": False,
                "equivalence_proven": False,
                "risk_level": "unknown",
                "differences": {},
                "note": f"语义检查失败：{type(exc).__name__}，必须人工核对转换前后 SQL。",
            }

    def _semantic_signature(self, sql: str, dialect: str) -> Dict[str, Any]:
        tree = self._parse_single(sql, dialect)
        signature: Dict[str, Any] = {
            "tables": set(),
            "columns": set(),
            "joins": set(),
            "filters": set(),
            "group_by": set(),
            "aggregations": set(),
            "having": set(),
            "order_by": set(),
            "limit": None,
            "distinct": False,
        }
        for table in tree.find_all(exp.Table):
            if table.name:
                signature["tables"].add(table.name.lower())
        for column in tree.find_all(exp.Column):
            if column.name:
                signature["columns"].add(column.name.lower())
        for join in tree.find_all(exp.Join):
            signature["joins"].add(self._normalize_expression(join))
        for where in tree.find_all(exp.Where):
            signature["filters"].add(self._normalize_expression(where.this))
        for group in tree.find_all(exp.Group):
            for expression in group.expressions:
                signature["group_by"].add(self._normalize_expression(expression))
        for aggregation in tree.find_all(exp.AggFunc):
            signature["aggregations"].add(self._normalize_expression(aggregation))
        for having in tree.find_all(exp.Having):
            signature["having"].add(self._normalize_expression(having.this))
        for order in tree.find_all(exp.Order):
            for expression in order.expressions:
                signature["order_by"].add(self._normalize_expression(expression))
        for limit in tree.find_all(exp.Limit):
            signature["limit"] = self._normalize_expression(limit.this)
        for select in tree.find_all(exp.Select):
            if select.args.get("distinct"):
                signature["distinct"] = True

        return {
            key: sorted(value) if isinstance(value, set) else value
            for key, value in signature.items()
        }

    @staticmethod
    def _normalize_expression(expression: Any) -> str:
        if expression is None:
            return ""
        try:
            return expression.sql().lower().replace(" ", "")
        except Exception:
            return str(expression).lower().replace(" ", "")

    # ==================== 报告构建 ====================

    @staticmethod
    def _auto_resolved_issues(
        source_issues: List[CompatibilityIssue], final_issues: List[CompatibilityIssue]
    ) -> List[CompatibilityIssue]:
        unresolved = {issue.key for issue in final_issues}
        resolved = []
        for issue in source_issues:
            if issue.key not in unresolved:
                copied = CompatibilityIssue(**issue.to_dict())
                copied.status = "auto_resolved"
                resolved.append(copied)
        return resolved

    @staticmethod
    def _build_changes(
        llm_result: Dict[str, Any],
        auto_resolved: List[CompatibilityIssue],
        source: str,
        target: str,
    ) -> List[Dict[str, Any]]:
        changes: List[Dict[str, Any]] = []
        for issue in auto_resolved:
            changes.append({
                "type": issue.category,
                "source": issue.location or issue.name,
                "target": "由 SQLGlot AST 转换",
                "reason": f"{source} → {target}：{issue.description}",
                "semantic_difference": "仍需按目标库行为验证",
            })
        for item in llm_result.get("changes") or []:
            if isinstance(item, dict):
                changes.append({
                    "type": str(item.get("type") or "other"),
                    "source": str(item.get("source") or ""),
                    "target": str(item.get("target") or ""),
                    "reason": str(item.get("reason") or ""),
                    "semantic_difference": str(item.get("semantic_difference") or "未说明"),
                })
        return changes

    @staticmethod
    def _compatibility_notes(
        llm_result: Dict[str, Any], conditional_features
    ) -> List[str]:
        notes = [
            str(item) for item in (llm_result.get("compatibility_notes") or [])
            if str(item).strip()
        ]
        notes.extend(
            f"{name}：{description}" for name, description in conditional_features.items()
        )
        return list(dict.fromkeys(notes))

    @staticmethod
    def _requires_validation(
        llm_result: Dict[str, Any],
        final_issues: List[CompatibilityIssue],
        semantic_check: Dict[str, Any],
    ) -> List[str]:
        items = [
            str(item) for item in (llm_result.get("requires_validation") or [])
            if str(item).strip()
        ]
        items.extend(f"人工处理兼容项：{issue.name}" for issue in final_issues)
        if not semantic_check.get("signature_consistent"):
            items.append("业务语义特征存在差异，禁止未核对直接替换原 SQL")
        items.append("在目标数据库核对语法、返回结果、NULL/时区及返回类型")
        return list(dict.fromkeys(items))

    @staticmethod
    def _build_content(report: Dict[str, Any]) -> str:
        source = report["source_dialect"]
        target = report["target_dialect"]
        status = report["conversion_status"]
        status_text = {
            "converted": "转换完成（仍需目标库验证）",
            "partial": "仅生成候选 SQL，存在待处理项",
            "unchanged": "源方言与目标方言相同，SQL 未修改",
        }[status]
        lines = [
            "## SQL 方言转换",
            f"**{source} → {target}**：{status_text}",
        ]
        issues = report.get("compatibility_issues") or []
        if issues:
            lines.append(f"\n### ⚠️ 未解决兼容项（{len(issues)}）")
            for issue in issues:
                lines.append(f"- **{issue['category']} / {issue['name']}**：{issue['description']}")
                if issue.get("alternative"):
                    lines.append(f"  替代建议：{issue['alternative']}")
        semantic = report.get("semantic_check") or {}
        if not semantic.get("signature_consistent"):
            lines.append(f"\n### 业务语义警告（{semantic.get('risk_level', 'unknown')}）")
            lines.append(semantic.get("note") or "请人工核对业务语义。")
        if not report.get("validation", {}).get("valid"):
            lines.append("\n### 目标语法校验失败")
            lines.extend(f"- {error}" for error in report["validation"].get("errors") or [])
        notes = report.get("compatibility_notes") or []
        if notes:
            lines.append("\n### 兼容性说明")
            lines.extend(f"- {note}" for note in notes)
        lines.append("\n转换结果仅完成静态检查，不构成业务结果等价证明或直接执行授权。")
        return "\n".join(lines)

    # ==================== 输入解析 ====================

    @staticmethod
    def _resolve_sql(agent_input: AgentInput) -> Optional[str]:
        params = agent_input.parameters or {}
        if params.get("sql"):
            return str(params["sql"]).strip()
        current_sql = (agent_input.context.get("current_task") or {}).get("sql")
        if current_sql:
            return str(current_sql).strip()
        for artifact in reversed(agent_input.upstream_artifacts or []):
            data = artifact.get("data") or {}
            if artifact.get("type") == "sql" and data.get("sql"):
                return str(data["sql"]).strip()
            if artifact.get("type") == "optimization_report" and data.get("optimized_sql"):
                return str(data["optimized_sql"]).strip()
            if artifact.get("type") == "dialect_conversion" and data.get("converted_sql"):
                return str(data["converted_sql"]).strip()
        return DialectConversionAgent._extract_sql_from_text(agent_input.user_query)

    @staticmethod
    def _extract_sql_from_text(text: str) -> Optional[str]:
        if not text:
            return None
        fenced = re.search(r"```(?:sql)?\s*(.*?)```", text, re.IGNORECASE | re.DOTALL)
        if fenced and re.search(r"\b(?:SELECT|WITH|INSERT|UPDATE|DELETE|CREATE)\b", fenced.group(1), re.IGNORECASE):
            return fenced.group(1).strip()
        match = re.search(
            r"\b(?:SELECT|WITH|INSERT|UPDATE|DELETE|CREATE)\b[\s\S]*$",
            text,
            re.IGNORECASE,
        )
        return match.group(0).strip() if match else None
