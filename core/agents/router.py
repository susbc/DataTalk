"""Router Agent：意图识别、确定性规则兜底、置信度校准与澄清。"""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger

from ..utils.log_sanitizer import log_safe_exception
from .prompts.router import (
    INTENT_TO_AGENT,
    ROUTER_SYSTEM_PROMPT,
    build_router_user_prompt,
    validate_route_payload,
)

# 意图常量
INTENT_METADATA_QA = "metadata_qa"
INTENT_SQL_GENERATE = "sql_generate"
INTENT_SQL_OPTIMIZE = "sql_optimize"
INTENT_SQL_CONVERT = "sql_convert"
INTENT_GENERAL_CHAT = "general_chat"
INTENT_CLARIFY = "clarify"

VALID_INTENTS = {
    INTENT_METADATA_QA,
    INTENT_SQL_GENERATE,
    INTENT_SQL_OPTIMIZE,
    INTENT_SQL_CONVERT,
    INTENT_GENERAL_CHAT,
    INTENT_CLARIFY,
}


@dataclass
class RouteResult:
    """结构化路由结果。"""

    intent: str
    confidence: float
    agent: str
    action: str = ""
    parameters: Dict[str, Any] = field(default_factory=dict)
    context_reference: Dict[str, Any] = field(default_factory=dict)
    sub_tasks: List[Dict[str, Any]] = field(default_factory=list)
    need_clarification: bool = False
    clarification_question: Optional[str] = None
    reason: str = ""
    # 诊断信息：规则命中、LLM 原始置信度、校准说明
    diagnostics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def clarify(
        cls,
        question: str,
        *,
        confidence: float = 0.0,
        reason: str = "",
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> "RouteResult":
        return cls(
            intent=INTENT_CLARIFY,
            confidence=confidence,
            agent="router",
            action="clarify",
            need_clarification=True,
            clarification_question=question,
            reason=reason,
            diagnostics=diagnostics or {},
        )

    @classmethod
    def from_payload(cls, payload: Dict[str, Any]) -> "RouteResult":
        intent = str(payload.get("intent") or INTENT_CLARIFY)
        return cls(
            intent=intent,
            confidence=float(payload.get("confidence") or 0.0),
            agent=str(payload.get("agent") or INTENT_TO_AGENT.get(intent, "router")),
            action=str(payload.get("action") or ""),
            parameters=dict(payload.get("parameters") or {}),
            context_reference=dict(payload.get("context_reference") or {}),
            sub_tasks=list(payload.get("sub_tasks") or []),
            need_clarification=bool(payload.get("need_clarification")),
            clarification_question=payload.get("clarification_question"),
            reason=str(payload.get("reason") or ""),
        )


@dataclass
class RouterConfig:
    """Router 运行配置。"""

    # 置信度阈值：低于该值触发澄清（最终阈值应通过评测集确定）
    clarify_threshold: float = 0.65
    # 规则路由置信度上限：规则命中但存在歧义时不超过该值
    rule_max_confidence: float = 0.85
    # LLM 输出置信度校准权重：calibrated = llm_weight * llm_conf + rule_weight * rule_conf
    llm_confidence_weight: float = 0.7
    rule_confidence_weight: float = 0.3
    # 是否启用规则兜底（LLM 失败时）
    enable_rule_fallback: bool = True
    # 是否启用规则前置（高置信度规则直接短路 LLM）
    enable_rule_short_circuit: bool = True
    # 规则短路阈值：规则置信度 >= 该值且参数完整时直接返回
    rule_short_circuit_threshold: float = 0.9
    # LLM 调用超时（秒），由外层 Orchestrator 控制，这里仅作记录
    llm_timeout_seconds: int = 30
    max_retries: int = 1


class RouterAgent:
    """主控 Router Agent。

    路由策略：
    1. 先执行确定性规则匹配，得到 rule_result 与 rule_confidence。
    2. 若规则置信度 >= rule_short_circuit_threshold 且参数完整，直接返回（节省 LLM 调用）。
    3. 否则调用 LLM 生成结构化路由结果。
    4. 对 LLM 输出做 Schema 校验；失败时降级到规则结果。
    5. 融合规则置信度与 LLM 置信度，得到校准后置信度。
    6. 校准后置信度 < clarify_threshold 或 LLM 明确要求澄清时，返回 clarify。
    """

    def __init__(self, llm=None, config: Optional[RouterConfig] = None):
        self.llm = llm
        self.config = config or RouterConfig()

    # ==================== 公共入口 ====================

    def route(
        self,
        user_query: str,
        context_snapshot: Optional[Dict[str, Any]] = None,
        recent_messages: str = "",
    ) -> RouteResult:
        context_snapshot = context_snapshot or {}
        started = time.time()

        # 1. 确定性规则匹配
        rule_result = self._rule_route(user_query, context_snapshot)
        diagnostics: Dict[str, Any] = {
            "rule_intent": rule_result.intent if rule_result else None,
            "rule_confidence": rule_result.confidence if rule_result else 0.0,
            "rule_reason": rule_result.reason if rule_result else "",
        }

        # 2. 高置信度规则短路
        if (
            self.config.enable_rule_short_circuit
            and rule_result is not None
            and rule_result.confidence >= self.config.rule_short_circuit_threshold
            and not self._has_critical_missing_params(rule_result)
        ):
            rule_result.diagnostics.update(diagnostics)
            rule_result.diagnostics["route_source"] = "rule_short_circuit"
            rule_result.diagnostics["latency_ms"] = int((time.time() - started) * 1000)
            logger.info(
                f"Router 规则短路：intent={rule_result.intent}, "
                f"confidence={rule_result.confidence:.2f}"
            )
            return rule_result

        # 3. LLM 路由
        llm_result: Optional[RouteResult] = None
        llm_error: Optional[str] = None
        if self.llm is not None:
            try:
                llm_result = self._llm_route(user_query, context_snapshot, recent_messages)
                diagnostics["llm_intent"] = llm_result.intent
                diagnostics["llm_confidence"] = llm_result.confidence
                diagnostics["llm_reason"] = llm_result.reason
            except Exception as exc:
                llm_error = type(exc).__name__
                log_safe_exception("router_llm", exc, fingerprint_source=user_query)
                diagnostics["llm_error"] = llm_error
        else:
            diagnostics["llm_error"] = "llm_not_configured"

        # 4. 选择基础结果并校准置信度
        result = self._select_and_calibrate(rule_result, llm_result, diagnostics)
        result.diagnostics.update(diagnostics)
        result.diagnostics["route_source"] = (
            "llm" if llm_result is not None else "rule_fallback"
        )
        result.diagnostics["latency_ms"] = int((time.time() - started) * 1000)

        # 5. 低置信度或显式澄清
        if result.intent != INTENT_CLARIFY:
            if result.need_clarification and result.clarification_question:
                result = RouteResult.clarify(
                    result.clarification_question,
                    confidence=result.confidence,
                    reason=result.reason or "LLM 请求澄清",
                    diagnostics=result.diagnostics,
                )
            elif result.confidence < self.config.clarify_threshold:
                question = self._build_clarification_question(result, user_query)
                result = RouteResult.clarify(
                    question,
                    confidence=result.confidence,
                    reason=result.reason or "置信度低于阈值",
                    diagnostics={
                        **result.diagnostics,
                        "clarify_threshold": self.config.clarify_threshold,
                    },
                )

        logger.info(
            f"Router 完成：intent={result.intent}, confidence={result.confidence:.2f}, "
            f"source={result.diagnostics.get('route_source')}"
        )
        return result

    # ==================== 确定性规则路由 ====================

    def _rule_route(
        self, user_query: str, context_snapshot: Dict[str, Any]
    ) -> Optional[RouteResult]:
        query = (user_query or "").strip()
        if not query:
            return RouteResult.clarify("请输入你的需求。", reason="空输入")

        query_lower = query.lower()
        current_task = context_snapshot.get("current_task") or {}
        recent_tables = context_snapshot.get("recent_tables") or []

        # 规则 1：明确方言转换
        convert_hit = self._match_dialect_conversion(query_lower, current_task)
        if convert_hit:
            return convert_hit

        # 规则 2：明确 SQL 优化
        optimize_hit = self._match_sql_optimization(query_lower, current_task)
        if optimize_hit:
            return optimize_hit

        # 关联表、列出结果也可能是生成指令的一部分。
        if re.search(
            r"(?:生成|编写|写|generate\b|write\b)\s*(?:一条|一个|一段|an?)?\s*"
            r"(?:(?:mysql|sqlite|postgresql|查询)\s*)?sql(?![a-z_])", query_lower,
        ):
            return RouteResult(
                intent=INTENT_SQL_GENERATE,
                confidence=0.95,
                agent=INTENT_TO_AGENT[INTENT_SQL_GENERATE],
                action="generate_sql",
                parameters={"query_requirement": query},
                reason="明确要求生成 SQL",
            )

        # 规则 3：明确元数据问讯
        metadata_hit = self._match_metadata_qa(
            query_lower, current_task, recent_tables,
            explicit_target_query=query if context_snapshot.get("target_database_id") is not None else None,
        )
        if metadata_hit:
            return metadata_hit

        # 规则 4：上下文继承的增量 SQL 修改
        inherit_hit = self._match_inherited_sql_generate(query, current_task)
        if inherit_hit:
            return inherit_hit

        # 规则 5：通用 SQL 生成（置信度较低，通常需要 LLM 确认）
        if self._looks_like_sql_generate(query_lower):
            return RouteResult(
                intent=INTENT_SQL_GENERATE,
                confidence=0.65,
                agent=INTENT_TO_AGENT[INTENT_SQL_GENERATE],
                action="generate_sql",
                parameters={"query_requirement": query},
                context_reference={
                    "use_history": bool(current_task),
                    "inherited_database": bool(
                        current_task.get("database_connection_id")
                    ),
                },
                reason="自然语言业务查询，符合 SQL 生成模式",
            )

        return None

    def _match_dialect_conversion(
        self, query_lower: str, current_task: Dict[str, Any]
    ) -> Optional[RouteResult]:
        keywords = ["转换", "转成", "转为", "translate", "convert", "方言"]
        if not any(k in query_lower for k in keywords):
            return None

        source, target = self._extract_dialects(query_lower)
        inherited_sql = current_task.get("sql")
        if not source and current_task.get("dialect"):
            source = current_task.get("dialect")

        confidence = 0.75
        if target:
            confidence += 0.1
        if inherited_sql or self._contains_sql(query_lower):
            confidence += 0.1

        return RouteResult(
            intent=INTENT_SQL_CONVERT,
            confidence=min(confidence, self.config.rule_max_confidence),
            agent=INTENT_TO_AGENT[INTENT_SQL_CONVERT],
            action="convert_dialect",
            parameters={
                "source_dialect": source,
                "target_dialect": target,
                "sql": inherited_sql if inherited_sql else None,
            },
            context_reference={
                "use_history": bool(inherited_sql),
                "inherited_sql": bool(inherited_sql),
                "inherited_database": bool(current_task.get("database_connection_id")),
            },
            reason="检测到方言转换关键词",
        )

    def _match_sql_optimization(
        self, query_lower: str, current_task: Dict[str, Any]
    ) -> Optional[RouteResult]:
        keywords = [
            "优化", "提速", "性能", "慢", "瓶颈", "执行计划", "explain",
            "optimize", "performance", "slow",
        ]
        if not any(k in query_lower for k in keywords):
            return None

        inherited_sql = current_task.get("sql")
        has_sql = bool(inherited_sql or self._contains_sql(query_lower))
        confidence = 0.8 if has_sql else 0.55

        return RouteResult(
            intent=INTENT_SQL_OPTIMIZE,
            confidence=confidence,
            agent=INTENT_TO_AGENT[INTENT_SQL_OPTIMIZE],
            action="optimize_sql",
            parameters={
                "sql": inherited_sql if inherited_sql else None,
                "optimization_goal": query_lower,
                "source_dialect": current_task.get("dialect"),
            },
            context_reference={
                "use_history": bool(inherited_sql),
                "inherited_sql": bool(inherited_sql),
            },
            reason="检测到 SQL 优化/性能分析关键词",
        )

    def _match_metadata_qa(
        self,
        query_lower: str,
        current_task: Dict[str, Any],
        recent_tables: List[str],
        *,
        explicit_target_query: str | None = None,
    ) -> Optional[RouteResult]:
        # 单数指代不能从联表结果中任取一张表。
        if (len(current_task.get("tables") or []) > 1
                and re.search(r"它|这[个张]表|刚才的表|上面的表", query_lower)
                and re.search(r"字段|结构|类型|注释", query_lower)
                and not self._extract_table_names(query_lower, [], {})):
            return RouteResult.clarify(
                "上一轮涉及多张表，请指定要查看的表名。",
                confidence=0.95, reason="指代的表不明确",
            )

        # 高置信度元数据模式
        high_patterns = [
            (r"有多少张表|表数量|几张表", "count_tables"),
            (r"有哪些表|所有表|表列表|列出.*表(?:名|清单)?[吗呢？?。]*$", "list_tables"),
            (r"表.{0,2}结构|字段列表|有哪些字段|多少字段|字段数量", "table_schema"),
            (r"字段类型|是什么类型|字段注释", "column_info"),
            (r"上游|下游|血缘|lineage", "lineage"),
            (r"关联关系|如何关联|怎么关联|关联了?哪些|有关联|关联[吗呢？?。]*$|join 关系|连接关系|有什么关系", "table_relations"),
            (r"知识图谱.*多少|图谱.*统计|graph.*stat", "graph_stats"),
            (r"包含.*字段|哪些表.*字段", "search_columns"),
        ]
        for pattern, action in high_patterns:
            if re.search(pattern, query_lower):
                tables = self._extract_table_names(
                    explicit_target_query or query_lower, recent_tables, current_task,
                    prefer_explicit=explicit_target_query is not None,
                )
                confidence = 0.9
                if action in {"table_schema", "column_info", "lineage", "table_relations"} and not tables:
                    # 模式明确但缺少表名：仍高于澄清阈值，由 MetadataQAAgent 做针对性澄清
                    confidence = 0.7
                return RouteResult(
                    intent=INTENT_METADATA_QA,
                    confidence=confidence,
                    agent=INTENT_TO_AGENT[INTENT_METADATA_QA],
                    action=action,
                    parameters={
                        "table_names": tables,
                        "database_connection": current_task.get("database_connection_id"),
                        "database_name": current_task.get("database_name"),
                    },
                    context_reference={
                        "use_history": bool(recent_tables or current_task),
                        "inherited_database": bool(current_task.get("database_connection_id")),
                    },
                    reason=f"匹配元数据问讯模式：{action}",
                )

        # 指代型元数据追问：它/这个表/刚才的表 + 字段/结构/类型
        if recent_tables and re.search(r"它|这个表|刚才的表|上面的表", query_lower):
            if re.search(r"字段|结构|类型|注释|多少", query_lower):
                return RouteResult(
                    intent=INTENT_METADATA_QA,
                    confidence=0.85,
                    agent=INTENT_TO_AGENT[INTENT_METADATA_QA],
                    action="table_schema",
                    parameters={
                        "table_names": [recent_tables[-1]],
                        "database_connection": current_task.get("database_connection_id"),
                    },
                    context_reference={"use_history": True, "inherited_database": True},
                    reason="指代解析：继承最近查询的表",
                )
        return None

    def _match_inherited_sql_generate(
        self, query: str, current_task: Dict[str, Any]
    ) -> Optional[RouteResult]:
        if not current_task.get("sql") and current_task.get("intent") != INTENT_SQL_GENERATE:
            return None

        # 增量修改关键词
        modify_keywords = [
            "再", "改成", "改为", "增加", "添加", "去掉", "删除", "按.*分组",
            "只看", "过滤", "限制", "排序", "分页", "前.*条",
        ]
        if not any(re.search(k, query) for k in modify_keywords):
            return None

        return RouteResult(
            intent=INTENT_SQL_GENERATE,
            confidence=0.8,
            agent=INTENT_TO_AGENT[INTENT_SQL_GENERATE],
            action="incremental_modify_sql",
            parameters={
                "query_requirement": query,
                "sql": current_task.get("sql"),
                "database_connection": current_task.get("database_connection_id"),
                "source_dialect": current_task.get("dialect"),
            },
            context_reference={
                "use_history": True,
                "inherited_sql": bool(current_task.get("sql")),
                "inherited_database": bool(current_task.get("database_connection_id")),
            },
            reason="基于上一轮 SQL 的增量修改",
        )

    @staticmethod
    def _looks_like_sql_generate(query_lower: str) -> bool:
        patterns = [
            r"查询|统计|找出|获取|显示|列出|计算|求和|平均值|最大|最小",
            r"select|show|count|sum|avg|max|min",
        ]
        return any(re.search(p, query_lower) for p in patterns)

    @staticmethod
    def _contains_sql(query_lower: str) -> bool:
        return bool(re.search(r"\bselect\b|\bwith\b|\binsert\b|\bupdate\b|\bdelete\b", query_lower))

    @staticmethod
    def _extract_dialects(query_lower: str) -> Tuple[Optional[str], Optional[str]]:
        dialects = [
            "hive", "spark", "sparksql", "mysql", "starrocks", "postgresql",
            "postgres", "oracle", "sqlite", "sqlserver",
        ]
        found = [d for d in dialects if d in query_lower]
        # 归一化
        normalized = []
        for d in found:
            if d == "spark":
                d = "sparksql"
            if d == "postgres":
                d = "postgresql"
            if d not in normalized:
                normalized.append(d)
        if len(normalized) >= 2:
            return normalized[0], normalized[1]
        if len(normalized) == 1:
            return None, normalized[0]
        return None, None

    @staticmethod
    def _extract_table_names(
        query: str, recent_tables: List[str], current_task: Dict[str, Any], *, prefer_explicit: bool = False,
    ) -> List[str]:
        # 对已选择数据库的问询，优先使用本轮显式表名并保留真实标识符大小写。
        named = re.findall(r"`([a-zA-Z_][a-zA-Z0-9_]*)`", query)
        named.extend(re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_.]*)\s*表", query))
        if prefer_explicit and named:
            return list(dict.fromkeys(named))[:5]
        inherited = list(current_task.get("tables") or [])
        inherited.extend(table for table in recent_tables if table.lower() in query.lower())
        return list(dict.fromkeys([*inherited, *named]))[:5]

    # ==================== LLM 路由 ====================

    def _llm_route(
        self,
        user_query: str,
        context_snapshot: Dict[str, Any],
        recent_messages: str,
    ) -> RouteResult:
        messages = [
            SystemMessage(content=ROUTER_SYSTEM_PROMPT),
            HumanMessage(
                content=build_router_user_prompt(
                    user_query, context_snapshot, recent_messages
                )
            ),
        ]

        last_error: Optional[Exception] = None
        for attempt in range(self.config.max_retries + 1):
            try:
                response = self.llm.invoke(messages)
                payload = self._extract_json(response.content or "")
                errors = validate_route_payload(payload)
                if errors:
                    raise ValueError(f"路由 Schema 校验失败：{'; '.join(errors)}")
                return RouteResult.from_payload(payload)
            except Exception as exc:
                last_error = exc
                if attempt < self.config.max_retries:
                    logger.warning(f"Router LLM 第 {attempt + 1} 次调用失败，将重试")
                    continue
                break
        raise RuntimeError(f"Router LLM 调用失败：{type(last_error).__name__}")

    @staticmethod
    def _extract_json(text: str) -> Dict[str, Any]:
        if not text:
            raise ValueError("LLM 返回空内容")
        # 优先提取 ```json ... ``` 代码块
        match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        if match:
            candidate = match.group(1)
        else:
            # 否则取第一个 { 到最后一个 }
            start = text.find("{")
            end = text.rfind("}")
            if start == -1 or end == -1 or end <= start:
                raise ValueError("LLM 输出中未找到 JSON 对象")
            candidate = text[start : end + 1]
        payload = json.loads(candidate)
        if not isinstance(payload, dict):
            raise ValueError("路由结果不是 JSON 对象")
        return payload

    # ==================== 置信度校准 ====================

    def _select_and_calibrate(
        self,
        rule_result: Optional[RouteResult],
        llm_result: Optional[RouteResult],
        diagnostics: Dict[str, Any],
    ) -> RouteResult:
        if llm_result is None:
            if rule_result is not None and self.config.enable_rule_fallback:
                rule_result.diagnostics["calibration"] = "rule_fallback_only"
                return rule_result
            return RouteResult.clarify(
                "我暂时无法理解你的需求，请换个方式描述，或明确说明是要查询元数据、生成 SQL、优化 SQL 还是转换方言。",
                reason="LLM 不可用且无规则命中",
                diagnostics=diagnostics,
            )

        # LLM 与规则意图一致：提升置信度
        if rule_result is not None and rule_result.intent == llm_result.intent:
            calibrated = min(
                1.0,
                self.config.llm_confidence_weight * llm_result.confidence
                + self.config.rule_confidence_weight * max(rule_result.confidence, 0.8)
                + 0.1,
            )
            llm_result.confidence = calibrated
            llm_result.diagnostics["calibration"] = "rule_llm_agree"
            # 合并参数：LLM 优先，规则补充缺失值
            llm_result.parameters = self._merge_parameters(
                llm_result.parameters, rule_result.parameters
            )
            return llm_result

        # LLM 与规则意图冲突：降低置信度，倾向保守
        if rule_result is not None and rule_result.intent != llm_result.intent:
            calibrated = max(
                0.0,
                self.config.llm_confidence_weight * llm_result.confidence
                - self.config.rule_confidence_weight * rule_result.confidence,
            )
            llm_result.confidence = min(llm_result.confidence, calibrated + 0.2)
            llm_result.diagnostics["calibration"] = "rule_llm_conflict"
            llm_result.diagnostics["conflict_rule_intent"] = rule_result.intent
            return llm_result

        # 仅 LLM 结果：做轻量校准，避免 LLM 过度自信
        llm_result.confidence = max(0.0, min(1.0, llm_result.confidence * 0.95))
        llm_result.diagnostics["calibration"] = "llm_only"
        return llm_result

    @staticmethod
    def _merge_parameters(
        primary: Dict[str, Any], secondary: Dict[str, Any]
    ) -> Dict[str, Any]:
        merged = dict(secondary)
        merged.update({k: v for k, v in primary.items() if v not in (None, [], "")})
        return merged

    @staticmethod
    def _has_critical_missing_params(result: RouteResult) -> bool:
        """判断关键参数是否缺失，缺失时不能规则短路。"""
        if result.intent == INTENT_SQL_CONVERT:
            return not result.parameters.get("target_dialect")
        if result.intent == INTENT_SQL_OPTIMIZE:
            return not (
                result.parameters.get("sql")
                or result.context_reference.get("inherited_sql")
            )
        if result.intent == INTENT_METADATA_QA:
            action = result.action
            if action in {"table_schema", "column_info", "lineage", "table_relations"}:
                return not result.parameters.get("table_names")
        return False

    @staticmethod
    def _build_clarification_question(result: RouteResult, user_query: str) -> str:
        if result.intent == INTENT_SQL_CONVERT:
            if not result.parameters.get("target_dialect"):
                return "请告诉我要转换成哪种数据库方言（例如 Hive、StarRocks、MySQL、PostgreSQL）。"
        if result.intent == INTENT_SQL_OPTIMIZE:
            return "请提供需要优化的 SQL，或确认是否优化刚才生成的 SQL。"
        if result.intent == INTENT_METADATA_QA:
            return "请告诉我要查询哪张表或哪个字段的元数据信息。"
        return (
            "我没有完全理解你的需求。请补充说明：是要查询数据库元数据、生成 SQL、"
            "优化已有 SQL，还是转换 SQL 方言？"
        )
