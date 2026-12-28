"""
应用上下文 - 统一管理所有组件的生命周期
替代原有的全局单例模式
"""
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from types import MappingProxyType
from typing import Any, Dict, cast

from loguru import logger

from core.config_validation import RuntimeConfigurationError, validate_runtime_config
from core.utils.log_sanitizer import log_safe_exception

_CURRENT_GOVERNANCE_PIPELINE = object()
_MISSING_COMPONENT = object()

_LLM_RELOAD_KEYS = frozenset({
    "llm_provider",
    "llm_model",
    "llm_api_key",
    "llm_base_url",
})
_EMBEDDING_RELOAD_KEYS = frozenset({
    "embedding_provider",
    "embedding_model",
    "embedding_api_key",
    "embedding_api_base",
    "faiss_embedding_dim",
})
_GOVERNANCE_RELOAD_KEYS = frozenset({
    "semantic_governance_enabled",
    "semantic_model_dir",
    "semantic_datasource",
    "semantic_context_max_chars",
    "semantic_context_max_items",
    "sql_repair_max_attempts",
    "sql_explain_enabled",
    "sql_explain_timeout_ms",
    "sql_explain_max_estimated_rows",
    "sql_dialect",
    "sql_max_length",
    "sql_query_max_rows",
    "sql_query_timeout_ms",
    "sql_scope_enforcement",
    "sql_blocked_tables",
    "max_prepared_requests",
    "prepared_request_ttl_seconds",
    "governed_history_binding_ttl_seconds",
})


class _FrozenList(tuple):
    """Immutable list representation that can be thawed back to a list."""


class _FrozenTuple(tuple):
    """Immutable tuple representation that preserves the source container."""


class _FrozenSet(frozenset):
    """Immutable set representation that can be thawed back to a set."""


class _FrozenFrozenSet(frozenset):
    """Immutable frozenset representation preserving the source container."""


def _freeze_config_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({
            deepcopy(key): _freeze_config_value(item)
            for key, item in value.items()
        })
    if isinstance(value, _FrozenList):
        return _FrozenList(_freeze_config_value(item) for item in value)
    if isinstance(value, _FrozenTuple):
        return _FrozenTuple(_freeze_config_value(item) for item in value)
    if isinstance(value, list):
        return _FrozenList(_freeze_config_value(item) for item in value)
    if isinstance(value, tuple):
        return _FrozenTuple(_freeze_config_value(item) for item in value)
    if isinstance(value, _FrozenSet):
        return _FrozenSet(_freeze_config_value(item) for item in value)
    if isinstance(value, _FrozenFrozenSet):
        return _FrozenFrozenSet(_freeze_config_value(item) for item in value)
    if isinstance(value, set):
        return _FrozenSet(_freeze_config_value(item) for item in value)
    if isinstance(value, frozenset):
        return _FrozenFrozenSet(_freeze_config_value(item) for item in value)
    if isinstance(value, bytearray):
        return bytes(value)
    return deepcopy(value)


def _thaw_config_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            deepcopy(key): _thaw_config_value(item)
            for key, item in value.items()
        }
    if isinstance(value, _FrozenList):
        return [_thaw_config_value(item) for item in value]
    if isinstance(value, _FrozenTuple):
        return tuple(_thaw_config_value(item) for item in value)
    if isinstance(value, list):
        return [_thaw_config_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_thaw_config_value(item) for item in value)
    if isinstance(value, _FrozenSet):
        return {_thaw_config_value(item) for item in value}
    if isinstance(value, _FrozenFrozenSet):
        return frozenset(_thaw_config_value(item) for item in value)
    if isinstance(value, set):
        return {_thaw_config_value(item) for item in value}
    if isinstance(value, frozenset):
        return frozenset(_thaw_config_value(item) for item in value)
    return deepcopy(value)


def _freeze_config(config: Mapping[str, Any]) -> Mapping[str, Any]:
    return cast(Mapping[str, Any], _freeze_config_value(config))


def _thaw_config(config: Mapping[str, Any]) -> Dict[str, Any]:
    return cast(Dict[str, Any], _thaw_config_value(config))


def _merge_config(
    config: Mapping[str, Any], updates: Mapping[str, Any]
) -> Mapping[str, Any]:
    merged = _thaw_config(config)
    merged.update(cast(Dict[str, Any], _thaw_config_value(updates)))
    return _freeze_config(merged)


def _merge_model_config(
    config: Mapping[str, Any], updates: Mapping[str, Any], *, prefix: str, endpoint: str
) -> Mapping[str, Any]:
    """热重载的局部更新不能把原地址或密钥隐式带给另一个模型服务。"""
    changes = dict(updates)
    provider = f"{prefix}_provider"
    switched = provider in changes and changes[provider] != config.get(provider)
    if switched:
        changes.setdefault(endpoint, "")
    if switched or (endpoint in changes and changes[endpoint] != config.get(endpoint, "")):
        changes.setdefault(f"{prefix}_api_key", "")
    return _merge_config(config, changes)


class ApplicationConfigurationError(ValueError):
    """Stable public error raised for invalid application configuration."""


@dataclass(frozen=True)
class _ComponentGraphSnapshot:
    """One internally consistent application graph used to build a reload."""

    config: Mapping[str, Any]
    llm: Any
    embedding_factory: Any
    knowledge_retriever: Any
    sql_chain: Any
    semantic_registry: Any
    correctness_pipeline: Any
    sql_generator: Any


class ApplicationContext:
    """应用上下文 - 统一管理 LLM、数据库、检索器等组件"""

    def __init__(self, config: Mapping[str, Any]):
        """
        初始化应用上下文

        Args:
            config: 配置字典（从 config.py 读取）
        """
        self._reload_lock = RLock()
        self._config = _freeze_config(config)
        from core.history.proof import create_history_proof_pair

        (
            self._history_proof_issuer,
            self._history_proof_verifier,
        ) = create_history_proof_pair()
        self._initialized = False
        self._initialization_error = None

        # 组件实例（延迟初始化）
        self._llm = None
        self._neo4j_client = None
        self.graph_versions = None
        self.initial_graph_revision = None
        self.graph_index_failed = False
        self._db_client = None
        self._conversation_store = None
        self._embedding_factory = None
        self._knowledge_retriever = None
        self._sql_generator = None
        self._sql_chain = None
        self._semantic_registry = None
        self._correctness_pipeline = None
        # 多 Agent 组件
        self._metadata_service = None
        self._context_manager = None
        self._agent_service = None
        # 活体库执行器：config 可注入（测试/嵌入式），缺省从环境变量构建
        from core.live_db import LiveDbManager
        injected = config.get("live_db_manager")
        self._live_manager = injected if injected is not None else LiveDbManager()

    @property
    def config(self) -> Dict[str, Any]:
        with self._reload_lock:
            return _thaw_config(self._config)

    @config.setter
    def config(self, _value: Mapping[str, Any]) -> None:
        with self._reload_lock:
            raise ApplicationConfigurationError(
                "config 是只读快照；请使用 reload 方法更新配置"
            )

    @property
    def llm(self):
        with self._reload_lock:
            return self._llm

    @property
    def neo4j_client(self):
        with self._reload_lock:
            return self._neo4j_client

    @property
    def db_client(self):
        with self._reload_lock:
            return self._db_client

    @property
    def conversation_store(self):
        with self._reload_lock:
            return self._conversation_store

    @property
    def embedding_factory(self):
        with self._reload_lock:
            return self._embedding_factory

    @property
    def knowledge_retriever(self):
        with self._reload_lock:
            return self._knowledge_retriever

    @property
    def live_manager(self):
        with self._reload_lock:
            return self._live_manager

    @property
    def sql_generator(self):
        with self._reload_lock:
            return self._sql_generator

    @property
    def sql_chain(self):
        with self._reload_lock:
            return self._sql_chain

    @property
    def semantic_registry(self):
        with self._reload_lock:
            return self._semantic_registry

    @property
    def correctness_pipeline(self):
        with self._reload_lock:
            return self._correctness_pipeline

    @property
    def metadata_service(self):
        with self._reload_lock:
            return self._metadata_service

    @property
    def context_manager(self):
        with self._reload_lock:
            return self._context_manager

    @property
    def agent_service(self):
        with self._reload_lock:
            return self._agent_service

    @property
    def initialization_error(self):
        with self._reload_lock:
            return self._initialization_error

    @property
    def is_initialized(self) -> bool:
        with self._reload_lock:
            return self._initialized

    def ensure_initialized(self) -> bool:
        """确保所有组件已初始化"""
        if self._initialized:
            return True

        logger.info("开始初始化系统组件...")

        try:
            self._validate_candidate_config(self._config)
            self._init_llm()
            self._init_neo4j()
            self._init_db()
            self._init_embedding()
            self._init_retriever()
            self._init_sql_chain()
            self._init_governance()
            self._init_sql_generator()
            self._metadata_service, self._agent_service = self._build_agent_services(
                self._snapshot_component_graph()
            )
            self._load_knowledge_base()
            self._load_few_shot_history()

            self._initialized = True
            self._initialization_error = None
            logger.info("系统初始化完成")
            return True

        except ApplicationConfigurationError as exc:
            self._initialization_error = str(exc)
            logger.error("系统初始化失败：{}", self._initialization_error)
            self.shutdown()
            self._initialized = False
            return False
        except Exception as e:
            self._initialization_error = "系统初始化失败"
            log_safe_exception("application_startup", e)
            self.shutdown()
            self._initialized = False
            return False

    def _init_llm(self):
        """初始化 LLM"""
        from core.llm_factory import create_llm
        self._llm = create_llm(
            provider=self._config.get('llm_provider', 'openai'),
            model=self._config.get('llm_model', 'gpt-4'),
            api_key=self._config.get('llm_api_key', ''),
            base_url=self._config.get('llm_base_url', '')
        )
        logger.info(f"LLM 初始化成功：{self._config.get('llm_provider')}/{self._config.get('llm_model')}")

    def _init_neo4j(self):
        """初始化 Neo4j 客户端"""
        from core.knowledge.neo4j_client import Neo4jClient
        self._neo4j_client = Neo4jClient(
            uri=self._config.get('neo4j_uri', 'bolt://localhost:7687'),
            user=self._config.get('neo4j_user', 'neo4j'),
            password=self._config.get('neo4j_password', 'neo4j@123'),
            database=self._config.get('neo4j_database', 'neo4j'),
            max_connection_pool_size=self._config.get('neo4j_max_pool_size', 50),
            connection_timeout=self._config.get('neo4j_connection_timeout', 30),
            graph_max_nodes=self._config.get('graph_max_nodes', 10000),
            graph_max_edges=self._config.get('graph_max_edges', 20000),
            graph_max_depth=self._config.get('graph_max_depth', 20),
            graph_max_string_length=self._config.get('graph_max_string_length', 10000),
        )
        neo4j_enabled = self._config.get('neo4j_enabled', False)
        if neo4j_enabled:
            if not self._neo4j_client.connect():
                logger.warning("Neo4j 连接失败，将使用 SQLite 元数据模式")
        else:
            logger.info("Neo4j 未启用，使用 SQLite 元数据模式")

    def _init_db(self):
        """初始化 SQLite 客户端"""
        from core.history.sqlite_client import SQLiteClient
        default_path = str(Path(__file__).parents[1] / "data" / "text2sql.db")
        path = self._config.get('sqlite_path', default_path)
        self._db_client = SQLiteClient(
            path=path,
            history_max_records=self._config.get('history_max_records', 1000),
            governance_proof_verifier=self._history_proof_verifier,
        )
        if not self._db_client.connect():
            logger.warning("SQLite 连接失败，历史记录功能可能不可用")

        # 会话存储（对话工作台）：文件模式与应用同库，内存模式独立于历史库。
        # 仅依赖 sqlite_path，不参与 LLM/Embedding 热重载组件图。
        from core.conversation.store import ConversationStore
        try:
            self._conversation_store = ConversationStore(
                path=path,
                max_conversations=self._config.get('conversation_max_records', 500),
            )
        except Exception as e:
            self._conversation_store = None
            logger.warning(f"会话存储初始化失败：{e}")

        # 显式对话上下文管理器：多 Agent 任务状态持久化
        from core.conversation.context_manager import ConversationContextManager
        try:
            self._context_manager = ConversationContextManager(
                db_path=self._conversation_store.database if self._conversation_store is not None else path,
                require_conversation=self._conversation_store is not None,
            )
        except Exception as e:
            self._context_manager = None
            logger.warning(f"对话上下文管理器初始化失败：{e}")

    def _init_embedding(self):
        """初始化 Embedding Factory"""
        from core.embedding_factory import EmbeddingFactory
        self._embedding_factory = EmbeddingFactory(
            provider=self._config.get('embedding_provider', 'dashscope'),
            model=self._config.get('embedding_model', 'text-embedding-v1'),
            api_key=self._config.get('embedding_api_key', ''),
            api_base=self._config.get('embedding_api_base', '')
        )
        logger.info(f"Embedding 工厂初始化：{self._config.get('embedding_provider')}/{self._config.get('embedding_model')}")

    def _init_retriever(self):
        """初始化知识检索器"""
        from core.retrieval.bm25_tfidf import KnowledgeRetriever
        self._knowledge_retriever = KnowledgeRetriever(
            config=self._retriever_config(self._config),
            embedding_factory=self._embedding_factory
        )

    @staticmethod
    def _retriever_config(config: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            'bm25_k1': config.get('bm25_k1', 1.5),
            'bm25_b': config.get('bm25_b', 0.75),
            'bm25_weight': config.get('bm25_weight', 0.6),
            'dense_weight': config.get('dense_weight', 0.4),
            'embedding_dim': config.get('faiss_embedding_dim', 1536),
            'index_type': config.get('faiss_index_type', 'flat')
            if config.get('faiss_enabled', True) else None,
            'few_shot_enabled': config.get('few_shot_enabled', True),
            'few_shot_top_k': config.get('few_shot_top_k', 3),
            'few_shot_min_similarity': config.get('few_shot_min_similarity', 0.5),
        }

    @staticmethod
    def _generator_config(config: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            'enable_rewrite': False,
            'history_auto_save': config.get('history_auto_save', True),
            'few_shot_enabled': config.get('few_shot_enabled', True),
            'few_shot_top_k': config.get('few_shot_top_k', 3),
            'sql_dialect': config.get('sql_dialect', 'sqlite'),
            'sql_validation_enabled': config.get('sql_validation_enabled', True),
            'sql_model_routing': config.get('sql_model_routing', True),
            'sql_model_planning': config.get('sql_model_planning', True),
            'sql_feedback_retry': config.get('sql_feedback_retry', True),
            'sql_max_length': config.get('sql_max_length', 2000),
            'sql_query_max_rows': config.get('sql_query_max_rows', 500),
            'sql_query_timeout_ms': config.get('sql_query_timeout_ms', 10000),
            'sql_scope_enforcement': config.get('sql_scope_enforcement', True),
            'sql_blocked_tables': _thaw_config_value(
                config.get('sql_blocked_tables')
            ),
            'prompt_max_length': config.get('prompt_max_length', 4000),
            'history_max_records': config.get('history_max_records', 1000),
            'governed_history_binding_ttl_seconds': config.get(
                'governed_history_binding_ttl_seconds', 900
            ),
        }

    def _init_sql_chain(self):
        """初始化 SQL 生成链"""
        from core.chain.sql_chain import SQLGenerationChain
        self._sql_chain = SQLGenerationChain(
            llm=self._llm,
            dialect=self._config.get('sql_dialect', 'sqlite'),
            retrieval_top_k=self._config.get('retrieval_top_k', 5),
            prompt_max_length=self._config.get('prompt_max_length', 4000),
        )

    @staticmethod
    def _resolve_semantic_model_dir(config: Mapping[str, Any]) -> Path:
        from core.semantic.storage import lexical_absolute, validate_no_symlink_path

        model_dir = Path(config.get('semantic_model_dir', 'semantic_models'))
        if model_dir.is_absolute():
            return validate_no_symlink_path(model_dir)
        project_root = lexical_absolute(Path(__file__).parents[1])
        return validate_no_symlink_path(
            project_root / model_dir,
            anchor=project_root,
        )

    @staticmethod
    def _validate_candidate_config(config: Mapping[str, Any]) -> None:
        try:
            validate_runtime_config(config)
        except RuntimeConfigurationError as exc:
            raise ApplicationConfigurationError(str(exc)) from None

    def _build_governance_components(self, config: Mapping[str, Any]):
        """Compile and validate a complete candidate pair before publication."""
        self._validate_candidate_config(config)
        if not config.get('semantic_governance_enabled', False):
            return None, None

        from core.semantic.compiler import SemanticCompiler
        from core.semantic.context import SemanticContextBuilder
        from core.semantic.registry import SemanticRegistry
        from core.semantic.validator import SemanticSQLValidator
        from core.sql.correctness import CorrectnessPipeline
        from core.sql.preflight import MySQLExplainPreflight

        try:
            model_dir = self._resolve_semantic_model_dir(config)
            datasource = config.get('semantic_datasource', 'default')
            source = model_dir / f"{datasource}.yaml"
            compiled_root = model_dir / '.compiled'
            compiled = SemanticCompiler().compile_file(source, compiled_root)
            registry = SemanticRegistry(compiled_root, datasource)
            if registry.load_active() != compiled:
                raise ApplicationConfigurationError("语义编译后激活版本已变化")
            context_builder = SemanticContextBuilder(
                max_chars=config.get('semantic_context_max_chars', 2400),
                max_items=config.get('semantic_context_max_items', 24),
            )
            preflight = None
            if config.get('sql_explain_enabled', False):
                preflight = MySQLExplainPreflight(
                    self._db_client,
                    timeout_ms=config.get('sql_explain_timeout_ms', 3000),
                    max_estimated_rows=config.get(
                        'sql_explain_max_estimated_rows', 0
                    ),
                )
            pipeline = CorrectnessPipeline(
                registry=registry,
                context_builder=context_builder,
                semantic_validator=SemanticSQLValidator(),
                preflight=preflight,
                max_repair_attempts=config.get('sql_repair_max_attempts', 1),
                blocked_tables=tuple(config.get('sql_blocked_tables') or ()),
                max_sql_length=config.get('sql_max_length', 2000),
                max_prepared_requests=config.get('max_prepared_requests', 256),
                prepared_request_ttl_seconds=config.get(
                    'prepared_request_ttl_seconds', 120.0
                ),
            )
            return registry, pipeline
        except Exception as exc:
            log_safe_exception("semantic_governance_config", exc)
            raise ApplicationConfigurationError("语义治理配置无效") from None

    def _init_governance(self) -> None:
        """Initialize the optional governed snapshot and pipeline."""
        registry, pipeline = self._build_governance_components(self._config)
        self._semantic_registry = registry
        self._correctness_pipeline = pipeline

    def _build_sql_generator(
        self,
        *,
        llm,
        knowledge_retriever,
        sql_chain,
        config: Mapping[str, Any],
        correctness_pipeline,
    ):
        from core.sql.generator import SQLGenerator

        return SQLGenerator(
            llm=llm,
            knowledge_retriever=knowledge_retriever,
            sql_chain=sql_chain,
            db_client=self._db_client,
            live_manager=self._live_manager,
            config=self._generator_config(config),
            neo4j_client=(
                self._neo4j_client
                if self._neo4j_client and self._neo4j_client.driver else None
            ),
            correctness_pipeline=correctness_pipeline,
            history_proof_issuer=self._history_proof_issuer,
        )

    def _init_sql_generator(self):
        """初始化 SQL 生成器"""
        self._sql_generator = self._build_sql_generator(
            llm=self._llm,
            knowledge_retriever=self._knowledge_retriever,
            sql_chain=self._sql_chain,
            config=self._config,
            correctness_pipeline=self._correctness_pipeline,
        )

    def _build_agent_services(self, graph: _ComponentGraphSnapshot):
        """使用候选组件组装服务，工厂成功返回前不修改当前会话。"""
        from core.agents import AgentContext
        from core.metadata.service import MetadataService
        from core.workflow.factory import build_feature_flagged_agent_service

        # 统一元数据服务
        metadata_service = MetadataService(
            neo4j_client=self._neo4j_client,
            db_client=self._db_client,
            live_manager=self._live_manager,
        )

        # 多 Agent 统一入口
        agent_context = AgentContext(
            llm=graph.llm,
            neo4j_client=self._neo4j_client,
            db_client=self._db_client,
            conversation_store=self._conversation_store,
            sql_generator=graph.sql_generator,
            knowledge_retriever=graph.knowledge_retriever,
            live_manager=self._live_manager,
            semantic_registry=graph.semantic_registry,
            correctness_pipeline=graph.correctness_pipeline,
            metadata_service=metadata_service,
            context_manager=self._context_manager,
            config=_thaw_config(graph.config),
        )
        # 默认 Legacy；当前 Streamlit 未提供服务端租户身份，显式启用 LangGraph 会安全拒绝装配。
        return metadata_service, build_feature_flagged_agent_service(agent_context)

    @staticmethod
    def _validate_reload_updates(
        reload_name: str,
        updates: Dict[str, Any],
        allowed_keys: frozenset[str],
    ) -> None:
        """Reject cross-domain configuration before candidate construction."""
        if set(updates) <= allowed_keys:
            return
        allowed = ", ".join(sorted(allowed_keys))
        if reload_name == "reload_governance":
            guidance = (
                "LLM 配置请使用 reload_llm；Embedding 配置请使用 "
                "reload_embedding；其他运行时配置请完整重启"
            )
        else:
            guidance = (
                "语义治理配置请使用 reload_governance；"
                "其他运行时配置请完整重启"
            )
        raise ApplicationConfigurationError(
            f"{reload_name} 仅支持更新 {allowed}；{guidance}"
        )

    def _snapshot_component_graph(self) -> _ComponentGraphSnapshot:
        """Capture every reload dependency while holding the shared lock."""
        with self._reload_lock:
            return _ComponentGraphSnapshot(
                config=self._config,
                llm=self._llm,
                embedding_factory=self._embedding_factory,
                knowledge_retriever=self._knowledge_retriever,
                sql_chain=self._sql_chain,
                semantic_registry=self._semantic_registry,
                correctness_pipeline=self._correctness_pipeline,
                sql_generator=self._sql_generator,
            )

    @staticmethod
    def _validate_component_graph(
        config: Mapping[str, Any],
        *,
        llm,
        knowledge_retriever,
        sql_chain,
        semantic_registry,
        correctness_pipeline,
        sql_generator,
    ) -> None:
        """Require a complete, internally consistent graph before publication."""
        generator_is_consistent = sql_generator is not None and all(
            getattr(sql_generator, name, _MISSING_COMPONENT) is component
            for name, component in (
                ("llm", llm),
                ("knowledge_retriever", knowledge_retriever),
                ("sql_chain", sql_chain),
                ("correctness_pipeline", correctness_pipeline),
            )
        )
        governance_enabled = config.get("semantic_governance_enabled", False)
        if governance_enabled:
            graph_is_consistent = (
                semantic_registry is not None
                and correctness_pipeline is not None
                and generator_is_consistent
                and getattr(
                    correctness_pipeline,
                    "registry",
                    _MISSING_COMPONENT,
                )
                is semantic_registry
            )
        else:
            graph_is_consistent = (
                semantic_registry is None
                and correctness_pipeline is None
                and generator_is_consistent
            )
        if not graph_is_consistent:
            raise ApplicationConfigurationError("发布的治理组件图不一致")

    def _publish_component_graph(
        self,
        candidate_config: Mapping[str, Any],
        *,
        llm,
        embedding_factory,
        knowledge_retriever,
        sql_chain,
        semantic_registry,
        correctness_pipeline,
        sql_generator,
    ) -> None:
        """Publish a fully built graph only after checking its governance binding."""
        with self._reload_lock:
            published_config = _freeze_config(_thaw_config(candidate_config))
            self._validate_component_graph(
                published_config,
                llm=llm,
                knowledge_retriever=knowledge_retriever,
                sql_chain=sql_chain,
                semantic_registry=semantic_registry,
                correctness_pipeline=correctness_pipeline,
                sql_generator=sql_generator,
            )
            metadata_service, agent_service = self._build_agent_services(
                _ComponentGraphSnapshot(
                    config=published_config, llm=llm,
                    embedding_factory=embedding_factory, knowledge_retriever=knowledge_retriever,
                    sql_chain=sql_chain, semantic_registry=semantic_registry,
                    correctness_pipeline=correctness_pipeline, sql_generator=sql_generator,
                )
            )
            self._config = published_config
            self._llm = llm
            self._embedding_factory = embedding_factory
            self._knowledge_retriever = knowledge_retriever
            self._sql_chain = sql_chain
            self._semantic_registry = semantic_registry
            self._correctness_pipeline = correctness_pipeline
            self._sql_generator = sql_generator
            self._metadata_service = metadata_service
            self._agent_service = agent_service
            self._initialized = True

    def reload_llm(self, **updates: Any) -> None:
        """为当前会话事务式重载 LLM 链路。"""
        with self._reload_lock:
            self._validate_reload_updates(
                "reload_llm", updates, _LLM_RELOAD_KEYS
            )
            from core.chain.sql_chain import SQLGenerationChain
            from core.llm_factory import create_llm

            snapshot = self._snapshot_component_graph()
            candidate_config = _merge_model_config(
                snapshot.config, updates, prefix="llm", endpoint="llm_base_url"
            )
            self._validate_candidate_config(candidate_config)
            candidate_llm = create_llm(
                provider=candidate_config.get('llm_provider', 'openai'),
                model=candidate_config.get('llm_model', 'gpt-4'),
                api_key=candidate_config.get('llm_api_key', ''),
                base_url=candidate_config.get('llm_base_url', ''),
            )
            candidate_chain = SQLGenerationChain(
                llm=candidate_llm,
                dialect=candidate_config.get('sql_dialect', 'sqlite'),
                retrieval_top_k=candidate_config.get('retrieval_top_k', 5),
                prompt_max_length=candidate_config.get('prompt_max_length', 4000),
            )
            candidate_generator = self._build_sql_generator(
                llm=candidate_llm,
                knowledge_retriever=snapshot.knowledge_retriever,
                sql_chain=candidate_chain,
                config=candidate_config,
                correctness_pipeline=snapshot.correctness_pipeline,
            )
            self._publish_component_graph(
                candidate_config,
                llm=candidate_llm,
                embedding_factory=snapshot.embedding_factory,
                knowledge_retriever=snapshot.knowledge_retriever,
                sql_chain=candidate_chain,
                semantic_registry=snapshot.semantic_registry,
                correctness_pipeline=snapshot.correctness_pipeline,
                sql_generator=candidate_generator,
            )

    def reload_embedding(self, **updates: Any) -> None:
        """为当前会话构建新检索链路，成功后一次性替换旧组件。"""
        with self._reload_lock:
            self._validate_reload_updates(
                "reload_embedding", updates, _EMBEDDING_RELOAD_KEYS
            )
            from core.embedding_factory import EmbeddingFactory
            from core.retrieval.bm25_tfidf import KnowledgeRetriever

            snapshot = self._snapshot_component_graph()
            candidate_config = _merge_model_config(
                snapshot.config, updates, prefix="embedding", endpoint="embedding_api_base"
            )
            self._validate_candidate_config(candidate_config)
            candidate_embedding = EmbeddingFactory(
                provider=candidate_config.get('embedding_provider', 'dashscope'),
                model=candidate_config.get('embedding_model', 'text-embedding-v1'),
                api_key=candidate_config.get('embedding_api_key', ''),
                api_base=candidate_config.get('embedding_api_base', ''),
            )
            old_embedding = snapshot.embedding_factory
            try:
                candidate_retriever = KnowledgeRetriever(
                    config=self._retriever_config(candidate_config),
                    embedding_factory=candidate_embedding,
                )
                candidate_generator = self._build_sql_generator(
                    llm=snapshot.llm,
                    knowledge_retriever=candidate_retriever,
                    sql_chain=snapshot.sql_chain,
                    config=candidate_config,
                    correctness_pipeline=snapshot.correctness_pipeline,
                )
                self._validate_component_graph(
                    candidate_config,
                    llm=snapshot.llm,
                    knowledge_retriever=candidate_retriever,
                    sql_chain=snapshot.sql_chain,
                    semantic_registry=snapshot.semantic_registry,
                    correctness_pipeline=snapshot.correctness_pipeline,
                    sql_generator=candidate_generator,
                )
                self._populate_retriever(
                    candidate_retriever,
                    candidate_config,
                    correctness_pipeline=snapshot.correctness_pipeline,
                )
                self._publish_component_graph(
                    candidate_config,
                    llm=snapshot.llm,
                    embedding_factory=candidate_embedding,
                    knowledge_retriever=candidate_retriever,
                    sql_chain=snapshot.sql_chain,
                    semantic_registry=snapshot.semantic_registry,
                    correctness_pipeline=snapshot.correctness_pipeline,
                    sql_generator=candidate_generator,
                )
            except Exception:
                try:
                    candidate_embedding.clear_cache()
                except Exception as cleanup_error:
                    logger.warning(
                        f"候选 Embedding 缓存清理失败：{cleanup_error}"
                    )
                raise

            if old_embedding:
                try:
                    old_embedding.clear_cache()
                except Exception as cleanup_error:
                    logger.warning(f"旧 Embedding 缓存清理失败：{cleanup_error}")

    def reload_governance(self, **updates: Any) -> None:
        """Candidate-build governance and atomically replace registry/generator."""
        with self._reload_lock:
            self._validate_reload_updates(
                "reload_governance", updates, _GOVERNANCE_RELOAD_KEYS
            )
            from core.chain.sql_chain import SQLGenerationChain
            from core.retrieval.bm25_tfidf import KnowledgeRetriever

            snapshot = self._snapshot_component_graph()
            candidate_config = _merge_config(snapshot.config, updates)
            candidate_registry, candidate_pipeline = (
                self._build_governance_components(candidate_config)
            )
            candidate_chain = snapshot.sql_chain
            if "sql_dialect" in updates:
                candidate_chain = SQLGenerationChain(
                    llm=snapshot.llm,
                    dialect=candidate_config.get('sql_dialect', 'sqlite'),
                    retrieval_top_k=candidate_config.get('retrieval_top_k', 5),
                    prompt_max_length=candidate_config.get('prompt_max_length', 4000),
                )
            candidate_retriever = KnowledgeRetriever(
                config=self._retriever_config(candidate_config),
                embedding_factory=snapshot.embedding_factory,
            )
            candidate_generator = self._build_sql_generator(
                llm=snapshot.llm,
                knowledge_retriever=candidate_retriever,
                sql_chain=candidate_chain,
                config=candidate_config,
                correctness_pipeline=candidate_pipeline,
            )
            self._validate_component_graph(
                candidate_config,
                llm=snapshot.llm,
                knowledge_retriever=candidate_retriever,
                sql_chain=candidate_chain,
                semantic_registry=candidate_registry,
                correctness_pipeline=candidate_pipeline,
                sql_generator=candidate_generator,
            )
            self._populate_retriever(
                candidate_retriever,
                candidate_config,
                correctness_pipeline=candidate_pipeline,
            )

            self._publish_component_graph(
                candidate_config,
                llm=snapshot.llm,
                embedding_factory=snapshot.embedding_factory,
                knowledge_retriever=candidate_retriever,
                sql_chain=candidate_chain,
                semantic_registry=candidate_registry,
                correctness_pipeline=candidate_pipeline,
                sql_generator=candidate_generator,
            )

    def _populate_retriever(
        self,
        retriever,
        config: Mapping[str, Any],
        *,
        correctness_pipeline=_CURRENT_GOVERNANCE_PIPELINE,
    ) -> None:
        """把当前知识与执行成功历史加载到候选检索器。"""
        if correctness_pipeline is _CURRENT_GOVERNANCE_PIPELINE:
            correctness_pipeline = self._correctness_pipeline
        self._index_knowledge(retriever, config)
        if config.get('few_shot_enabled', True):
            if correctness_pipeline is not None:
                retriever.build_few_shot_index([])
            elif self._db_client and self._db_client.engine:
                records = self._db_client.get_successful_history_for_few_shot(
                    limit=min(100, config.get('history_max_records', 1000)),
                    dialect=config.get('sql_dialect', 'sqlite'),
                )
                retriever.build_few_shot_index(records)

    def refresh_knowledge_index(self) -> None:
        """原地刷新知识索引。读取或构建失败时向调用方报告，保留原检索快照。"""
        with self._reload_lock:
            if self._knowledge_retriever is None:
                raise RuntimeError("知识检索器尚未初始化")
            detector = None
            if self._config.get("neo4j_enabled"):
                if not getattr(self._neo4j_client, "driver", None):
                    raise ConnectionError("Neo4j 未连接，无法刷新知识索引")
                detector = getattr(self._sql_generator, "dialect_detector", None)
                if detector is not None:
                    catalog = detector.read_database_metadata()
            elif not getattr(self._db_client, "engine", None):
                raise ConnectionError("SQLite 未连接，无法刷新知识索引")
            self._index_knowledge(self._knowledge_retriever, self._config, refresh=True)
            if detector is not None:
                detector.database_cache = catalog
            self.graph_index_failed = False

    def _index_knowledge(self, retriever, config: Mapping[str, Any], *, refresh=False) -> None:
        """每次从当前数据源取得表清单，磁盘缓存仅用于复用匹配的向量。"""
        if config.get("neo4j_enabled") and getattr(self._neo4j_client, "driver", None):
            from core.retrieval.schema_search import SchemaTable, active_tables

            tables = self._neo4j_client.get_schema_metadata(include_relationships=False)["tables"]
            # Neo4j 不保证无 ORDER BY 的行序。重排不应触发重新分词和向量请求。
            tables = sorted(active_tables(tables), key=lambda t: (
                repr(t.get("database_id")), t.get("name") or "", t.get("description") or "",
            ))
            name_key, comment_key = "name", "description"
            source = ("neo4j", config.get("neo4j_uri"), config.get("neo4j_database"), config.get("neo4j_user"))
        elif self._db_client and self._db_client.engine:
            tables = self._db_client.get_table_schema()
            name_key, comment_key = "table_name", "table_comment"
            path = config.get("sqlite_path") or getattr(self._db_client, "path", "")
            source = ("sqlite", str(Path(str(path)).expanduser().resolve()))
        else:
            return

        documents, metadata, indexed_tables = [], [], []
        for table in tables:
            name, description = table.get(name_key) or "", table.get(comment_key) or ""
            doc = f"{name} {description}".strip()
            if doc:
                documents.append(doc)
                metadata.append({
                    "node_type": "table", "name": name, "description": description,
                    "database_id": table.get("database_id"),
                })
                indexed_tables.append(table)

        options = {}
        if source[0] == "neo4j":
            schema_tables = tuple(SchemaTable.from_graph(t) for t in indexed_tables)
            if refresh and retriever.retriever.refresh_schema_fields(documents, metadata, schema_tables):
                return
            options["schema_tables"] = schema_tables
        elif (refresh and retriever.retriever.documents == documents
                and retriever.retriever.doc_metadata == metadata):
            return
        cache = None
        if config.get("index_cache_enabled") and config.get("faiss_enabled", True) and documents:
            from core.retrieval.vector_cache import VectorCache

            cache = VectorCache(
                config.get("index_cache_dir", "data/index_cache"), source, indexed_tables,
                retriever.embedding_factory, index_type=config.get("faiss_index_type", "flat"),
                configured_dim=config.get("faiss_embedding_dim", 1536),
            )
        retriever.retriever.index_documents(documents, metadata, vector_cache=cache, **options)

    def _load_knowledge_base(self):
        try:
            if self._config.get("neo4j_enabled") and getattr(self._neo4j_client, "driver", None):
                from config import DATA_DIR
                from core.knowledge.graph_versions import GraphVersions

                # 记住读取前的版本，初始化期间另一个实例提交的更新会在首次渲染时被发现。
                self.graph_versions = GraphVersions(self._config.get("data_dir", DATA_DIR))
                self.initial_graph_revision = self.graph_versions.revision(self._neo4j_client)
            self._index_knowledge(self._knowledge_retriever, self._config)
            self.graph_index_failed = False
        except Exception as exc:
            self.graph_index_failed = True
            log_safe_exception("load_knowledge_base", exc, level="warning")

    def _load_few_shot_history(self):
        """从已验证或执行成功的历史记录构建 Few-Shot 索引。"""
        if not self._config.get('few_shot_enabled', True):
            return
        if self._correctness_pipeline is not None:
            self._knowledge_retriever.build_few_shot_index([])
            return
        if not self._db_client or not self._db_client.engine:
            return
        try:
            records = self._db_client.get_successful_history_for_few_shot(
                limit=min(100, self._config.get('history_max_records', 1000)),
                dialect=self._config.get('sql_dialect', 'sqlite'),
            )
            self._knowledge_retriever.build_few_shot_index(records)
        except Exception as e:
            logger.warning(f"Few-Shot 索引加载失败：{e}")

    def reset(self):
        """重置所有组件状态，先关闭现有连接以避免泄漏"""
        # 先关闭现有连接
        self.shutdown()
        # 再清空所有组件引用
        self._initialized = False
        self._llm = None
        self._neo4j_client = None
        self.graph_versions = None
        self.initial_graph_revision = None
        self.graph_index_failed = False
        self._db_client = None
        self._conversation_store = None
        self._metadata_service = None
        self._context_manager = None
        self._agent_service = None
        self._embedding_factory = None
        self._knowledge_retriever = None
        self._sql_generator = None
        self._sql_chain = None
        self._semantic_registry = None
        self._correctness_pipeline = None
        self._initialization_error = None
        logger.info("应用上下文已重置")

    def shutdown(self):
        """关闭所有连接，释放缓存资源"""
        if self._neo4j_client:
            self._neo4j_client.close()
        if self._db_client:
            self._db_client.close()
        if self._context_manager:
            self._context_manager.close()
        if self._conversation_store:
            self._conversation_store.close()
        # 释放 Embedding 缓存
        if self._embedding_factory:
            try:
                self._embedding_factory.clear_cache()
            except Exception as e:
                logger.warning(f"Embedding 缓存释放失败：{e}")
        # 释放活体库引擎
        if self._live_manager:
            try:
                self._live_manager.dispose()
            except Exception as e:
                logger.warning(f"活体库引擎释放失败：{e}")
        logger.info("应用上下文已关闭")


def create_app_context_from_env() -> ApplicationContext:
    """从环境变量创建应用上下文（便捷函数）"""
    import config
    return ApplicationContext(config={
        # SQLite
        'sqlite_path': config.SQLITE_PATH,
        'history_auto_save': config.HISTORY_AUTO_SAVE,
        'history_max_records': config.HISTORY_MAX_RECORDS,
        'governed_history_binding_ttl_seconds': (
            config.GOVERNED_HISTORY_BINDING_TTL_SECONDS
        ),
        # Neo4j
        'neo4j_enabled': config.NEO4J_ENABLED,
        'neo4j_uri': config.NEO4J_URI,
        'neo4j_user': config.NEO4J_USER,
        'neo4j_password': config.NEO4J_PASSWORD,
        'neo4j_database': config.NEO4J_DATABASE,
        'neo4j_max_pool_size': config.NEO4J_MAX_POOL_SIZE,
        'neo4j_connection_timeout': config.NEO4J_CONNECTION_TIMEOUT,
        'graph_max_nodes': config.GRAPH_MAX_NODES,
        'graph_max_edges': config.GRAPH_MAX_EDGES,
        'graph_max_depth': config.GRAPH_MAX_DEPTH,
        'graph_max_string_length': config.GRAPH_MAX_STRING_LENGTH,
        # LLM
        'llm_provider': config.LLM_PROVIDER,
        'llm_model': config.LLM_MODEL,
        'llm_api_key': config.LLM_API_KEY,
        'llm_base_url': config.LLM_BASE_URL,
        # Retrieval
        'retrieval_top_k': config.RETRIEVAL_TOP_K,
        'prompt_max_length': config.PROMPT_MAX_LENGTH,
        'bm25_k1': config.BM25_K1,
        'bm25_b': config.BM25_B,
        'bm25_weight': config.BM25_WEIGHT,
        'dense_weight': config.DENSE_WEIGHT,
        # FAISS
        'faiss_enabled': config.FAISS_ENABLED,
        'faiss_embedding_dim': config.FAISS_EMBEDDING_DIM,
        'faiss_index_type': config.FAISS_INDEX_TYPE,
        'index_cache_enabled': config.INDEX_CACHE_ENABLED,
        'index_cache_dir': config.INDEX_CACHE_DIR,
        # Embedding
        'embedding_provider': config.EMBEDDING_PROVIDER,
        'embedding_model': config.EMBEDDING_MODEL,
        'embedding_api_key': config.EMBEDDING_API_KEY,
        'embedding_api_base': config.EMBEDDING_API_BASE,
        # Few-Shot
        'few_shot_enabled': config.FEW_SHOT_ENABLED,
        'few_shot_top_k': config.FEW_SHOT_TOP_K,
        'few_shot_min_similarity': config.FEW_SHOT_MIN_SIMILARITY,
        # 对话与记忆
        'conversation_max_records': config.CONVERSATION_MAX_RECORDS,
        'memory_short_term_turns': config.MEMORY_SHORT_TERM_TURNS,
        'memory_longterm_interval': config.MEMORY_LONGTERM_INTERVAL,
        'memory_summary_max_chars': config.MEMORY_SUMMARY_MAX_CHARS,
        # SQL
        'sql_dialect': config.SQL_DIALECT,
        'sql_validation_enabled': config.SQL_VALIDATION_ENABLED,
        'sql_max_length': config.SQL_MAX_LENGTH,
        'sql_query_max_rows': config.SQL_QUERY_MAX_ROWS,
        'sql_query_timeout_ms': config.SQL_QUERY_TIMEOUT_MS,
        'sql_scope_enforcement': config.SQL_SCOPE_ENFORCEMENT,
        'sql_blocked_tables': config.SQL_BLOCKED_TABLES,
        # Semantic governance and EXPLAIN
        'semantic_governance_enabled': config.SEMANTIC_GOVERNANCE_ENABLED,
        'semantic_model_dir': config.SEMANTIC_MODEL_DIR,
        'semantic_datasource': config.SEMANTIC_DATASOURCE,
        'semantic_context_max_chars': config.SEMANTIC_CONTEXT_MAX_CHARS,
        'semantic_context_max_items': config.SEMANTIC_CONTEXT_MAX_ITEMS,
        'sql_repair_max_attempts': config.SQL_REPAIR_MAX_ATTEMPTS,
        'sql_explain_enabled': config.SQL_EXPLAIN_ENABLED,
        'sql_explain_timeout_ms': config.SQL_EXPLAIN_TIMEOUT_MS,
        'sql_explain_max_estimated_rows': config.SQL_EXPLAIN_MAX_ESTIMATED_ROWS,
        'max_prepared_requests': config.MAX_PREPARED_REQUESTS,
        'prepared_request_ttl_seconds': config.PREPARED_REQUEST_TTL_SECONDS,
    })
