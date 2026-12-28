"""Router Agent：意图识别、确定性规则兜底、置信度校准与澄清。"""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger

from ..utils.deadline import deadline_after, invoke_model
from ..utils.log_sanitizer import log_safe_exception
from .prompts.router import (
    INTENT_TO_AGENT,
    ROUTER_SYSTEM_PROMPT,
    build_router_user_prompt,
    validate_route_payload,
)
from .sql_input import conversion_dialects, split_sql_request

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

# “按城市分组”既可以是续问，也可能只是完整新问题中的一个子句。
# 先识别指代、切题和本轮完整需求，再决定是否允许带入上轮 SQL。
_NEW_TOPIC = re.compile(
    r"换(?:一)?个?(?:问题|话题|查询|需求)|另(?:一)?个(?:问题|查询|需求)|新(?:的)?(?:问题|话题|查询|需求)"
    r"|(?:忽略|不要(?:沿用|继承|参考)|不(?:用|要)管)(?:上[一轮次条个]+|之前|前面|刚才)"
    r"|\b(?:new (?:question|query|topic)|start over)\b", re.I,
)
_TABLE_REFERENCE = re.compile(r"(?<!其)它|[这那][个张]表|该表|(?:刚才|上面|之前|上[一轮次]+)的?表")
_SQL_REFERENCE = re.compile(
    r"(?:上[一轮次条个]+|刚才|上面|之前|前面|原来)的?\s*(?:sql|查询|语句|结果|条件|基础|口径)"
    r"|[这那](?:个|条|段|次)?\s*(?:sql|查询|语句|结果)|在此基础上|沿用|接着|继续", re.I,
)
_WRITE_SQL = re.compile(
    r"(?:生成|编写|写|generate\b|write\b)\s*(?:一条|一个|一段|an?)?\s*"
    r"(?:(?:mysql|sqlite|postgresql|查询)\s*)?sql(?![a-z_])", re.I,
)
_QUERY_REQUEST = re.compile(
    r"查询|统计|找出|获取|显示|列出|计算|汇总|排名|返回|输出|给出|导出|挑出|筛选|选出|查一下"
    r"|(?:请|只|仅)列|列一份|(?:查|看).{1,24}前.{1,5}(?:条|名|个)",
)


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

    def for_subtask(self, subtask: Dict[str, Any], index: int) -> "RouteResult":
        """子任务省略 Agent 时按其自身意图分发，避免误用主任务的执行器。"""
        intent = subtask.get("intent") or self.intent
        same_intent = intent == self.intent
        return RouteResult(
            intent=intent,
            confidence=float(subtask.get("confidence") or self.confidence),
            agent=subtask.get("agent") or (self.agent if same_intent else INTENT_TO_AGENT.get(intent, "")),
            action=subtask.get("action") or (self.action if same_intent else ""),
            parameters=dict(subtask.get("parameters") or {}),
            context_reference=dict(subtask.get("context_reference") or self.context_reference),
            need_clarification=bool(subtask.get("need_clarification")),
            clarification_question=subtask.get("clarification_question"),
            reason=subtask.get("reason") or f"子任务 {index + 1}",
        )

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
    # 路由模型的所有尝试共用此时间上限，且不超过本次请求的剩余时间。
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
        started = time.monotonic()

        # 1. 确定性规则匹配
        explicit_sql, instruction = split_sql_request(user_query)
        new_topic = bool(_NEW_TOPIC.search(instruction))
        if new_topic:
            context_snapshot = self._database_scope(context_snapshot)
        rule_result = self._rule_route(user_query, context_snapshot)
        fresh_query = (
            rule_result is not None and rule_result.intent == INTENT_SQL_GENERATE
            and rule_result.action == "generate_sql"
            and rule_result.context_reference.get("use_history") is False
        )
        if fresh_query and not new_topic:
            context_snapshot = self._database_scope(context_snapshot)
        if new_topic or fresh_query:
            recent_messages = ""
        diagnostics: Dict[str, Any] = {
            "new_topic": new_topic,
            "fresh_query": fresh_query,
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
            rule_result.diagnostics["latency_ms"] = int((time.monotonic() - started) * 1000)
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
                with deadline_after(self.config.llm_timeout_seconds):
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
        if explicit_sql is None and not result.sub_tasks and not result.need_clarification:
            if result.intent == INTENT_SQL_GENERATE:
                result = self._bind_generation_source(
                    result, user_query, context_snapshot, new_topic or fresh_query,
                )
            elif new_topic and result.intent in {INTENT_SQL_OPTIMIZE, INTENT_SQL_CONVERT}:
                result = RouteResult.clarify("请提供这次需要处理的 SQL。", reason="已切换问题")
        result.diagnostics.update(diagnostics)
        result.diagnostics["route_source"] = (
            "llm" if llm_result is not None else "rule_fallback"
        )
        result.diagnostics["latency_ms"] = int((time.monotonic() - started) * 1000)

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
        result.diagnostics["fresh_query"] = (
            result.intent == INTENT_SQL_GENERATE and result.action == "generate_sql"
            and result.context_reference.get("use_history") is False
        )
        return result

    # ==================== 确定性规则路由 ====================

    @staticmethod
    def _database_scope(snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """切题保留选库和方言，不把旧任务或 SQL 发送给路由模型。"""
        task = snapshot.get("current_task") or {}
        return {
            "target_database_id": snapshot.get("target_database_id"),
            "target_dialect": snapshot.get("target_dialect"),
            "current_task": {key: task[key] for key in (
                "database_connection_id", "database_name", "dialect"
            ) if key in task},
        }

    @staticmethod
    def _bind_generation_source(
        result: RouteResult, query: str, snapshot: Dict[str, Any], independent: bool,
    ) -> RouteResult:
        """无粘贴 SQL 时，模型只判断是否续问，不提供修改所用的 SQL 原文。"""
        reference = result.context_reference
        if independent or reference.get("use_history") is False or reference.get("inherited_sql") is False:
            result.action = "generate_sql"
            result.parameters.pop("sql", None)
            if independent or reference.get("use_history") is not True:
                result.parameters["query_requirement"] = query
                reference["use_history"] = False
            reference["inherited_sql"] = False
        elif result.action == "incremental_modify_sql" or reference.get("inherited_sql"):
            sql = (snapshot.get("current_task") or {}).get("sql")
            if not sql:
                return RouteResult.clarify("请提供要修改的 SQL。", reason="没有可继承的已验证 SQL")
            result.action = "incremental_modify_sql"
            result.parameters["sql"] = sql
            reference.update(use_history=True, inherited_sql=True)
        return result

    def _rule_route(
        self, user_query: str, context_snapshot: Dict[str, Any]
    ) -> Optional[RouteResult]:
        query = (user_query or "").strip()
        if not query:
            return RouteResult.clarify("请输入你的需求。", reason="空输入")

        query_lower = query.lower()
        current_task = context_snapshot.get("current_task") or {}
        recent_tables = context_snapshot.get("recent_tables") or []

        # 仅匹配完整的问候或概念提问。“你好，帮我查订单”应继续识别具体任务。
        phrase = re.sub(r"[\s，,。？?!！]+", "", query_lower)
        if re.fullmatch(
            r"(?:你好|您好|hi|hello)(?:你(?:能做什么|会什么|有哪些功能))?|(?:谢谢|感谢)(?:你|您)?(?:的?帮助)?"
            r"|(?:请)?(?:解释|介绍)?(?:一下)?(?:什么是|何为)(?:sql|数据库|数据仓库|索引|事务|方言|执行计划|主键|外键)+",
            phrase,
        ):
            return RouteResult(
                intent=INTENT_GENERAL_CHAT, confidence=0.95, agent=INTENT_TO_AGENT[INTENT_GENERAL_CHAT],
                action="general_chat", reason="问候或数据库概念提问",
            )
        if re.fullmatch(r"(?:请)?(?:帮我)?(?:查询?|统计|检索|生成sql)(?:一下|下)?", phrase):
            return RouteResult.clarify("请补充要查询的对象、指标或条件。", confidence=0.95, reason="查询内容缺失")

        # 规则 1：明确方言转换
        convert_hit = self._match_dialect_conversion(query, current_task)
        if convert_hit:
            return convert_hit

        # 规则 2：明确 SQL 优化
        optimize_hit = self._match_sql_optimization(query, current_task)
        if optimize_hit:
            return optimize_hit

        # 关联表、列出结果也可能是生成指令的一部分。
        explicit_generation = bool(_WRITE_SQL.search(query))
        if (re.search(r"[这那][张个]表|该表", query)
                and len(current_task.get("tables") or recent_tables) > 1
                and not self._extract_table_names(query)):
            return RouteResult.clarify(
                "上一轮涉及多张表，请指定要查询的表名。",
                confidence=0.95, reason="指代的表不明确",
            )

        # 规则 3：明确元数据问讯
        if not explicit_generation:
            metadata_hit = self._match_metadata_qa(query, current_task, recent_tables)
            if metadata_hit:
                return metadata_hit

        # 规则 4：上下文继承的增量 SQL 修改
        inherit_hit = self._match_inherited_sql_generate(query, current_task)
        if inherit_hit:
            return inherit_hit

        # 规则 5：通用 SQL 生成（置信度较低，通常需要 LLM 确认）
        if explicit_generation or self._looks_like_sql_generate(query_lower):
            use_history = bool(_TABLE_REFERENCE.search(query) or _SQL_REFERENCE.search(query))
            return RouteResult(
                intent=INTENT_SQL_GENERATE,
                confidence=0.95 if explicit_generation else 0.65,
                agent=INTENT_TO_AGENT[INTENT_SQL_GENERATE],
                action="generate_sql",
                parameters={"query_requirement": query},
                context_reference={
                    "use_history": use_history,
                    "inherited_sql": False,
                    "inherited_database": current_task.get("database_connection_id") not in (None, ""),
                },
                reason="明确要求生成 SQL" if explicit_generation else "自然语言业务查询，符合 SQL 生成模式",
            )

        return None

    def _match_dialect_conversion(
        self, query: str, current_task: Dict[str, Any]
    ) -> Optional[RouteResult]:
        sql, instruction = split_sql_request(query)
        source, target = self._extract_dialects(instruction)
        # 业务里的单位换算、金额转换、转换率都不构成 SQL 方言转换。
        conversion = re.search(r"转换(?!率)|转[成为到]|translate|convert|方言", instruction, re.I)
        direction = target and re.search(
            r"(?:转(?:换)?[成为到]?|->|→|\b(?:to|into)\b)\s*[a-z]", instruction, re.I,
        )
        sql_object = sql is not None or re.search(
            r"方言|sql\s*(?:从\s*\w+\s*)?转|(?:转换|convert|translate)\s*(?:这[条段个])?\s*sql",
            instruction, re.I,
        )
        if not direction and not (conversion and (sql_object or (source and target))):
            return None

        inherited_sql = current_task.get("sql") if sql is None else None
        if not source and current_task.get("dialect"):
            source = current_task.get("dialect")

        confidence = 0.55
        if target:
            confidence = 0.95 if inherited_sql or sql else 0.85

        return RouteResult(
            intent=INTENT_SQL_CONVERT,
            confidence=min(confidence, self.config.rule_max_confidence),
            agent=INTENT_TO_AGENT[INTENT_SQL_CONVERT],
            action="convert_dialect",
            parameters={
                "source_dialect": source,
                "target_dialect": target,
                "sql": inherited_sql or sql,
            },
            context_reference={
                "use_history": bool(inherited_sql),
                "inherited_sql": bool(inherited_sql),
                "inherited_database": current_task.get("database_connection_id") not in (None, ""),
            },
            reason="检测到方言转换关键词",
        )

    def _match_sql_optimization(
        self, query: str, current_task: Dict[str, Any]
    ) -> Optional[RouteResult]:
        sql, instruction = split_sql_request(query)
        # 只看指令，不能把 SQL 中的字段名、字符串或业务指标当作优化请求。
        if not re.search(
            r"优化|调优|提速|性能|慢|瓶颈|执行计划|索引建议|\b(?:explain|optimi[zs]e|tune|performance|slow)\b",
            instruction, re.I,
        ):
            return None
        if sql is None:
            sql_subject = _SQL_REFERENCE.search(instruction) or re.search(
                r"(?:优化|调优)\s*(?:一下)?\s*(?:sql|查询|语句)"
                r"|(?:sql|查询)\s*(?:执行|运行)?(?:太|很|有点|这么|非常)慢"
                r"|\b(?:explain|optimi[zs]e|tune)\b", instruction, re.I,
            )
            if not sql_subject:
                if _WRITE_SQL.search(instruction) or _QUERY_REQUEST.search(instruction):
                    return None
                if not re.search(
                    r"调优|优化|提速|执行计划|索引建议|瓶颈|sql|太慢|这么慢|运行慢|执行慢|"
                    r"^(?:分析|看一下|看看)?性能[？?。！!]*$", instruction, re.I,
                ):
                    return None
        inherited_sql = (current_task.get("discussion_sql") or current_task.get("sql")) if sql is None else None
        has_sql = bool(inherited_sql or sql)
        confidence = 0.8 if has_sql else 0.55

        return RouteResult(
            intent=INTENT_SQL_OPTIMIZE,
            confidence=confidence,
            agent=INTENT_TO_AGENT[INTENT_SQL_OPTIMIZE],
            action="optimize_sql",
            parameters={
                "sql": inherited_sql or sql,
                "optimization_goal": query,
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
        query: str,
        current_task: Dict[str, Any],
        recent_tables: List[str],
    ) -> Optional[RouteResult]:
        query_lower = query.lower()
        # 高置信度元数据模式
        high_patterns = [
            (r"有多少张表|表数量|几张表", "count_tables"),
            (r"有哪些表|所有表|表列表|列出.*表(?:名|清单)?[吗呢？?。]*$", "list_tables"),
            (r"表.{0,2}结构|字段列表|有哪些字段|多少个?字段|字段数量|有多少列", "table_schema"),
            (r"字段类型|是什么类型|字段注释", "column_info"),
            (r"上游|下游|血缘|lineage", "lineage"),
            (r"关联关系|如何关联|怎么关联|关联了?哪些|有关联|关联[吗呢？?。]*$|join 关系|连接关系|有什么关系", "table_relations"),
            (r"知识图谱.*多少|图谱.*统计|graph.*stat", "graph_stats"),
            (r"包含.*字段|哪些表.*字段", "search_columns"),
        ]
        if _TABLE_REFERENCE.search(query):
            high_patterns.append((r"字段|结构|类型|注释", "table_schema"))
        for pattern, action in high_patterns:
            if re.search(pattern, query_lower):
                tables = self._extract_table_names(query)
                inherited = not tables and bool(_TABLE_REFERENCE.search(query))
                if inherited:
                    tables = list(dict.fromkeys(current_task.get("tables") or recent_tables))
                if len(tables) > 1 and (inherited or action in {"table_schema", "column_info"}):
                    # 元数据处理器只读取第一张表，不能随意从多个候选中挑选。
                    return RouteResult.clarify(
                        "涉及多张表，请指定要查看的表名。",
                        confidence=0.95, reason="指代的表不明确",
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
                        "use_history": inherited,
                        "inherited_database": current_task.get("database_connection_id") not in (None, ""),
                    },
                    reason=f"匹配元数据问讯模式：{action}",
                )

        return None

    def _match_inherited_sql_generate(
        self, query: str, current_task: Dict[str, Any]
    ) -> Optional[RouteResult]:
        explicit_sql, instruction = split_sql_request(query)
        if explicit_sql is None and not current_task.get("sql"):
            return None

        # 只在明确要求修改或本轮是依附前文的短指令时沿用 SQL。
        # “统计未删除的用户，按城市分组”已包含独立需求，其中“删除”“分组”并非续问信号。
        instruction = instruction.strip()
        edit = re.search(
            r"再|改[成为]|增加|添加|去掉|删除|分组|只看|只保留|过滤|限制|排序|[倒降升]序|分页|前.{1,8}条",
            instruction,
        )
        if not edit:
            return None
        if explicit_sql == "":
            return RouteResult.clarify("请明确要修改哪一条 SQL。")

        if explicit_sql is None and not _SQL_REFERENCE.search(instruction):
            request = re.sub(r"^(?:请|帮我|麻烦|能否|可以|那|错了[，,]|\s)+", "", instruction)
            if not re.match(r"再|(?:把|将)?.{0,18}改[成为]", request):
                if _QUERY_REQUEST.search(request) or _WRITE_SQL.search(request):
                    return None
                if not re.match(
                    r"增加|添加|去掉|删除|只看|只保留|过滤|限制|排序|分页|(?:只?取)?前.{1,8}条"
                    r"|按[^，,。；;]+(?:分组|排序|[倒降升]序)[吗呢？?。！!]*$", request,
                ):
                    return None

        inherited_sql = current_task.get("sql") if explicit_sql is None else None
        return RouteResult(
            intent=INTENT_SQL_GENERATE,
            confidence=0.8,
            agent=INTENT_TO_AGENT[INTENT_SQL_GENERATE],
            action="incremental_modify_sql",
            parameters={
                "query_requirement": instruction.strip(),
                "sql": explicit_sql or inherited_sql,
                "database_connection": current_task.get("database_connection_id"),
                "source_dialect": current_task.get("dialect"),
            },
            context_reference={
                "use_history": bool(inherited_sql),
                "inherited_sql": bool(inherited_sql),
                "inherited_database": current_task.get("database_connection_id") not in (None, ""),
            },
            reason="基于已有 SQL 的增量修改",
        )

    @staticmethod
    def _looks_like_sql_generate(query_lower: str) -> bool:
        if _QUERY_REQUEST.search(query_lower):
            return True
        patterns = [
            r"求和|平均值|最大|最小|最慢|合计|有多少[行条]|多少[笔人次]|哪些.+[？?]|按[^，,。]+分组[，,。].+"
            r"|(?:平均|余额|金额|数量|订单|账号|用户|交易|流水).{0,32}(?:是多少|有哪些|前.{1,5}名)",
            r"(?<![a-z_])(?:select|show|count|sum|avg|max|min)(?![a-z_])",
        ]
        return any(re.search(p, query_lower) for p in patterns)

    @staticmethod
    def _extract_dialects(instruction: str) -> Tuple[Optional[str], Optional[str]]:
        return conversion_dialects(instruction)

    @staticmethod
    def _extract_table_names(query: str) -> List[str]:
        # 中文与英文标识符之间不一定存在正则的单词边界。只提取本轮明示的表，
        # 不把后面单独引用的字段（例如 “Orders 表中 `id` 的类型”）当成第二张表。
        name = r'[`"]?[a-zA-Z_][a-zA-Z0-9_.]*[`"]?'
        groups = re.findall(
            rf"(?<![a-zA-Z0-9_])({name}(?:\s*(?:和|与|及|或|、|[,，])\s*{name})*)"
            r"\s*(?=表|的?\s*(?:有哪些字段|有多少个?字段|有多少列|字段列表|字段数量|血缘|上游|下游|如何关联|怎么关联))",
            query,
        )
        names = [token.strip('`"') for group in groups for token in re.findall(name, group)]
        if not names:
            names = re.findall(r"`([a-zA-Z_][a-zA-Z0-9_.]*)`", query)
        return list(dict.fromkeys(names))[:5]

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
                response = invoke_model(self.llm, messages)
                payload = self._extract_json(response.content or "")
                errors = validate_route_payload(payload)
                if errors:
                    raise ValueError(f"路由 Schema 校验失败：{'; '.join(errors)}")
                return RouteResult.from_payload(payload)
            except TimeoutError:
                raise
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
            # 区分模型省略上下文和明确否定继承。前者可由规则补全。
            if (llm_result.context_reference.get("inherited_sql") is False
                    and rule_result.action == "incremental_modify_sql"):
                llm_result.context_reference.setdefault("use_history", False)
            llm_result.parameters = self._merge_parameters(
                llm_result.parameters, rule_result.parameters
            )
            llm_result.context_reference = {
                **rule_result.context_reference, **llm_result.context_reference
            }
            sql = rule_result.parameters.get("sql")
            if sql is not None:
                inherited = rule_result.context_reference.get("inherited_sql", False)
                if not inherited or rule_result.intent != INTENT_SQL_GENERATE:
                    # 只采用用户粘贴或从当前任务取得的原文，模型不能另选或改写源 SQL。
                    llm_result.parameters["sql"] = sql
                    llm_result.context_reference.update(use_history=inherited, inherited_sql=inherited)
                    llm_result.action = rule_result.action
            if (rule_result.intent == INTENT_METADATA_QA and rule_result.parameters.get("table_names")
                    and not rule_result.context_reference.get("use_history")):
                llm_result.parameters["table_names"] = rule_result.parameters["table_names"]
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
