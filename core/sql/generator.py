"""
SQL 生成器模块
整合检索、链式处理，提供统一的 SQL 生成接口（支持异步）
支持多数据库方言动态检测
"""
import asyncio
import json
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from hmac import compare_digest
from hmac import digest as hmac_digest
from secrets import token_bytes
from threading import Lock
from time import monotonic
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from ..chain.prompts import IncrementalSQLQuery
from ..chain.sql_chain import QueryRewriteChain, SQLGenerationChain
from ..config_validation import RuntimeConfigurationError, validate_history_max_records
from ..database_id import same_database_id
from ..knowledge.visibility import ACTIVE_COLUMN, ACTIVE_JOIN, ACTIVE_TABLE, COLUMN_DESCRIPTION, TABLE_DESCRIPTION
from .graph_schema import graph_schema
from ..history.identity import GovernedHistoryIdentity
from ..history.sqlite_client import SQLiteClient
from ..history.proof import (
    GovernedHistoryFinalization,
    GovernedHistorySave,
    HistoryProofIssuer,
)
from ..live_db import LIVE_DB_DIALECTS, LiveDbError, LiveDbManager, is_live_dialect, parse_live_target
from ..observability.instrumentation import measure_sql
from ..retrieval.bm25_tfidf import KnowledgeRetriever
from ..utils.log_sanitizer import log_safe_exception, text_fingerprint
from .candidate_feedback import compare_candidate
from .model_candidates import Branches, safe_replacement
from .semantic_coverage import audit, plain_feedback_sql, summary_preserves
from .candidate_selection import Planning, authorized_draft, prepare, proposals_for, disposable_drafts
from .plan_constraints import plan_conflicts
from .relation_proof import trace, conflicts
from .column_binding import validate_column_bindings
from .analytical_consistency import repair_analytical
from .group_extrema import mysql_tied_first
from .result_semantics import check_result_semantics
from .semantic_equivalence import equivalence_warnings, quote_ranking_alias
from .semantic_repair import repair_generation
from .contract_repair import contract_warnings
from .dialect_detector import SQLDialectDetector
from .error_codes import (
    EXECUTION_CONTEXT_REQUIRED,
    GENERATION_FAILED,
    HISTORY_CONTEXT_MISMATCH,
)
from .validator import (
    constrain_read_query,
    internal_tables,
    is_safe_read_query,
    validate_query_scope,
    validate_sql,
)


@dataclass(frozen=True, slots=True)
class _GovernedHistoryBinding:
    session_sha256: str
    generated_sql_sha256: str
    user_query_sha256: str
    identity: GovernedHistoryIdentity
    validation_succeeded: bool
    expires_at: float
    target_database_id: str | int | None


class SQLGenerator:
    """SQL 生成器 - 核心业务逻辑封装"""

    def __init__(self, llm, knowledge_retriever: KnowledgeRetriever,
                 sql_chain: SQLGenerationChain,
                 db_client: Optional[SQLiteClient] = None,
                 config: Optional[Dict] = None,
                 neo4j_client=None,
                 correctness_pipeline=None,
                 history_proof_issuer: HistoryProofIssuer | None = None,
                 live_manager: Optional[LiveDbManager] = None):
        self.llm = llm
        self.knowledge_retriever = knowledge_retriever
        self.sql_chain = sql_chain
        self.db_client = db_client
        self.config = config or {}
        self.neo4j_client = neo4j_client
        self.live_manager = live_manager
        self.correctness_pipeline = correctness_pipeline
        self._history_proof_issuer = history_proof_issuer
        history_capacity = validate_history_max_records(
            self.config.get('history_max_records', 1000),
            key="history_max_records",
        )
        reader = getattr(db_client, 'get_successful_history_for_few_shot', None)
        if (
            isinstance(knowledge_retriever, KnowledgeRetriever)
            and callable(reader)
            and self.config.get('few_shot_enabled', True)
        ):
            db_capacity = getattr(db_client, 'history_max_records', None)
            capacity = min(history_capacity, db_capacity) if isinstance(db_capacity, int) else history_capacity
            knowledge_retriever.bind_few_shot_history(
                reader,
                capacity=capacity,
                dialect=self.config.get('sql_dialect', 'sqlite'),
                governed=correctness_pipeline is not None,
            )
        binding_ttl = self.config.get(
            'governed_history_binding_ttl_seconds', 900
        )
        if (
            isinstance(binding_ttl, bool)
            or not isinstance(binding_ttl, (int, float))
            or not 0 < binding_ttl <= 3600
        ):
            raise ValueError(
                "governed_history_binding_ttl_seconds 必须大于 0 且不超过 3600"
            )
        self._governed_history_binding_capacity = min(history_capacity, 4096)
        self._governed_history_binding_ttl_seconds = float(binding_ttl)
        self._governed_history_digest_key = token_bytes(32)
        self._clock = monotonic
        self._governed_history_bindings: OrderedDict[
            int, _GovernedHistoryBinding
        ] = OrderedDict()
        self._unavailable_governed_history_ids: OrderedDict[int, None] = (
            OrderedDict()
        )
        self._governed_history_lock = Lock()
        self._reserving_history: set[int] = set()

        self.rewrite_chain = QueryRewriteChain(
            llm, prompt_max_length=self.config.get('prompt_max_length', 4000)
        ) if self.config.get('enable_rewrite', False) else None
        self.dialect_detector = SQLDialectDetector(neo4j_client) if neo4j_client else None
        logger.info(f"SQL 生成器初始化完成，方言检测器：{'已启用' if self.dialect_detector else '未启用'}")

    # ==================== 核心共享逻辑 ====================

    def _prepare_query_sync(self, user_query: str) -> str:
        """查询改写（同步版本，避免 asyncio.run 事件循环冲突）"""
        if self.rewrite_chain and not isinstance(user_query, IncrementalSQLQuery):
            return self.rewrite_chain.rewrite(user_query)
        return user_query

    async def _prepare_query_async(self, user_query: str) -> str:
        """异步改写查询。"""
        if self.rewrite_chain and not isinstance(user_query, IncrementalSQLQuery):
            return await self.rewrite_chain.rewrite_async(user_query)
        return user_query

    def _detect_dialect_and_db(self, user_query: str,
                                 target_dialect: Optional[str],
                                 target_database_id: Optional[Any]) -> Tuple[str, Optional[Any]]:
        """检测方言和目标数据库"""
        if isinstance(target_database_id, str) and target_database_id.startswith("live:"):
            target = parse_live_target(target_database_id)
            if target is None or (target_dialect and target_dialect != target[0]):
                raise LiveDbError("活体数据库身份与方言不匹配")
            return target[0], target_database_id
        if target_dialect or target_database_id is not None:
            return target_dialect or self.config.get('sql_dialect', 'sqlite'), target_database_id
        if self.dialect_detector:
            return self.dialect_detector.detect_from_query(user_query)
        return self.config.get('sql_dialect', 'sqlite'), None

    def _validate_governed_dialect(self, dialect: Any) -> str:
        if self.correctness_pipeline is None:
            return dialect
        if not isinstance(dialect, str) or dialect.casefold() != "mysql":
            raise RuntimeConfigurationError(
                "SQL_DIALECT 在启用 SEMANTIC_GOVERNANCE_ENABLED 时仅支持 mysql"
            )
        return "mysql"

    def _parse_dialect(self, dialect: Any) -> str:
        """把活体库品牌方言（oceanbase/goldendb/...）映射到解析方言。

        sqlglot / SQLFluff 只认协议母方言；不映射的话未知方言会让
        constrain/scope/validate 整条链路报「无法解析」。
        """
        if is_live_dialect(dialect):
            return LIVE_DB_DIALECTS[dialect].parse_dialect
        return dialect if isinstance(dialect, str) else "sqlite"

    def _switch_dialect_if_needed(self, dialect: str):
        """显式更改默认方言。并发请求必须通过生成参数传递本次方言。"""
        if dialect and dialect != self.sql_chain.dialect:
            logger.info(f"切换方言：{self.sql_chain.dialect} -> {dialect}")
            self.sql_chain.dialect = dialect
            from ..chain.prompts import SQLPromptTemplates
            self.sql_chain.prompt_templates = SQLPromptTemplates(
                dialect=dialect,
                max_length=getattr(self.sql_chain, 'prompt_max_length', 4000),
            )

    def _get_few_shot_examples(
        self, query: str, *, dialect: str | None = None, target_database_id: str | int | None = None,
        governance_identity: GovernedHistoryIdentity | None = None,
    ) -> str:
        """从当前查询的知识库和方言获取示例。索引异常时不回退旧示例。"""
        retriever = self.knowledge_retriever
        if retriever is None or not self.config.get('few_shot_enabled', True):
            return ""
        top_k = self.config.get('few_shot_top_k', 3)
        if not isinstance(retriever, KnowledgeRetriever):
            # 独立的 MCP 适配器自行绑定检索源。
            if retriever.history_index is None:
                return ""
            return retriever.get_few_shot_examples_formatted(query, top_k=top_k)
        try:
            return retriever.get_few_shot_examples_formatted(
                query, top_k=top_k, dialect=dialect, target_database_id=target_database_id,
                governance_identity=governance_identity,
            )
        except Exception as exc:
            log_safe_exception("few_shot_retrieval", exc, level="warning")
            return ""

    def _prompt_examples(self, ctx: Dict, identity: GovernedHistoryIdentity | None) -> str:
        """固定语义身份后，在发给模型前复核示例。"""
        if not ctx.get('use_few_shot'):
            return ""
        return self._get_few_shot_examples(
            ctx['final_query'], dialect=ctx['detected_dialect'],
            target_database_id=ctx['detected_database_id'], governance_identity=identity,
        )

    def _retrieve_knowledge(self, query: str, database_id: str | int | None, schema_info: Dict) -> List:
        """索引仅提供候选和排名，表、字段及说明以这次读取的结构为准。"""
        candidates = self.knowledge_retriever.retrieve_all(
            query, top_k=self.sql_chain.retrieval_top_k, database_id=database_id
        )
        if not candidates:
            return []
        descriptions = {
            (t["table_name"], None): t.get("table_comment") for t in schema_info.get("tables", [])
        }
        descriptions.update({
            (c.get("table_name"), c["column_name"]): c.get("column_comment")
            for c in schema_info.get("columns", []) if c.get("column_name")
        })
        results = []
        for node, score in candidates:
            source = node.get("database_id")
            if database_id is not None and not same_database_id(
                source if source is not None else node.get("db_id"), database_id
            ):
                continue
            kind, name = node.get("node_type"), node.get("name")
            if kind in ("table", "column"):
                key = (name, None) if kind == "table" else (node.get("table_name"), name)
                if key not in descriptions:
                    continue
                description = descriptions[key] or ""
                node = {**node, "description": description, "content": f"{name} {description}".strip()}
            results.append((node, score))
        logger.info(f"检索到 {len(results)} 个相关知识节点")
        return results

    def _save_history_and_few_shot(
        self,
        user_query: str,
        result: Dict,
        retrieval_query: str,
        session_id: Optional[str],
        governance_identity: GovernedHistoryIdentity | None = None,
        *,
        dialect: str = "sqlite",
    ):
        """保存待执行历史；仅执行成功的记录才会进入 Few-Shot。"""
        if not self.db_client or not result.get('sql'):
            return
        if self.correctness_pipeline is None and not self.config.get('history_auto_save', True):
            return
        validation = result.get('validation')
        if validation:
            validation_status = 'success' if validation.get('valid') else 'fail'
            issues = validation.get('issues')
            if isinstance(issues, (list, tuple)):
                validation_error = '; '.join(
                    issue.get('code')
                    for issue in issues
                    if isinstance(issue, dict) and isinstance(issue.get('code'), str)
                ) or None
            else:
                validation_error = '; '.join(validation.get('errors', [])) or None
        else:
            validation_status = 'pending'
            validation_error = result.get('error')
        if governance_identity is None:
            live_target = parse_live_target(result.get('target_database_id'))
            history_id = self.db_client.save_sql_history(
                user_query=user_query,
                generated_sql=result['sql'],
                session_id=session_id,
                matched_knowledge=result.get('matched_knowledge'),
                retrieval_query=retrieval_query,
                validation_status=validation_status,
                validation_error=validation_error,
                live_dialect=live_target[0] if live_target else None,
                target_database_id=None if live_target else result.get('target_database_id'),
                sql_dialect=dialect,
            )
        elif self._history_proof_issuer is not None:
            command = GovernedHistorySave(
                session_id=session_id,
                user_query=user_query,
                generated_sql=result['sql'],
                matched_knowledge_json=(
                    json.dumps(
                        result.get('matched_knowledge'),
                        ensure_ascii=False,
                    )
                    if result.get('matched_knowledge')
                    else None
                ),
                retrieval_query=retrieval_query,
                validation_status=validation_status,
                validation_error=validation_error,
                semantic_datasource=governance_identity.datasource,
                semantic_dialect=governance_identity.dialect,
                semantic_version=governance_identity.semantic_version,
                semantic_content_sha256=governance_identity.content_sha256,
            )
            proof = self._history_proof_issuer.issue(command)
            history_id = self.db_client.save_governed_sql_history(command, proof)
        else:
            logger.warning("governed_history_save_rejected reason=missing_proof_issuer")
            history_id = None
        if history_id:
            result['history_id'] = history_id
            if (
                self.correctness_pipeline is not None
                and validation_status == 'success'
                and result.get('executable') is True
                and isinstance(history_id, int)
                and not isinstance(history_id, bool)
                and isinstance(session_id, str)
                and session_id
                and isinstance(governance_identity, GovernedHistoryIdentity)
            ):
                self._remember_governed_history_binding(
                    history_id,
                    session_id=session_id,
                    generated_sql=result['sql'],
                    user_query=user_query,
                    identity=governance_identity,
                    target_database_id=result.get('target_database_id'),
                )

    def _identity_digest(self, domain: str, value: str) -> str:
        payload = f"{domain}\0{value}".encode("utf-8")
        return hmac_digest(
            self._governed_history_digest_key, payload, "sha256"
        ).hex()

    @staticmethod
    def _canonical_sql(sql: str, dialect: str) -> str | None:
        try:
            import sqlglot

            statement = sqlglot.parse_one(sql, read=dialect)
            if dialect == "sqlite":
                # SQLite 执行原文。按方言重写会合并 NUMERIC 和 REAL 等不同的类型，
                # 使改过的查询结果被记入原 SQL 的历史。
                return sql.strip().removesuffix(";").rstrip()
            return statement.sql(dialect=dialect)
        except Exception:
            return None

    def _remember_governed_history_binding(
        self,
        history_id: int,
        *,
        session_id: str,
        generated_sql: str,
        user_query: str,
        identity: GovernedHistoryIdentity,
        target_database_id: str | int | None,
    ) -> None:
        canonical_sql = self._canonical_sql(generated_sql, identity.dialect)
        if canonical_sql is None:
            return
        now = self._clock()
        binding = _GovernedHistoryBinding(
            session_sha256=self._identity_digest("session", session_id),
            generated_sql_sha256=self._identity_digest("sql", canonical_sql),
            user_query_sha256=self._identity_digest("question", user_query),
            identity=identity,
            validation_succeeded=True,
            expires_at=now + self._governed_history_binding_ttl_seconds,
            target_database_id=target_database_id,
        )
        with self._governed_history_lock:
            self._prune_governed_history_bindings_locked(now)
            self._governed_history_bindings.pop(history_id, None)
            self._unavailable_governed_history_ids.pop(history_id, None)
            while (
                len(self._governed_history_bindings)
                >= self._governed_history_binding_capacity
            ):
                evicted_history_id, _binding = (
                    self._governed_history_bindings.popitem(last=False)
                )
                self._mark_governed_history_unavailable_locked(evicted_history_id)
            self._governed_history_bindings[history_id] = binding

    def _mark_governed_history_unavailable_locked(self, history_id: int) -> None:
        self._unavailable_governed_history_ids.pop(history_id, None)
        self._unavailable_governed_history_ids[history_id] = None
        while len(self._unavailable_governed_history_ids) > 4096:
            self._unavailable_governed_history_ids.popitem(last=False)

    def _prune_governed_history_bindings_locked(self, now: float) -> None:
        expired = [
            history_id
            for history_id, binding in self._governed_history_bindings.items()
            if binding.expires_at <= now
        ]
        for history_id in expired:
            self._governed_history_bindings.pop(history_id, None)
            self._mark_governed_history_unavailable_locked(history_id)

    def _matching_governed_history_binding(
        self,
        history_id: int,
        *,
        session_id: str,
        sql: str,
        user_query: str | None,
        semantic_version: str | None,
        content_sha256: str | None,
        governance_identity: GovernedHistoryIdentity,
        expected_database_id: str | int | None = None,
    ) -> _GovernedHistoryBinding | None:
        """只核对生成绑定，页面仍有可能因消息已替换而拒绝执行。"""
        canonical_sql = self._canonical_sql(sql, governance_identity.dialect)
        if canonical_sql is None or not isinstance(user_query, str):
            return None
        expected_session = self._identity_digest("session", session_id)
        expected_sql = self._identity_digest("sql", canonical_sql)
        expected_question = self._identity_digest("question", user_query)
        now = self._clock()
        with self._governed_history_lock:
            self._prune_governed_history_bindings_locked(now)
            binding = self._governed_history_bindings.get(history_id)
            if binding is None:
                return None
            if (
                not binding.validation_succeeded
                or not compare_digest(binding.session_sha256, expected_session)
                or not compare_digest(binding.generated_sql_sha256, expected_sql)
                or not compare_digest(binding.user_query_sha256, expected_question)
                or binding.identity != governance_identity
                or (expected_database_id is not None
                    and not same_database_id(binding.target_database_id, expected_database_id))
                or binding.identity.semantic_version != semantic_version
                or binding.identity.content_sha256 != content_sha256
            ):
                return None
            return binding

    def _begin_execution(
        self, history_id: int | None, binding: _GovernedHistoryBinding | None,
        before_execute: Callable[[], bool] | None,
    ) -> bool:
        if binding is None:
            return before_execute is None or before_execute()
        # 校验期间绑定可能被另一窗口消耗。只锁定此 ID，避免在全局锁内等待 SQLite。
        with self._governed_history_lock:
            self._prune_governed_history_bindings_locked(self._clock())
            if (history_id is None or history_id in self._reserving_history
                    or self._governed_history_bindings.get(history_id) is not binding):
                return False
            self._reserving_history.add(history_id)
        try:
            if before_execute is not None and not before_execute():
                return False
            with self._governed_history_lock:
                if (self._governed_history_bindings.get(history_id) is not binding
                        or binding.expires_at <= self._clock()):
                    return False
                del self._governed_history_bindings[history_id]
                self._mark_governed_history_unavailable_locked(history_id)
                return True
        finally:
            with self._governed_history_lock:
                self._reserving_history.discard(history_id)

    def _promote_history_to_few_shot(
        self,
        history_id: int,
        *,
        expected_history: Mapping[str, Any],
        governance_identity: GovernedHistoryIdentity | None,
        dialect: str,
    ) -> None:
        """将真实执行成功的历史记录加入 Few-Shot 索引。"""
        if governance_identity is not None:
            if parse_live_target(expected_history.get('target_database_id')):
                return
            promoted = dict(expected_history)
            promoted.update(
                {
                    'id': history_id,
                    'execution_status': 'success',
                    'governance_validated': True,
                }
            )
            self.knowledge_retriever.add_history_record(
                promoted,
                governance_identity=governance_identity,
            )
            return
        # 普通活体目标不使用本地 Few-Shot，成功执行也不能写入该索引。
        if expected_history.get('is_live_target') or dialect != 'sqlite':
            return
        history = self.db_client.get_history_detail(history_id)
        if (
            isinstance(history, Mapping)
            and not history.get('target_database_id_ambiguous')
            and same_database_id(
                history.get('target_database_id'), expected_history.get('target_database_id')
            )
            and history.get('session_id') == expected_history.get('session_id')
            and history.get('user_query') == expected_history.get('user_query')
            and isinstance(history.get('generated_sql'), str)
            and isinstance(expected_history.get('generated_sql'), str)
            and self._same_sql(
                history['generated_sql'], expected_history['generated_sql'], dialect
            )
            and history.get('validation_status') == 'success'
            and history.get('execution_status') == 'success'
        ):
            self.knowledge_retriever.add_history_record(history)

    def _bound_history(
        self,
        history_id: int,
        *,
        session_id: str | None,
        sql: str,
        user_query: str | None,
        semantic_version: str | None,
        content_sha256: str | None,
        dialect: str,
        live_dialect: str | None,
        governance_identity: GovernedHistoryIdentity | None = None,
        expected_database_id: str | int | None = None,
    ) -> tuple[
        Mapping[str, Any] | None,
        _GovernedHistoryBinding | None,
        str | None,
    ]:
        """Resolve a history row only when all execution identity fields match."""
        if not session_id:
            return None, None, '执行历史与当前会话或 SQL 不匹配'
        history = self.db_client.get_history_detail(history_id)
        if not isinstance(history, Mapping):
            return None, None, '执行历史与当前会话或 SQL 不匹配'
        if history.get('session_id') != session_id:
            return None, None, '执行历史与当前会话或 SQL 不匹配'
        if history.get('target_database_id_ambiguous') or (
            expected_database_id is not None and self.correctness_pipeline is None
            and not live_dialect
            and not same_database_id(history.get('target_database_id'), expected_database_id)
        ):
            return None, None, '执行历史与当前数据库目标不匹配'
        if history.get('validation_status') != 'success':
            return None, None, '执行历史未通过校验'
        marker = history.get('is_live_target')
        if (self.correctness_pipeline is None or marker is not None) and (
            bool(marker) != bool(live_dialect)
            or (live_dialect and history.get('sql_dialect') != live_dialect)
        ):
            return None, None, '执行历史与当前数据库目标不匹配'
        stored_sql = history.get('generated_sql')
        if not isinstance(stored_sql, str) or not self._same_sql(stored_sql, sql, dialect):
            return None, None, '执行历史与当前会话或 SQL 不匹配'

        local_binding = None
        if self.correctness_pipeline is not None:
            identity = governance_identity
            if identity is None:
                return None, None, '执行历史与当前治理上下文不匹配'
            governance_flag = history.get('governance_validated')
            is_unvalidated = governance_flag is False or (
                type(governance_flag) is int and governance_flag == 0
            )
            if (
                not identity.matches_audit_identity(history)
                or semantic_version != identity.semantic_version
                or content_sha256 != identity.content_sha256
                or history.get('user_query') != user_query
                or history.get('execution_status') != 'pending'
                or not is_unvalidated
            ):
                return None, None, '执行历史与当前治理上下文不匹配'
            local_binding = self._matching_governed_history_binding(
                history_id,
                session_id=session_id,
                sql=sql,
                user_query=user_query,
                semantic_version=semantic_version,
                content_sha256=content_sha256,
                governance_identity=identity,
                expected_database_id=expected_database_id,
            )
            if local_binding is None:
                return None, None, '执行历史与当前治理上下文不匹配'
            # 治理示例的知识库身份仅取自本进程已消费的生成绑定。
            history = dict(history, target_database_id=local_binding.target_database_id)
        return history, local_binding, None

    def _same_sql(self, left: str, right: str, dialect: str) -> bool:
        left_canonical = self._canonical_sql(left, dialect)
        right_canonical = self._canonical_sql(right, dialect)
        return left_canonical is not None and left_canonical == right_canonical

    def _history_context_error(
        self,
        message: str,
        *,
        sql: str,
        semantic_version: str | None,
        content_sha256: str | None,
    ) -> Dict[str, Any]:
        if self.correctness_pipeline is not None:
            return self._governed_error_payload(
                code=HISTORY_CONTEXT_MISMATCH,
                message=message,
                semantic_version=semantic_version,
                content_sha256=content_sha256,
                sql=sql,
                stage='safety',
            ) | {'data': None}
        return {'status': 'error', 'error': message, 'data': None}

    def _update_bound_history(
        self,
        history_id: int,
        history: Mapping[str, Any],
        *,
        execution_status: str,
        execution_error: str | None = None,
        execution_result: Any = None,
    ) -> bool:
        if self.correctness_pipeline is not None:
            if self._history_proof_issuer is None:
                return False
            command = GovernedHistoryFinalization(
                history_id=history_id,
                session_id=history['session_id'],
                user_query=history['user_query'],
                generated_sql=history['generated_sql'],
                execution_status=execution_status,
                execution_error=execution_error,
                execution_result_json=(
                    json.dumps(
                        execution_result,
                        ensure_ascii=False,
                        default=str,
                    )
                    if execution_result is not None
                    else None
                ),
                semantic_datasource=history['semantic_datasource'],
                semantic_dialect=history['semantic_dialect'],
                semantic_version=history['semantic_version'],
                semantic_content_sha256=history['semantic_content_sha256'],
            )
            proof = self._history_proof_issuer.issue(command)
            return self.db_client.finalize_governed_sql_execution(command, proof)
        return self.db_client.update_sql_execution(
            history_id=history_id,
            execution_status=execution_status,
            execution_error=execution_error,
            execution_result=execution_result,
            session_id=history['session_id'],
            generated_sql=history['generated_sql'],
            expected_user_query=history.get('user_query'),
            require_validation_success=True,
        )

    def _validate_generation_result(self, result: Dict, dialect: str,
                                    allowed_tables: Optional[List[str]] = None,
                                    allowed_schemas: Optional[List[str]] = None,
                                    visible_table_names: Optional[List[str]] = None,
                                    *, schema_info: Optional[Dict] = None,
                                    live_revision: str | None = None,
                                    user_query: str = "",
                                    allow_adjustment: bool = True,
                                    require_scope_validation: bool = False,
                                    planning: Planning | None = None,
                                    single_turn: bool = True) -> Dict:
        """先走常规校验，再用独立的规划与受限试算挑选候选。"""
        status, draft = result.get("status"), result.get("sql")
        args = dialect, allowed_tables, allowed_schemas, visible_table_names
        extra = dict(schema_info=schema_info, live_revision=live_revision, user_query=user_query,
                     require_scope_validation=require_scope_validation)
        self._validate_single_candidate(result, *args, **extra, allow_adjustment=allow_adjustment)
        names = visible_table_names if visible_table_names is not None else allowed_tables
        if (not allow_adjustment or not single_turn or not user_query or not schema_info or not names
                or isinstance(user_query, IncrementalSQLQuery) or live_revision or require_scope_validation
                or self.correctness_pipeline is not None or parse_live_target(result.get('target_database_id'))
                or not self.config.get("sql_validation_enabled", True)
                or not self.config.get("sql_scope_enforcement", True)
                or status not in ("success", "insufficient_info")
                or (status == "success") != bool(draft)):
            return result

        plan = planning or prepare(user_query, schema_info, dialect)
        if not plan.candidate:
            intent = plan.intent
            if not draft or not intent or not (
                "over" in draft.lower() or intent.projections or intent.numeric_filters or intent.has("流失")
                or (plan.contract and plan.contract.measures) or intent.has("截至|截止到|含当天|含当日|含首尾|编码|代码")
            ):
                return result
        blocked = self.config.get("sql_blocked_tables")
        limit = self.config.get("sql_max_length", 2000)
        accepted = (result.get('validation') or {}).get('valid')
        primary = result['sql'] if accepted else None
        if draft and not authorized_draft(
            draft, dialect, names, allowed_schemas, blocked, limit, independent=bool(plan.candidate),
        ):
            # 识别到的废稿须能完整核对只读范围。只继续验证独立编译的候选。
            if not plan.candidate or not disposable_drafts(
                draft, dialect, names, allowed_schemas, blocked, limit,
            ):
                return result
            primary = draft = None
        options = proposals_for(plan, primary, draft, dialect, schema_info)
        if not options:
            return result

        # 各查询独立完成只读、范围、绑定及两组反例校验，不继承前一个候选的成功状态。
        pool = []
        initial = audit(plan.intent, result, schema_info, dialect, names, allowed_schemas,
                        blocked, limit, plan.contract, goal=plan.goal) if primary else None
        for candidate, strategy in options:
            if strategy == "summary" and primary and not summary_preserves(primary, candidate.sql, dialect):
                continue
            if plan.stepped and strategy == "plan":
                proof = trace(candidate.sql, schema_info, dialect)
                if not proof or proof.unsafe or conflicts(proof, plan.contract):
                    continue
            alternate = {k: v for k, v in result.items() if k not in ("error", "validation")}
            alternate.update(status="success", sql=candidate.sql)
            self._validate_single_candidate(alternate, *args, **extra, allow_adjustment=False)
            validation = alternate.get('validation') or {}
            if not validation.get('valid') or plan_conflicts(user_query, candidate.sql, dialect):
                continue
            feedback = compare_candidate(
                schema_info, dialect, candidate, primary, allowed_tables=names,
                ordered=plan.ordered, require_failure=strategy == "window",
            )
            if not feedback.accept:
                continue
            evidence = audit(plan.intent, alternate, schema_info, dialect, names,
                             allowed_schemas, blocked, limit, plan.contract, goal=plan.goal)
            if evidence and any(k == "width" or k.startswith("source_") for k in evidence.missing):
                continue
            if initial and evidence and feedback.original == "ok" and (
                set(evidence.missing) - set(initial.missing)
                or (strategy in ("summary", "measure", "field") and not initial.missing
                    and not set(evidence.covered) - set(initial.covered))
            ):
                continue
            # 先比约束缺口，再比可确认项、警告和候选来源。不同实现无证据区分时不猜。
            rank = (
                -len(evidence.missing) if evidence else -1,
                len(evidence.covered) if evidence else 0,
                -len(validation.get("business_warnings", ())),
                int(strategy == "plan"),
            )
            validation["business_adjustments"] = [candidate.reason, feedback.evidence]
            validation["candidate_feedback"] = {
                "original": feedback.original, "alternative": feedback.alternative,
                "stages": list(candidate.stages), "columns": candidate.columns,
            }
            pool.append((rank, strategy, alternate))
        if not pool:
            return result
        pool.sort(key=lambda option: option[0], reverse=True)
        rank, strategy, best = pool[0]
        if len(pool) > 1 and pool[1][0] == rank:
            return result
        best["validation"]["selection"] = {
            "considered": len(options) + int(bool(primary)), "eligible": len(pool),
            "selected": strategy, "probes": 2,
        }
        result.pop("error", None)
        result.update(best)
        return result

    def _validate_single_candidate(self, result: Dict, dialect: str,
                                    allowed_tables: Optional[List[str]] = None,
                                    allowed_schemas: Optional[List[str]] = None,
                                    visible_table_names: Optional[List[str]] = None,
                                    *, schema_info: Optional[Dict] = None,
                                    live_revision: str | None = None,
                                    user_query: str = "",
                                    allow_adjustment: bool = True,
                                    require_scope_validation: bool = False) -> Dict:
        """为提取成功的 SQL 附加真实校验结果，供历史与 UI 复用。"""
        if result.get('status') != 'success' or not result.get('sql'):
            return result
        if not require_scope_validation and not self.config.get('sql_validation_enabled', True):
            return result

        sql = result['sql']
        binding_errors = None
        max_length = self.config.get('sql_max_length', 2000)

        def checked_adjustment(adjustment):
            candidate, notes = adjustment
            checked = self._validate_generation_result(
                {**result, 'sql': candidate}, dialect, allowed_tables, allowed_schemas, visible_table_names,
                schema_info=schema_info, live_revision=live_revision, user_query=user_query,
                allow_adjustment=False,
            )
            if checked['validation'].get('valid'):
                checked['validation']['business_adjustments'] = notes
                result.update(checked)
                return True
            return False

        can_adjust = (allow_adjustment and not require_scope_validation and self.correctness_pipeline is None
                      and user_query and not isinstance(user_query, IncrementalSQLQuery))
        if max_length and len(sql) > max_length:
            result['validation'] = {
                'valid': False,
                'syntax_valid': False,
                'execution_valid': False,
                'errors': [f'SQL 长度超过限制（{max_length} 字符）'],
                'warnings': [],
                'formatted_sql': sql,
            }
        else:
            # 普通生成中的跨方言窗口表达式先按目标方言渲染。完整候选仍从长度、只读和授权检查开始。
            if (can_adjust and not live_revision and dialect == 'mysql' and 'qualify' in sql.lower()
                    and (converted := mysql_tied_first(sql, user_query)) and checked_adjustment(converted)):
                return result
            result['validation'] = validate_sql(sql, dialect=dialect)
            if (can_adjust and not live_revision and dialect == 'mysql'
                    and not result['validation'].get('valid')
                    and any('[PRS]' in e for e in result['validation'].get('errors', ()))
                    and (quoted := quote_ranking_alias(sql, user_query)) and checked_adjustment(quoted)):
                return result
            # Hive 日期别名可能被解析为内置函数。仅在原查询与候选都通过授权、
            # 只读和长度检查时，允许修正明确的跨日比较。不能跳过受治理查询的校验。
            if (can_adjust and not live_revision and dialect == 'hive' and schema_info
                    and not result['validation'].get('valid')
                    and any('[PRS]' in e for e in result['validation'].get('errors', ()))
                    and self.config.get('sql_scope_enforcement', True)
                    and (names := visible_table_names if visible_table_names is not None else allowed_tables)
                    and is_safe_read_query(sql, dialect=dialect)
                    and validate_query_scope(sql, allowed_tables=names, allowed_schemas=allowed_schemas,
                                             blocked_tables=self.config.get('sql_blocked_tables'),
                                             dialect=dialect)['valid']
                    and (fixed := repair_analytical(sql, dialect, user_query, schema_info))
                    and checked_adjustment(fixed)):
                return result
            if result['validation'].get('valid'):
                if require_scope_validation or self.config.get('sql_scope_enforcement', True):
                    scope_tables = (
                        visible_table_names if visible_table_names is not None else allowed_tables
                    )
                    scope_schemas = allowed_schemas
                else:
                    # R12: 同执行路径——scope off 仅跳过业务白名单，黑名单无条件生效。
                    scope_tables, scope_schemas = None, None
                scope = validate_query_scope(
                    sql,
                    allowed_tables=scope_tables,
                    allowed_schemas=scope_schemas,
                    blocked_tables=self.config.get('sql_blocked_tables'),
                    dialect=dialect,
                )
                # 先核验表范围，再检查该库原始元数据中的列，避免越界诊断和提示截断误报。
                errors = scope['errors']
                if scope['valid'] and schema_info:
                    if live_revision:
                        names = visible_table_names if visible_table_names is not None else allowed_tables
                        referenced = self._visible_references(names or [], scope)
                        if len({name.lower() for name in referenced}) != len(referenced):
                            errors = ['引用表名大小写有歧义，无法准确核实字段。']
                        elif visible_table_names is not None:
                            try:
                                schema_info = self._complete_live_schema(
                                    schema_info, referenced, result['target_database_id'], live_revision,
                                )
                            except LiveDbError:
                                errors = ['未能在原数据库核实查询引用的字段，请重新生成。']
                    if not errors:
                        warnings = []
                        errors = validate_column_bindings(
                            sql, schema_info, dialect, business_warnings=warnings, user_query=user_query,
                        )
                        binding_errors = errors
                        if warnings:
                            result['validation']['business_warnings'] = warnings
                            result['validation'].setdefault('warnings', []).extend(warnings)
                if errors:
                    result['validation']['valid'] = False
                    result['validation']['execution_valid'] = False
                    result['validation']['errors'].extend(errors)
                elif visible_table_names is not None:
                    # 可见表名仅在当前请求校验使用，消息只携带 SQL 实际引用的可见表。
                    result['allowed_tables'] = self._visible_references(visible_table_names, scope)
        # 仅在校验已进入字段绑定阶段后，才尝试从原 SQL 本身构造业务修正。
        if can_adjust and binding_errors is not None:
            adjustment = repair_generation(
                sql, dialect, schema_info, user_query, binding_errors=binding_errors,
                allow_bridge=bool(scope_tables) and not live_revision,
            )
            if adjustment:
                checked_adjustment(adjustment)
        if (binding_errors is not None and result['validation'].get('valid') and user_query
                and not isinstance(user_query, IncrementalSQLQuery) and not require_scope_validation
                and self.correctness_pipeline is None and not live_revision):
            # 只报告最终 SQL 尚存的冲突，内部候选复核不可造成重复告警。
            diagnostics = contract_warnings(result['sql'], dialect, user_query)
            diagnostics.extend(equivalence_warnings(result['sql'], dialect, user_query))
            diagnostics.extend(plan_conflicts(user_query, result['sql'], dialect))
            for note in diagnostics:
                prior = result['validation'].setdefault('business_warnings', [])
                if note not in prior:
                    prior.append(note)
                    result['validation'].setdefault('warnings', []).append(note)
        if not result['validation'].get('valid'):
            errors = result['validation'].get('errors') or []
            result['status'] = 'error'
            result['error'] = errors[0] if errors else 'SQL 校验未通过'
        return result

    def _complete_live_schema(
        self, schema: Dict, referenced: list[str], database_id: str, revision: str,
    ) -> Dict:
        """只为已通过范围检查的引用补取列，不扩大执行权限或修改提示词快照。"""
        reflected = {c.get('table_name') for c in schema.get('columns', []) if c.get('column_name')}
        missing = set(referenced) - reflected
        if not missing:
            return schema
        extra = self.live_manager.get_target_schema(
            database_id, table_names=sorted(missing), max_tables=len(missing),
            expected_revision=revision,
        )
        columns = extra.get('columns') or []
        if (extra.get('schema') != schema.get('schema')
                or {t.get('table_name') for t in extra.get('tables', [])} != missing
                or {c.get('table_name') for c in columns if c.get('column_name')} != missing):
            raise LiveDbError("无法取得原目标表结构")
        return {**schema, 'columns': [*schema.get('columns', []), *columns]}

    @staticmethod
    def _visible_references(names: List[str], scope: Dict[str, Any]) -> List[str]:
        referenced = {name.rsplit('.', 1)[-1] for name in scope['tables']}
        return sorted(name for name in names if name.lower() in referenced)

    def _attach_execution_scope(self, result: Dict, ctx: Dict[str, Any]) -> None:
        """将本次生成使用的 Schema 边界附在结果上，供执行阶段复核。"""
        tables = {
            table.get('table_name') or table.get('name')
            for table in ctx['schema_info'].get('tables', [])
        }
        if parse_live_target(ctx.get('detected_database_id')):
            database = ctx['schema_info'].get('schema')
        else:
            database = getattr(self.db_client, 'database', None) if self.db_client else None
        result['allowed_schemas'] = [database] if database else []
        # 治理模式下首次校验、自动修复和执行授权必须使用同一份表范围。
        # 在首次校验前补入候选 SQL 引用、但无需向模型展示字段的可见关联表。
        visible = ctx.get('visible_table_names')
        sql = result.get('sql')
        if (self.correctness_pipeline is not None and visible and sql
                and len(sql) <= self.config.get('sql_max_length', 2000)):
            scope = validate_query_scope(
                sql, dialect=self._parse_dialect(ctx['detected_dialect']),
                allowed_tables=visible, allowed_schemas=result['allowed_schemas'],
                blocked_tables=self.config.get('sql_blocked_tables'),
            )
            if scope['valid']:
                tables.update(self._visible_references(visible, scope))
        result['allowed_tables'] = sorted(name for name in tables if name)
        result['target_database_id'] = ctx.get('detected_database_id')

    def _prepare_governed_context(
        self, user_query: str
    ) -> tuple[
        Any | None,
        str,
        str | None,
        str | None,
        GovernedHistoryIdentity | None,
        Dict[str, Any] | None,
    ]:
        """Pin the immutable correctness request before invoking the LLM."""
        if self.correctness_pipeline is None:
            return None, "", None, None, None, None
        request = None
        try:
            request = self.correctness_pipeline.prepare_generation(user_query)
            semantic_context, semantic_version, content_sha256 = (
                self.correctness_pipeline.describe_prepared(request)
            )
            identity = self.correctness_pipeline.describe_prepared_history_identity(
                request
            )
            return (
                request,
                semantic_context,
                semantic_version,
                content_sha256,
                identity,
                None,
            )
        except Exception as exc:
            if request is not None:
                self._discard_prepared_safely(request)
            log_safe_exception("governed_generation_context", exc)
            return None, "", None, None, None, self._governed_error_payload(
                code="CORRECTNESS_UNAVAILABLE",
                message="SQL 正确性校验暂时不可用",
                semantic_version=None,
                content_sha256=None,
                sql=None,
            )

    def _discard_prepared_safely(self, request: Any) -> None:
        if self.correctness_pipeline is None or request is None:
            return
        try:
            self.correctness_pipeline.discard_prepared(request)
        except Exception as exc:
            log_safe_exception("prepared_request_discard", exc)

    def _generation_failure_payload(
        self,
        user_query: str,
        exc: Exception,
        *,
        stage: str,
        semantic_version: str | None = None,
        content_sha256: str | None = None,
    ) -> Dict[str, Any]:
        """Return a fixed public failure while recording only safe diagnostics."""
        log_safe_exception(stage, exc, fingerprint_source=user_query)
        message = (
            "无法使用所选活体数据库的实时表结构，请检查连接、权限及治理配置"
            if isinstance(exc, LiveDbError) else "SQL 生成暂时不可用，请稍后重试"
        )
        if self.correctness_pipeline is None:
            return {
                'sql': None,
                'status': 'error',
                'error': message,
                'raw_response': None,
            }
        result = self._governed_error_payload(
            code=GENERATION_FAILED,
            message=message,
            semantic_version=semantic_version,
            content_sha256=content_sha256,
            sql=None,
            stage='syntax',
        )
        result['user_query'] = user_query
        return result

    @staticmethod
    def _governed_error_payload(
        *,
        code: str,
        message: str,
        semantic_version: str | None,
        content_sha256: str | None = None,
        sql: str | None,
        stage: str = "semantic",
    ) -> Dict[str, Any]:
        return {
            'sql': sql,
            'status': 'error',
            'error': message,
            'semantic_version': semantic_version,
            'content_sha256': content_sha256,
            'validation': {
                'valid': False,
                'issues': [{
                    'code': code,
                    'message': message,
                    'objects': [],
                    'stage': stage,
                }],
            },
            'repair_attempts': 0,
            'executable': False,
        }

    @staticmethod
    def _merge_correctness_result(
        result: Dict[str, Any], correctness, user_query: str
    ) -> None:
        public = {
            'sql': correctness.sql,
            'status': correctness.status,
            'semantic_version': correctness.semantic_version,
            'content_sha256': correctness.content_sha256,
            'validation': correctness.validation.model_dump(mode='json'),
            'repair_attempts': correctness.repair_attempts,
            'executable': correctness.executable,
            'user_query': user_query,
        }
        if correctness.status == 'error':
            public['error'] = (
                correctness.validation.issues[0].message
                if correctness.validation.issues
                else 'SQL 正确性校验暂时不可用'
            )
        result.update(public)

    def _govern_candidate_sync(
        self,
        result: Dict[str, Any],
        user_query: str,
        request: Any,
        semantic_version: str,
        content_sha256: str,
    ) -> None:
        if result.get('status') != 'success' or not result.get('sql'):
            failure = self._governed_error_payload(
                code=GENERATION_FAILED,
                message='未生成可供正确性校验的 SQL',
                semantic_version=semantic_version,
                content_sha256=content_sha256,
                sql=result.get('sql'),
                stage='syntax',
            )
            failure['error'] = result.get('error') or failure['error']
            result.update(failure)
            result['user_query'] = user_query
            return
        correctness = self.correctness_pipeline.process_prepared(
            request=request,
            candidate_sql=result['sql'],
            repair=self.sql_chain.fix_sql_governed,
            allowed_tables=tuple(result.get('allowed_tables') or ()),
            allowed_schemas=tuple(result.get('allowed_schemas') or ()),
        )
        self._merge_correctness_result(result, correctness, user_query)

    async def _govern_candidate_async(
        self,
        result: Dict[str, Any],
        user_query: str,
        request: Any,
        semantic_version: str,
        content_sha256: str,
    ) -> None:
        if result.get('status') != 'success' or not result.get('sql'):
            failure = self._governed_error_payload(
                code=GENERATION_FAILED,
                message='未生成可供正确性校验的 SQL',
                semantic_version=semantic_version,
                content_sha256=content_sha256,
                sql=result.get('sql'),
                stage='syntax',
            )
            failure['error'] = result.get('error') or failure['error']
            result.update(failure)
            result['user_query'] = user_query
            return
        correctness = await self.correctness_pipeline.process_async_prepared(
            request=request,
            candidate_sql=result['sql'],
            repair=self.sql_chain.fix_sql_governed_async,
            allowed_tables=tuple(result.get('allowed_tables') or ()),
            allowed_schemas=tuple(result.get('allowed_schemas') or ()),
        )
        self._merge_correctness_result(result, correctness, user_query)

    # ==================== 公共方法 ====================

    @staticmethod
    def _prompt_schema(schema: Dict, dialect: str,
                       blocked_tables: Optional[List[str]] = None) -> Dict:
        """仅在模型输入中排除禁查表。执行范围仍由原始元数据和校验器决定。"""
        blocked = internal_tables(dialect).union(
            str(name).lower() for name in blocked_tables or () if name
        )
        # 不让残留字段或关系把目录以外的表重新引入候选路径。
        names = {t.get("table_name") for t in schema.get("tables", []) if t.get("table_name")}

        def visible(name):
            return (not names or name in names) and str(name).lower().rsplit(".", 1)[-1] not in blocked

        return {
            **schema,
            "tables": [t for t in schema.get("tables", []) if visible(t.get("table_name"))],
            "columns": [c for c in schema.get("columns", []) if visible(c.get("table_name"))],
            "relationships": [
                edge for edge in schema.get("relationships") or ()
                if visible(edge.get("from_table")) and visible(edge.get("to_table"))
            ],
        }

    def _build_pipeline_context(self, final_query: str, detected_dialect: str,
                                detected_database_id: Optional[Any],
                                use_few_shot: bool) -> Dict[str, Any]:
        """在查询改写完成后组装检索、Schema 与方言上下文。"""
        live_target = parse_live_target(detected_database_id)
        visible_table_names = None
        live_revision = None
        if live_target:
            if self.live_manager is None or (live_target[1] is not None and self.correctness_pipeline is not None):
                raise LiveDbError("活体数据库未装配或未绑定当前语义治理规则")
            live_revision = self.live_manager.target_revision(detected_database_id)
            schema_info = self.live_manager.get_target_schema(
                detected_database_id,
                expected_revision=live_revision,
                user_query=final_query,
                retrieval_top_k=getattr(self.sql_chain, 'retrieval_top_k', 5),
            )
            schema_info = dict(schema_info)
            visible_table_names = schema_info.pop('visible_table_names', None)
            if not schema_info.get('tables'):
                raise LiveDbError("活体数据库没有可用的表结构")
        else:
            schema_info = self._get_schema_info(database_id=detected_database_id)
            if (detected_database_id is not None and self.neo4j_client is not None
                    and not schema_info.get('tables')):
                raise ValueError("目标知识库没有可用的表结构")
        prompt_schema = self._prompt_schema(
            schema_info, detected_dialect, self.config.get("sql_blocked_tables")
        )
        knowledge_results = [] if live_target else self._retrieve_knowledge(
            final_query, detected_database_id, prompt_schema
        )
        self._attach_lineage_notes(
            prompt_schema, final_query, database_id=detected_database_id)
        return {
            'final_query': final_query,
            'detected_dialect': detected_dialect,
            'detected_database_id': detected_database_id,
            'visible_table_names': visible_table_names,
            'live_revision': live_revision,
            'knowledge_results': knowledge_results,
            'use_few_shot': use_few_shot and not live_target,
            'schema_info': schema_info,
            'prompt_schema': prompt_schema,
        }

    def _prepare_pipeline(self, user_query: str, target_dialect: Optional[str],
                          target_database_id: Optional[Any],
                          use_few_shot: bool) -> Dict[str, Any]:
        """同步准备生成上下文。"""
        use_few_shot = use_few_shot and self.config.get('few_shot_enabled', True)
        detected_dialect, detected_database_id = self._detect_dialect_and_db(
            user_query, target_dialect, target_database_id
        )
        detected_dialect = self._validate_governed_dialect(detected_dialect)
        logger.info(f"方言检测结果：dialect={detected_dialect}, database_id={detected_database_id}")
        final_query = self._prepare_query_sync(user_query)
        if self.rewrite_chain:
            logger.info(
                f"查询改写完成：query_id={text_fingerprint(user_query)}, "
                f"input_chars={len(user_query)}, output_chars={len(final_query)}"
            )
        return self._build_pipeline_context(
            final_query, detected_dialect, detected_database_id, use_few_shot
        )

    async def _prepare_pipeline_async(self, user_query: str, target_dialect: Optional[str],
                                      target_database_id: Optional[Any],
                                      use_few_shot: bool) -> Dict[str, Any]:
        """异步准备生成上下文，避免阻塞异步 LLM 查询改写。"""
        use_few_shot = use_few_shot and self.config.get('few_shot_enabled', True)
        detected_dialect, detected_database_id = self._detect_dialect_and_db(
            user_query, target_dialect, target_database_id
        )
        detected_dialect = self._validate_governed_dialect(detected_dialect)
        logger.info(f"方言检测结果：dialect={detected_dialect}, database_id={detected_database_id}")
        final_query = await self._prepare_query_async(user_query)
        if self.rewrite_chain:
            logger.info(
                f"异步查询改写完成：query_id={text_fingerprint(user_query)}, "
                f"input_chars={len(user_query)}, output_chars={len(final_query)}"
            )
        return self._build_pipeline_context(
            final_query, detected_dialect, detected_database_id, use_few_shot
        )

    def _prepare_candidate(self, ctx, user_query, conversation_context):
        if (self.correctness_pipeline is not None or conversation_context or ctx.get('live_revision')
                or parse_live_target(ctx.get('detected_database_id'))
                or isinstance(user_query, IncrementalSQLQuery) or not ctx.get('schema_info')
                or not self.config.get('sql_validation_enabled', True)
                or not self.config.get('sql_scope_enforcement', True)):
            return Planning()
        return prepare(user_query, ctx["schema_info"], self._parse_dialect(ctx["detected_dialect"]))

    @staticmethod
    def _attach_goal(result, planning, branches):
        if planning.goal:
            result["output_goal"] = planning.goal.record()
        if branches and branches.route:
            result["model_route"] = branches.route

    def _compile_steps(self, ctx, planning):
        """完整的分步计划先走与模型相同的权限和校验链。任何不确定性都回到常规生成。"""
        if (not planning.candidate or planning.alternatives or planning.summary
                or (not planning.stepped and len(planning.candidate.stages)<2)
                or not planning.contract or planning.contract.unresolved
                or not isinstance(self.sql_chain, SQLGenerationChain)
                or not self.config.get("sql_compile_steps", True)):
            return
        try:
            dialect = self._parse_dialect(ctx["detected_dialect"])
            schema = ctx["schema_info"]
            question = planning.intent.question
            c = planning.candidate
            result = dict(status="success", sql=c.sql, error=None, raw_response="", thinking="",
                          retrieval_query=ctx["final_query"], matched_knowledge=[])
            self._attach_execution_scope(result, ctx)
            names = ctx.get("visible_table_names")
            if names is None:
                names = result["allowed_tables"]
            if not names or not authorized_draft(
                c.sql, dialect, names, result["allowed_schemas"], self.config.get("sql_blocked_tables"),
                self.config.get("sql_max_length", 2000),
            ):
                return
            self._validate_single_candidate(
                result, dialect, result["allowed_tables"], result["allowed_schemas"],
                visible_table_names=names, schema_info=schema, user_query=question, allow_adjustment=False,
            )
            v = result.get("validation") or {}
            if not v.get("valid") or plan_conflicts(question, c.sql, dialect):
                return
            proof = trace(c.sql, schema, dialect)
            if not proof or proof.unsafe or conflicts(proof, planning.contract):
                return
            # 旧编译器只在字段元数据完整、没有不明基数的关联时允许跳过模型。
            if not planning.stepped:
                if any("?" in edge for edge in proof.joins):
                    return
                if not proof.outputs or any(
                    not c.get("column_type") or type(c.get("is_nullable")) is not bool
                    or type(c.get("is_primary_key")) is not bool
                    for c in schema.get("columns", ())
                    if (str(c.get("table_name")).lower(), str(c.get("column_name")).lower()) in proof.outputs
                ):
                    return
            report = self._audit_result(result, ctx, planning)
            if not report or report.outcome != "ok" or report.missing or report.width != c.columns:
                return
            check = compare_candidate(schema, dialect, c, None, allowed_tables=names)
            if not check.accept:
                return
            v.update(
                business_adjustments=[c.reason, check.evidence],
                candidate_feedback=dict(original=check.original, alternative=check.alternative,
                                        stages=list(c.stages), columns=c.columns),
                selection=dict(considered=1, eligible=1, selected="compiled", probes=2),
                lineage=proof.record(),
            )
            result["plan_review"] = dict(selected="compiled", reason="complete", routes=[])
            return result
        except Exception as exc:
            log_safe_exception("compile_steps", exc)

    def _audit_result(self, result, ctx, planning):
        if (not planning.intent or self.correctness_pipeline is not None
                or parse_live_target(ctx.get("detected_database_id")) or ctx.get("live_revision")
                or not self.config.get("sql_validation_enabled", True)
                or not self.config.get("sql_scope_enforcement", True)
                or not result.get("validation")):
            return None
        names = ctx.get("visible_table_names")
        if names is None:
            names = result.get("allowed_tables")
        report = audit(
            planning.intent, result, ctx["schema_info"], self._parse_dialect(ctx["detected_dialect"]),
            names, result.get("allowed_schemas"), self.config.get("sql_blocked_tables"),
            self.config.get("sql_max_length", 2000), planning.contract, goal=planning.goal,
        )
        if report:
            result["validation"]["semantic_coverage"] = report.record()
        return report

    def _feedback_request(self, result, ctx, planning):
        report = self._audit_result(result, ctx, planning)
        if (not report or not report.missing or not self.config.get("sql_feedback_retry", True)
                or report.outcome in ("skipped", "truncated")
                or not isinstance(self.sql_chain, SQLGenerationChain)
                or isinstance(planning.intent.question, IncrementalSQLQuery)):
            return None
        hints = planning.contract.advice() if planning.contract else ()
        advice = tuple(dict.fromkeys((*report.guidance(), *hints)))[:6]
        request = dict(
            user_query=planning.intent.question, sql=result["sql"], advice=advice,
            dialect=self._parse_dialect(ctx["detected_dialect"]),
            schema_info=ctx.get("prompt_schema", ctx["schema_info"]),
            knowledge_results=ctx.get("knowledge_results"),
        )
        return report, request

    def _consider_regeneration(self, result, ctx, planning, before, response):
        """只接收模型返回的 SQL。复用原授权范围，禁止递归修复、继承临时状态或失败时覆盖原稿。"""
        sql = response.get("sql")
        summary = dict(accepted=False, before=before.record(), status="rejected")
        result["feedback_retry"] = summary
        if response.get("status") != "success" or not sql or sql == result["sql"]:
            return
        sql = plain_feedback_sql(sql, self._parse_dialect(ctx["detected_dialect"]))
        alternate = dict(status="success", sql=sql)
        self._attach_execution_scope(alternate, ctx)
        self._validate_single_candidate(
            alternate, self._parse_dialect(ctx["detected_dialect"]),
            alternate["allowed_tables"], alternate["allowed_schemas"],
            visible_table_names=ctx.get("visible_table_names"), schema_info=ctx["schema_info"],
            user_query=planning.intent.question, allow_adjustment=False,
        )
        validation = alternate.get("validation") or {}
        if not validation.get("valid"):
            return
        paths = trace(sql, ctx["schema_info"], self._parse_dialect(ctx["detected_dialect"]))
        if paths and (paths.unsafe or conflicts(paths, planning.contract)):
            return
        after = self._audit_result(alternate, ctx, planning)
        if not after:
            return
        summary["after"] = after.record()
        prior = result["validation"]
        if (not after.improves(before)
                or not safe_replacement(result['sql'], sql, before, self._parse_dialect(ctx["detected_dialect"]),
                                        ctx["schema_info"])
                or set(validation.get("business_warnings", ())) - set(prior.get("business_warnings", ()))):
            return
        validation["business_adjustments"] = ["按校验和只读试算反馈重新生成，已复核原有约束。"]
        summary.update(accepted=True, status="accepted")
        result.update(alternate)
        result.pop("error", None)

    def _review_generation(self, result, ctx, planning, branches=None):
        try:
            task = self._feedback_request(result, ctx, planning)
            if task:
                before, request = task
                chain = self.sql_chain
                if branches and branches.dynamic:
                    chain = branches.retry_chain(result, before, request)
                    if chain is None:
                        return
                reply = chain.regenerate(**request)
                self._consider_regeneration(result, ctx, planning, before, reply)
        except Exception as exc:
            # 辅助诊断不可导致已有结果丢失，也不把模型错误写入响应。
            result["feedback_retry"] = dict(accepted=False, status="unavailable")
            log_safe_exception("sql_generation_review", exc)

    async def _review_generation_async(self, result, ctx, planning, branches=None):
        try:
            task = self._feedback_request(result, ctx, planning)
            if task:
                before, request = task
                chain = self.sql_chain
                if branches and branches.dynamic:
                    chain = await asyncio.to_thread(branches.retry_chain, result, before, request)
                    if chain is None:
                        return
                reply = await chain.regenerate_async(**request)
                self._consider_regeneration(result, ctx, planning, before, reply)
        except Exception as exc:
            result["feedback_retry"] = dict(accepted=False, status="unavailable")
            log_safe_exception("sql_generation_review_async", exc)

    @measure_sql("datatalk_sql_generation", "sync")
    def generate_sql(self, user_query: str, session_id: Optional[str] = None,
                    auto_save_history: bool = True,
                    use_few_shot: bool = True,
                    target_dialect: Optional[str] = None,
                    target_database_id: Optional[Any] = None,
                    conversation_context: str = "") -> Dict[str, Any]:
        """生成 SQL 的主入口（同步）"""
        logger.info(
            f"开始生成 SQL：query_id={text_fingerprint(user_query)}, chars={len(user_query)}"
        )

        try:
            ctx = self._prepare_pipeline(
                user_query, target_dialect, target_database_id, use_few_shot
            )
        except Exception as exc:
            return self._generation_failure_payload(
                user_query, exc, stage="sql_generator"
            )

        (
            correctness_request,
            semantic_context,
            semantic_version,
            content_sha256,
            governance_identity,
            governance_error,
        ) = self._prepare_governed_context(user_query)
        if governance_error is not None:
            governance_error['user_query'] = user_query
            return governance_error

        try:
            # 7. 生成 SQL
            generation_kwargs = dict(
                user_query=ctx['final_query'],
                dialect=self._parse_dialect(ctx['detected_dialect']),
                schema_info=ctx.get('prompt_schema', ctx['schema_info']),
                knowledge_results=ctx['knowledge_results'],
                session_id=session_id,
                few_shot_examples=self._prompt_examples(ctx, governance_identity),
                conversation_context=conversation_context,
            )
            if self.correctness_pipeline is not None:
                generation_kwargs['semantic_context'] = semantic_context
            planning = self._prepare_candidate(ctx, user_query, conversation_context)
            compiled = self._compile_steps(ctx, planning)
            branches = Branches.start(self, ctx, planning)
            if branches:
                branches.run(branches.before)
            chain = branches.direct(generation_kwargs) if branches else self.sql_chain
            result = compiled or chain.generate(**generation_kwargs)
            self._attach_goal(result, planning, branches)
            self._attach_execution_scope(result, ctx)
            if self.correctness_pipeline is not None:
                self._govern_candidate_sync(
                    result,
                    user_query,
                    correctness_request,
                    semantic_version or '',
                    content_sha256 or '',
                )
            elif not compiled:
                self._validate_generation_result(
                    result,
                    self._parse_dialect(ctx['detected_dialect']),
                    result['allowed_tables'],
                    result['allowed_schemas'],
                    visible_table_names=ctx.get('visible_table_names'),
                    schema_info=ctx['schema_info'],
                    live_revision=ctx.get('live_revision'),
                    user_query=user_query,
                    planning=planning,
                    single_turn=not conversation_context,
                )
                self._review_generation(result, ctx, planning, branches)
                if branches:
                    branches.run(branches.review, result)
        except Exception as exc:
            result = self._generation_failure_payload(
                user_query,
                exc,
                stage="sql_generator",
                semantic_version=semantic_version,
                content_sha256=content_sha256,
            )
        finally:
            self._discard_prepared_safely(correctness_request)

        # 8. 保存历史
        if auto_save_history:
            self._save_history_and_few_shot(
                user_query,
                result,
                ctx['final_query'],
                session_id,
                governance_identity,
                dialect=ctx.get('detected_dialect', 'sqlite'),
            )

        return result

    @measure_sql("datatalk_sql_generation", "async")
    async def generate_sql_async(self, user_query: str, session_id: Optional[str] = None,
                                 auto_save_history: bool = True,
                                 use_few_shot: bool = True,
                                 target_dialect: Optional[str] = None,
                                 target_database_id: Optional[Any] = None,
                                 conversation_context: str = "") -> Dict[str, Any]:
        """生成 SQL 的异步入口"""
        logger.info(
            f"开始异步生成 SQL：query_id={text_fingerprint(user_query)}, chars={len(user_query)}"
        )

        try:
            ctx = await self._prepare_pipeline_async(
                user_query, target_dialect, target_database_id, use_few_shot
            )
        except Exception as exc:
            return self._generation_failure_payload(
                user_query, exc, stage="sql_generator_async"
            )

        (
            correctness_request,
            semantic_context,
            semantic_version,
            content_sha256,
            governance_identity,
            governance_error,
        ) = self._prepare_governed_context(user_query)
        if governance_error is not None:
            governance_error['user_query'] = user_query
            return governance_error

        try:
            # 7. 异步生成 SQL
            generation_kwargs = dict(
                user_query=ctx['final_query'],
                dialect=self._parse_dialect(ctx['detected_dialect']),
                schema_info=ctx.get('prompt_schema', ctx['schema_info']),
                knowledge_results=ctx['knowledge_results'],
                session_id=session_id,
                few_shot_examples=self._prompt_examples(ctx, governance_identity),
                conversation_context=conversation_context,
            )
            if self.correctness_pipeline is not None:
                generation_kwargs['semantic_context'] = semantic_context
            planning = self._prepare_candidate(ctx, user_query, conversation_context)
            compiled = self._compile_steps(ctx, planning)
            branches = Branches.start(self, ctx, planning)
            if branches:
                await branches.arun(branches.before)
            chain = self.sql_chain
            if branches:
                chain = await asyncio.to_thread(branches.direct, generation_kwargs) if branches.dynamic else branches.chain
            result = compiled or await chain.generate_async(**generation_kwargs)
            self._attach_goal(result, planning, branches)
            self._attach_execution_scope(result, ctx)
            if self.correctness_pipeline is not None:
                await self._govern_candidate_async(
                    result,
                    user_query,
                    correctness_request,
                    semantic_version or '',
                    content_sha256 or '',
                )
            elif not compiled:
                self._validate_generation_result(
                    result,
                    self._parse_dialect(ctx['detected_dialect']),
                    result['allowed_tables'],
                    result['allowed_schemas'],
                    visible_table_names=ctx.get('visible_table_names'),
                    schema_info=ctx['schema_info'],
                    live_revision=ctx.get('live_revision'),
                    user_query=user_query,
                    planning=planning,
                    single_turn=not conversation_context,
                )
                await self._review_generation_async(result, ctx, planning, branches)
                if branches:
                    await branches.arun(branches.review, result)
        except Exception as exc:
            result = self._generation_failure_payload(
                user_query,
                exc,
                stage="sql_generator_async",
                semantic_version=semantic_version,
                content_sha256=content_sha256,
            )
        finally:
            self._discard_prepared_safely(correctness_request)

        # 8. 保存历史
        if auto_save_history:
            self._save_history_and_few_shot(
                user_query,
                result,
                ctx['final_query'],
                session_id,
                governance_identity,
                dialect=ctx.get('detected_dialect', 'sqlite'),
            )

        return result

    def _attach_lineage_notes(self, schema_info: Dict[str, Any],
                              user_query: str,
                              database_id: Optional[Any] = None) -> None:
        """按当前知识库检索血缘，把数仓知识注入 schema_info['notes']。

        仅在 Neo4j 图谱可用时执行；检索/查询任何失败都静默降级，
        绝不影响生成主链路。已带 notes（上游已注入）时不重复检索。
        """
        if schema_info.get("notes"):
            return
        client = self.neo4j_client
        if not client or not getattr(client, 'driver', None):
            return
        if isinstance(database_id, str) and database_id.startswith("live:"):
            return
        try:
            from ..lineage import LineageContextBuilder
            builder = LineageContextBuilder(client)
            table_ids = [
                t.get('table_id') or t.get('id')
                for t in schema_info.get('tables', [])
            ]
            notes = builder.build_notes(
                user_query,
                [str(t) for t in table_ids if t],
                database_id=database_id,
            )
            if notes:
                schema_info['notes'] = notes
        except Exception as exc:
            logger.warning(f"血缘上下文注入跳过：{exc}")

    def _get_schema_info(self, database_id: Optional[Any] = None) -> Dict:
        """获取 Schema 信息"""
        # 活体库目标优先：database_id 形如 "live:<dialect>"（字符串标识）
        if isinstance(database_id, str) and database_id.startswith("live:"):
            if self.live_manager is not None:
                return self._get_schema_from_live(database_id[5:])
            logger.warning("活体库 Schema 不可用：live_manager 未装配")
            return {'tables': [], 'columns': [], 'relationships': []}
        if self.neo4j_client is not None:
            if getattr(self.neo4j_client, 'driver', None):
                return self._get_schema_from_neo4j(database_id)
            if database_id is not None:
                return {'tables': [], 'columns': [], 'relationships': []}
        if self.db_client:
            return self._get_schema_from_db(database_id)
        return {'tables': [], 'columns': [], 'relationships': []}

    def _get_schema_from_live(self, dialect: str) -> Dict:
        """从活体数据库反射 Schema（反射失败降级为空 schema，不阻断生成）。"""
        try:
            if not self.live_manager.is_configured(dialect):
                logger.warning(f"活体库 {dialect} 未配置连接，Schema 为空")
                return {'tables': [], 'columns': [], 'relationships': []}
            return self.live_manager.get_schema(dialect)
        except LiveDbError as exc:
            logger.warning(f"活体库 Schema 反射失败 dialect={dialect}: {exc}")
            return {'tables': [], 'columns': [], 'relationships': []}

    def _get_schema_from_neo4j(self, database_id: Optional[Any] = None) -> Dict:
        """从 Neo4j 获取完整 Schema（表 + 列 + 关系）"""
        try:
            if database_id is not None:
                if type(database_id) not in (str, int):
                    return {"tables": [], "columns": [], "relationships": []}
                args = ({"database_id": database_id},)
                table_scope = """
                    MATCH (d:Database)-[:HAS_TABLE|CONTAINS]->(t:Table)
                    WHERE (d.database_id = $database_id OR (d.database_id IS NULL AND d.id = $database_id))
                      AND """ + ACTIVE_TABLE
                relation_scope = """
                    MATCH (d:Database)-[:HAS_TABLE|CONTAINS]->(scoped:Table)
                    WHERE d.database_id = $database_id OR (d.database_id IS NULL AND d.id = $database_id)
                    WITH collect(DISTINCT scoped) AS scope_tables
                    MATCH (t1:Table)-[r:CONNECTS]->(t2:Table)
                    WHERE t1 IN scope_tables AND t2 IN scope_tables AND """
            else:
                args = ()
                table_scope = """
                    MATCH (t:Table)
                    OPTIONAL MATCH (d:Database)-[:HAS_TABLE|CONTAINS]->(t)
                    WITH DISTINCT t, d
                    WHERE (d IS NULL AND trim(toStringOrNull(t.database_id)) <> ''
                           AND (t.schema_owner IS NULL OR t.schema_owner = t.database_id)
                           AND coalesce(t.schema_retired, false) = false
                           AND coalesce(t.is_current, true) = true)
                       OR (d IS NOT NULL AND """ + ACTIVE_TABLE + ")"
                relation_scope = "MATCH (t1:Table)-[r:CONNECTS]->(t2:Table) WHERE "

            tables = self.neo4j_client.execute_query(table_scope + f"""
                OPTIONAL MATCH (t)-[ownership:HAS_COLUMN|CONTAINS|BELONGS_TO]-(c:Column)
                WHERE {ACTIVE_COLUMN}
                WITH DISTINCT d, t, c
                RETURN elementId(t) AS _uid, t.id AS table_id, t.name AS table_name,
                       coalesce(d.database_id, d.id, t.database_id) AS database_id,
                       {TABLE_DESCRIPTION} AS table_comment,
                       collect({{
                           column_name: c.name, column_type: coalesce(c.type, c.data_type),
                           column_comment: {COLUMN_DESCRIPTION},
                           is_primary_key: c.is_primary_key, is_nullable: c.is_nullable,
                           table_name: t.name
                       }}) AS columns
            """, *args)
            relations = self.neo4j_client.execute_query(relation_scope + ACTIVE_JOIN + """
                RETURN elementId(t1) AS _from_uid, elementId(t2) AS _to_uid,
                       t1.name AS from_table, t2.name AS to_table,
                       r.relationship_type AS type, r.join_type AS join_type,
                       r.join_sql AS join_sql, r.from_column AS from_column,
                       r.to_column AS to_column, r.weight AS weight,
                       r.extra_condition AS extra_condition, r.source AS source
            """, *args)
            return graph_schema(tables, relations, database_id)
        except Exception as exc:
            log_safe_exception("neo4j_schema_read", exc, level="warning")
            # 显式选择的知识库不可用时，不能用 SQLite 同名表的字段替代。
            if database_id is not None:
                return {'tables': [], 'columns': [], 'relationships': []}
            return self._get_schema_from_db()

    def _get_schema_from_db(self, database_id: Optional[int] = None) -> Dict:
        """从 SQLite 获取 Schema 信息"""
        if not self.db_client:
            return {'tables': [], 'columns': [], 'relationships': []}

        # 应用 SQLite 客户端一次读取表和字段。兼容只提供分表查询的外部适配器。
        snapshot = self.db_client.get_schema_snapshot() if isinstance(self.db_client, SQLiteClient) else None
        if snapshot is not None and (database_id is None or not self.neo4j_client):
            return snapshot
        tables = snapshot['tables'] if snapshot is not None else self.db_client.get_table_schema()
        if database_id is not None and self.neo4j_client:
            try:
                result = self.neo4j_client.execute_query("""
                    MATCH (d:Database {database_id: $database_id})-[:HAS_TABLE]->(t:Table)
                    WHERE NOT coalesce(t.schema_retired, false)
                    RETURN t.name as table_name
                """, {"database_id": database_id})
                table_names = [r["table_name"] for r in result]
                tables = [t for t in tables if t['table_name'] in table_names]
            except Exception as e:
                log_safe_exception("neo4j_schema_filter", e, level="warning")
                return {'tables': [], 'columns': [], 'relationships': []}

        if snapshot is not None:
            names = {table['table_name'] for table in tables}
            all_columns = [col for col in snapshot['columns'] if col['table_name'] in names]
        else:
            all_columns = [
                col for table in tables
                for col in self.db_client.get_column_schema(table['table_name'])
            ]

        return {'tables': tables, 'columns': all_columns, 'relationships': []}

    # ==================== 其他公共方法 ====================

    @measure_sql("datatalk_sql_execution", "sync")
    def execute_sql(self, sql: str, history_id: Optional[int] = None,
                    allowed_tables: Optional[List[str]] = None,
                    allowed_schemas: Optional[List[str]] = None,
                    user_query: Optional[str] = None,
                    semantic_version: Optional[str] = None,
                    session_id: Optional[str] = None,
                    content_sha256: Optional[str] = None,
                    execution_target: Optional[str] = None, *,
                    expected_database_id: str | int | None = None,
                    expected_target_revision: str | None = None,
                    before_execute: Callable[[], bool] | None = None) -> Dict[str, Any]:
        """执行 SQL。

        execution_target：活体库目标标识 "live:<dialect>"（会话 meta 透传）；
        缺省走本地 SQLite 执行路径，行为与历史版本一致。
        expected_target_revision：生成时的活体目标身份。连接改指后拒绝旧 SQL。
        before_execute：通过执行前复核后再占用消息执行标识，拒绝时保留原结果。
        """
        live_dialect: Optional[str] = None
        if expected_database_id is not None and (
            execution_target is not None or parse_live_target(expected_database_id)
        ) and not same_database_id(execution_target, expected_database_id):
            return {'status': 'error', 'error': '执行目标与所选数据库不匹配', 'data': None}
        if isinstance(execution_target, str) and execution_target.startswith("live:"):
            target = parse_live_target(execution_target)
            if target is None or target[1] is not None:
                return {'status': 'error', 'error': '所选活体数据库未授权直接执行 SQL', 'data': None}
            live_dialect = target[0]
        if expected_target_revision is not None:
            try:
                if (not live_dialect or self.live_manager is None
                        or self.live_manager.target_revision(execution_target) != expected_target_revision):
                    raise LiveDbError('数据库连接目标已变更，请重新选择并生成 SQL')
            except LiveDbError as exc:
                return {'status': 'error', 'error': str(exc), 'data': None}
        # 用户可能在生成后切换会话或数据库，执行方言只取决于本条消息的目标。
        execution_dialect = self._parse_dialect(live_dialect) if live_dialect else "sqlite"

        if self.correctness_pipeline is not None:
            if not user_query or not semantic_version or not content_sha256:
                return self._governed_error_payload(
                    code=EXECUTION_CONTEXT_REQUIRED,
                    message='执行前需要原问题、语义版本和内容摘要',
                    semantic_version=semantic_version,
                    content_sha256=content_sha256,
                    sql=sql,
                ) | {'data': None}
            authorization = self.correctness_pipeline.authorize_execution(
                question=user_query,
                sql=sql,
                expected_semantic_version=semantic_version,
                expected_content_sha256=content_sha256,
                allowed_tables=tuple(allowed_tables or ()),
                allowed_schemas=tuple(allowed_schemas or ()),
            )
            if not authorization.executable:
                public = {
                    'status': 'error',
                    'error': (
                        authorization.validation.issues[0].message
                        if authorization.validation.issues
                        else 'SQL 执行授权失败'
                    ),
                    'data': None,
                    'sql': authorization.sql,
                    'semantic_version': authorization.semantic_version,
                    'content_sha256': authorization.content_sha256,
                    'validation': authorization.validation.model_dump(mode='json'),
                    'repair_attempts': authorization.repair_attempts,
                    'executable': False,
                }
                return public
            take_identity = getattr(
                self.correctness_pipeline,
                'take_authorization_history_identity',
                None,
            )
            candidate_identity = (
                take_identity(authorization) if callable(take_identity) else None
            )
            governance_identity = (
                candidate_identity
                if isinstance(candidate_identity, GovernedHistoryIdentity)
                else None
            )
        else:
            governance_identity = None

        if not live_dialect and not self.db_client:
            return {'status': 'error', 'error': 'SQLite 客户端未连接', 'data': None}
        if live_dialect and self.live_manager is None:
            return {'status': 'error', 'error': '活体库执行器未装配', 'data': None}

        history: Mapping[str, Any] | None = None
        binding = None
        if history_id is not None:
            if (self.correctness_pipeline is None and not session_id
                    and before_execute is None and expected_database_id is None):
                logger.warning("history_update_skipped reason=missing_session")
            else:
                history, binding, history_error = self._bound_history(
                    history_id,
                    dialect=execution_dialect,
                    live_dialect=live_dialect,
                    session_id=session_id,
                    sql=sql,
                    user_query=user_query,
                    semantic_version=semantic_version,
                    content_sha256=content_sha256,
                    governance_identity=governance_identity,
                    expected_database_id=expected_database_id,
                )
                if history_error is not None:
                    return self._history_context_error(
                        history_error,
                        sql=sql,
                        semantic_version=semantic_version,
                        content_sha256=content_sha256,
                    )

        logger.info("准备执行 SQL：sql_id={}", text_fingerprint(sql))

        started = False
        try:
            safety_error = self._get_query_safety_error(
                sql, allowed_tables, allowed_schemas, dialect=execution_dialect
            )
            if safety_error:
                return {'status': 'error', 'error': safety_error, 'data': None}

            started = self._begin_execution(history_id, binding, before_execute)
            if not started:
                return self._history_context_error(
                    '消息或目标数据库已更改，请刷新后重试。', sql=sql,
                    semantic_version=semantic_version, content_sha256=content_sha256,
                )
            max_rows = int(self.config.get('sql_query_max_rows', 500))
            timeout_ms = self.config.get('sql_query_timeout_ms')
            if live_dialect:
                if timeout_ms is None:
                    timeout_ms = 10_000
                # 兼容 MySQL 协议不代表支持同一优化器提示。所有目标另有客户端等待上限。
                constrained_sql = constrain_read_query(
                    sql,
                    max_rows=max_rows,
                    timeout_ms=timeout_ms if live_dialect == 'mysql' else 0,
                    dialect=execution_dialect,
                )
                try:
                    # 预检与连接借出之间仍可换库。工作线程必须复核生成时的目标。
                    options = {}
                    if expected_target_revision is not None:
                        options["expected_revision"] = expected_target_revision
                    results, truncated = self.live_manager.execute(
                        live_dialect, constrained_sql, max_rows=max_rows, timeout_ms=timeout_ms, **options
                    )
                except LiveDbError as exc:
                    if history_id is not None and history is not None:
                        self._update_bound_history(
                            history_id, history,
                            execution_status='fail', execution_error=str(exc),
                        )
                    return {'status': 'error', 'error': str(exc), 'data': None}
            else:
                # SQLite 的超时由客户端看门狗实现。未配置时沿用客户端默认值。
                constrained_sql = constrain_read_query(
                    sql,
                    max_rows=max_rows,
                    dialect=execution_dialect,
                )
                options = {}
                if timeout_ms is not None and isinstance(self.db_client, SQLiteClient):
                    options["timeout_ms"] = timeout_ms
                results, truncated = self.db_client.execute_query_limited(
                    constrained_sql, max_rows=max_rows, **options
                )

            question = history.get("user_query") if history else user_query
            notes = check_result_semantics(sql, execution_dialect, question, results, truncated)
            diagnostics = {"semantic_warnings": notes} if notes else {}
            if history_id is not None and history is not None:
                updated = self._update_bound_history(
                    history_id,
                    history,
                    execution_status='success',
                    execution_result={
                        'row_count': len(results),
                        'data_preview': results[:5],
                        'truncated': truncated,
                        **diagnostics,
                    }
                )
                if not updated:
                    return {
                        'status': 'error',
                        'error': '执行记录状态更新失败',
                        'data': None,
                    }
                if not notes and self.config.get('few_shot_enabled', True) and self.knowledge_retriever is not None:
                    try:
                        self._promote_history_to_few_shot(
                            history_id,
                            expected_history=history,
                            governance_identity=binding.identity if binding else None,
                            dialect=execution_dialect,
                        )
                    except Exception as exc:
                        # 查询和历史写入已成功，示例索引故障不应改写执行结果。
                        log_safe_exception("few_shot_index_update", exc, level="warning")

            return {
                'status': 'success', 'error': None,
                'data': results, 'row_count': len(results), 'truncated': truncated,
                **diagnostics,
            }
        except Exception as exc:
            error_id = log_safe_exception("sql_execute", exc, sql=sql)
            public_error = f"查询执行失败，请联系管理员并提供错误编号 {error_id}"
            if started and history_id is not None and history is not None:
                self._update_bound_history(
                    history_id,
                    history,
                    execution_status='fail',
                    execution_error=public_error,
                )
            return {'status': 'fail', 'error': public_error, 'data': None}

    def _is_safe_query(self, sql: str, dialect: str = "sqlite") -> bool:
        """检查 SQL 是否为单条、无副作用的只读查询。"""
        max_length = self.config.get('sql_max_length', 2000)
        if max_length and len(sql) > max_length:
            return False
        return is_safe_read_query(sql, dialect=dialect)

    def _get_query_safety_error(self, sql: str,
                                allowed_tables: Optional[List[str]],
                                allowed_schemas: Optional[List[str]],
                                *, dialect: str = "sqlite") -> Optional[str]:
        if not self._is_safe_query(sql, dialect):
            return '仅允许执行符合长度限制的单条只读 SELECT 查询'
        if self.config.get('sql_scope_enforcement', True):
            if allowed_tables is None and self.db_client is not None:
                # 活体库目标的 allowed_tables 由生成阶段随 meta 下发；
                # 本地客户端不存在时保持 None（只剩黑名单/系统 schema 防护）
                schema_rows = self.db_client.get_table_schema()
                allowed_tables = [
                    row.get('table_name') for row in schema_rows if row.get('table_name')
                ]
            if allowed_schemas is None:
                database = getattr(self.db_client, 'database', None)
                allowed_schemas = [database] if database else []
        else:
            # R12: 开关仅放宽业务表 scope（任意业务表放行）；应用表内建黑名单与
            # 系统 schema 防护无条件生效，内部表保护绝不依赖该开关。
            allowed_tables = None
            allowed_schemas = None
        scope = validate_query_scope(
            sql,
            allowed_tables=allowed_tables,
            allowed_schemas=allowed_schemas,
            blocked_tables=self.config.get('sql_blocked_tables'),
            dialect=dialect,
        )
        return '；'.join(scope['errors']) if not scope['valid'] else None

    def _repair_schema(self, history: Mapping[str, Any], dialect: str) -> Optional[Dict]:
        """只向修复模型提供原 SQL 引用且当前来源仍可见的表。"""
        if history.get('target_database_id_ambiguous'):
            return None
        target = history.get('target_database_id')
        if target is None:
            schema = self._get_schema_from_db()
        elif str(target).startswith('live:') or not getattr(self.neo4j_client, 'driver', None):
            return None
        else:
            schema = self._get_schema_info(database_id=target)
        if not schema.get('tables'):
            return None

        names = [table['table_name'] for table in schema['tables'] if table.get('table_name')]
        database = getattr(self.db_client, 'database', None)
        scope = validate_query_scope(
            history['generated_sql'], dialect=dialect,
            allowed_tables=names, allowed_schemas=[database] if database else [],
            blocked_tables=self.config.get('sql_blocked_tables'),
        )
        if not scope['valid']:
            return None
        used = set(self._visible_references(names, scope))
        return {
            'tables': [t for t in schema['tables'] if t.get('table_name') in used],
            'columns': [c for c in schema.get('columns', []) if c.get('table_name') in used],
            'relationships': [
                rel for rel in schema.get('relationships', [])
                if rel.get('from_table') in used and rel.get('to_table') in used
            ],
        }

    def fix_and_retry(self, history_id: int, error: str, *,
                      session_id: Optional[str] = None) -> Dict[str, Any]:
        """修复本会话的普通本地查询。原历史保留，修复结果按生成流程独立校验和记录。"""
        if self.correctness_pipeline is not None:
            return {
                'status': 'error',
                'error': '语义治理模式下请重新生成 SQL',
                'data': None,
            }
        if not self.db_client:
            return {'status': 'error', 'error': 'SQLite 客户端未连接'}
        unavailable = {
            'status': 'error', 'data': None,
            'error': '无法确认原 SQL 的会话、目标或表范围，请选择原目标重新生成 SQL',
        }
        if not session_id:
            return unavailable
        history = self.db_client.get_history_detail(history_id)
        # 活体历史只保存方言，不保存连接身份。旧版未知来源和治理记录同样不能转成本地执行。
        if (not history or history.get('session_id') != session_id
                or history.get('target_database_id_ambiguous')
                or history.get('is_live_target') != 0
                or history.get('governance_validated')
                or any(history.get(key) is not None for key in (
                    'semantic_datasource', 'semantic_dialect', 'semantic_version', 'semantic_content_sha256',
                ))
                or not history.get('sql_dialect') or not history.get('generated_sql')):
            return unavailable
        dialect = self._parse_dialect(history['sql_dialect'])
        if not self._is_safe_query(history['generated_sql'], dialect):
            return unavailable
        schema = self._repair_schema(history, dialect)
        if schema is None:
            return unavailable

        candidate = self.sql_chain.fix_sql(
            sql=history['generated_sql'], error=error, schema_info=schema, dialect=dialect,
        )
        if candidate.get('status') != 'success' or not candidate.get('sql'):
            return candidate
        self._attach_execution_scope(candidate, {
            'schema_info': schema, 'detected_database_id': history.get('target_database_id'),
        })
        self._validate_generation_result(
            candidate, dialect, candidate['allowed_tables'], candidate['allowed_schemas'],
            schema_info=schema,
            user_query=history['user_query'],
            require_scope_validation=True,
        )
        if not candidate.get('validation', {}).get('valid'):
            return {'status': 'error', 'data': None, 'error': candidate.get('error') or '修复校验失败'}
        # 在模型调用期间删除或更改过的历史不能继续执行。
        if self.db_client.get_history_detail(history_id) != history:
            return unavailable
        self._save_history_and_few_shot(
            history['user_query'], candidate, history.get('retrieval_query') or history['user_query'],
            session_id, dialect=history['sql_dialect'],
        )
        execution = self.execute_sql(
            candidate['sql'], history_id=candidate.get('history_id'), session_id=session_id,
            user_query=history['user_query'], allowed_tables=candidate['allowed_tables'],
            allowed_schemas=candidate['allowed_schemas'],
        )
        return {**candidate, **execution, 'source_history_id': history_id}

    def get_statistics(self) -> Dict:
        """获取统计信息"""
        stats = {
            'chain_stats': self.sql_chain.get_stats(),
            'retriever_stats': {
                'document_count': self.knowledge_retriever.retriever.get_document_count()
            }
        }
        if self.db_client:
            stats['history_stats'] = self.db_client.get_statistics()
        return stats

    def detect_dialect(self, user_query: str) -> Tuple[str, Optional[Any]]:
        """检测用户查询的目标数据库方言"""
        if self.dialect_detector:
            return self.dialect_detector.detect_from_query(user_query)
        return self.config.get('sql_dialect', 'sqlite'), None


def create_sql_generator(
    llm,
    neo4j_client,
    db_client,
    config: Optional[Dict] = None,
    embedding_factory: Optional = None,
    correctness_pipeline=None,
    history_proof_issuer: HistoryProofIssuer | None = None,
) -> SQLGenerator:
    """创建 SQL 生成器工厂函数"""
    from ..retrieval.schema_search import SchemaTable, active_tables

    config = config or {}

    # 1. 从 Neo4j 同步知识到检索器
    knowledge_nodes = neo4j_client.get_schema_metadata() if neo4j_client else {'tables': [], 'columns': []}

    # 2. 构建检索器
    knowledge_retriever = KnowledgeRetriever(config=config, embedding_factory=embedding_factory)

    documents = []
    metadata = []
    schema_tables = []
    for table in active_tables(knowledge_nodes.get('tables', [])):
        doc = f"{table.get('name', '')} {table.get('description', '')}"
        if doc.strip():
            documents.append(doc)
            schema_tables.append(SchemaTable.from_graph(table))
            metadata.append({
                'node_type': 'table',
                'name': table.get('name', ''),
                'description': table.get('description', ''),
                'database_id': table.get('database_id'),
            })

    # 3. 创建 SQL 生成链
    sql_chain = SQLGenerationChain(
        llm=llm,
        dialect=config.get('sql_dialect', 'sqlite'),
        retrieval_top_k=config.get('retrieval_top_k', 5),
        prompt_max_length=config.get('prompt_max_length', 4000),
    )

    # 4. 创建 SQL 生成器
    generator = SQLGenerator(
        llm=llm,
        knowledge_retriever=knowledge_retriever,
        sql_chain=sql_chain,
        db_client=db_client,
        config=config,
        correctness_pipeline=correctness_pipeline,
        history_proof_issuer=history_proof_issuer,
    )
    # 工厂沿用配置方言，不自动选取图谱中的第一个库。显式选库时从原图谱读取结构。
    generator.neo4j_client = neo4j_client

    # 5. 构建知识库索引
    if documents:
        knowledge_retriever.retriever.index_documents(
            documents, metadata, schema_tables=tuple(schema_tables),
        )

    # 6. 构建 Few-Shot 索引
    if db_client and config.get('few_shot_enabled', True):
        try:
            if correctness_pipeline is not None:
                history_records = []
                knowledge_retriever.build_few_shot_index([])
            else:
                history_records = db_client.get_successful_history_for_few_shot(
                    limit=min(100, config.get('history_max_records', 1000)),
                    dialect=config.get('sql_dialect', 'sqlite'),
                )
                knowledge_retriever.build_few_shot_index(history_records)
            logger.info(f"Few-Shot 索引构建完成，共 {len(knowledge_retriever.history_records)} 条成功记录")
        except Exception as e:
            logger.warning(f"构建 Few-Shot 索引失败：{e}")

    return generator
