"""
知识图谱构建模块 - 统一入口
"""
from typing import Optional, Dict, Any, Literal
from loguru import logger

from core.observability.instrumentation import measure_graph_pipeline

from .models import SchemaExtractResult
from .extractors import LiveDBExtractor, OfflineExtractor, OfflineJSONExtractor
from .extractors.base import max_database_id
from .enrichment import generate_concepts, infer_relationships
from .compiler import compile_join_sqls
from .loader import Neo4jGraphBuilder, normalize_relationships
from .loader.weight_initializer import TransactionClient


class GraphBuilderPipeline:
    """知识图谱构建流水线"""

    def __init__(self, neo4j_client=None, llm_provider: str = "openai",
                 llm_model: str = "gpt-4", llm_config: Optional[Dict] = None,
                 dialect: str = "mysql"):
        self.neo4j_client = neo4j_client
        self.llm_provider = llm_provider
        self.llm_model = llm_model
        self.llm_config = llm_config or {}
        self.dialect = dialect
        self.result: Optional[SchemaExtractResult] = None
        logger.info(f"流水线初始化 - LLM: {llm_provider}/{llm_model}")

    def extract_from_db(self, db_uri: str, db_type: str = "sqlite",
                        schema: Optional[str] = None) -> SchemaExtractResult:
        self.result = None
        extractor = LiveDBExtractor(db_uri=db_uri, db_type=db_type, schema=schema)
        try:
            self.result = extractor.extract()
        finally:
            extractor.close()
        return self.result

    def extract_from_files(self, ddl_path: Optional[str] = None,
                           database_name: str = "default",
                           db_type: str = "mysql") -> SchemaExtractResult:
        self.result = None
        if not ddl_path:
            raise ValueError("必须提供 DDL 文件路径")
        extractor = OfflineExtractor(
            ddl_path=ddl_path,
            database_name=database_name,
            db_type=db_type,
            neo4j_client=self.neo4j_client
        )
        self.result = extractor.extract()
        if not self.result.tables:
            self.result = None
            raise ValueError("DDL 文件中未解析到任何表")
        return self.result

    def extract_from_json(self, json_path: Optional[str] = None) -> SchemaExtractResult:
        self.result = None
        if not json_path:
            raise ValueError("必须提供 JSON 文件路径")
        extractor = OfflineJSONExtractor(json_path=json_path, neo4j_client=self.neo4j_client)
        self.result = extractor.extract()
        if not self.result.tables:
            self.result = None
            raise ValueError("JSON 文件中未解析到任何表")
        return self.result

    def enrich(self, enable_concepts: bool = True, enable_relations: bool = True):
        if not self.result:
            raise ValueError("请先执行 extract 操作")

        if enable_concepts:
            logger.info("开始生成业务概念...")
            self.result.concepts = generate_concepts(
                self.result, llm_provider=self.llm_provider,
                model=self.llm_model, **self.llm_config
            )

        if enable_relations and not self.result.relationships:
            logger.info("开始推断表关系...")
            self.result.relationships = infer_relationships(
                self.result, llm_provider=self.llm_provider,
                model=self.llm_model, **self.llm_config
            )
        return self

    def compile(self):
        if not self.result:
            raise ValueError("请先执行 extract 操作")
        logger.info("开始预编译 JOIN SQL...")
        self.result = compile_join_sqls(self.result, dialect=self.dialect)
        return self

    @measure_graph_pipeline
    def load(self, neo4j_client=None) -> Dict[str, int]:
        if not self.result:
            raise ValueError("请先执行 extract 操作")
        client = neo4j_client or self.neo4j_client
        if not client:
            raise ValueError("必须提供 Neo4j 客户端")
        if not getattr(client, 'driver', None):
            raise ConnectionError("Neo4j 客户端未连接，无法装载知识图谱")

        result = self._bind_targets(client)

        def load_once(tx):
            # 对写入返回的真实匹配数逐批核验，缺少任一端点时由驱动整体回滚。
            scoped = TransactionClient(tx)
            loader = Neo4jGraphBuilder(scoped, verify_counts=True)
            loader.reserve_targets(result.databases)
            stats = loader.build(result)
            loader.link_concepts_to_tables(result.concepts, result.tables)
            stats["weight_normalized"] = normalize_relationships(scoped, result.relationships)
            return {**stats, **loader.get_graph_stats()}

        return client.execute_write_transaction(load_once)

    def _bind_targets(self, client) -> SchemaExtractResult:
        """补齐抽取和推断阶段缺失的端点 ID，仅可引用本批次声明的库和表。"""
        result = self.result.model_copy(deep=True)
        if not result.databases or not result.tables:
            raise ValueError("没有可装载的数据库或表")
        ids = {}
        for database in result.databases:
            db_id = database.database_id if database.database_id is not None else database.id
            if db_id is None and result.metadata.get("source_type") == "live_db":
                db_id = max_database_id(client) + 1
            if db_id is None or db_id in ids.values() or database.name in ids:
                raise ValueError("数据库标识缺失或重复")
            database.database_id = db_id
            ids[database.name] = db_id

        tables = {}
        for table in result.tables:
            db_id = ids.get(table.database)
            key = (table.database, table.name)
            if db_id is None or table.database_id not in (None, db_id) or key in tables:
                raise ValueError("表重复或所属数据库不一致")
            table.database_id = db_id
            columns = {c.name for c in table.columns}
            if len(columns) != len(table.columns):
                raise ValueError("同一张表中存在重名字段")
            tables[key] = columns

        seen = set()
        for rel in result.relationships:
            for side in ("from", "to"):
                database = getattr(rel, f"{side}_database")
                key = (database, getattr(rel, f"{side}_table"))
                db_id = ids.get(database)
                if key not in tables or getattr(rel, f"{side}_database_id") not in (None, db_id):
                    raise ValueError("关系端点不在本批次的数据库和表范围内")
                if tables[key] and getattr(rel, f"{side}_column") not in tables[key]:
                    raise ValueError("关系端点的字段不在指定表中")
                setattr(rel, f"{side}_database_id", db_id)
            edge = (rel.from_database_id, rel.from_table, rel.from_column,
                    rel.to_database_id, rel.to_table, rel.to_column)
            if edge in seen:
                raise ValueError("同一批次出现重复的表关系")
            seen.add(edge)
        return result

    def run_full_pipeline(self, source_type: Literal["live_db", "offline"] = "live_db",
                          source_config: Optional[Dict] = None,
                          enable_enrichment: bool = True,
                          neo4j_client=None) -> Dict[str, Any]:
        source_config = source_config or {}

        logger.info("=" * 50)
        logger.info("阶段 1: 数据抽取 (Extractor)")
        if source_type == "live_db":
            self.extract_from_db(**source_config)
        elif source_type == "offline":
            self.extract_from_files(**source_config)
        else:
            raise ValueError(f"不支持的数据源类型：{source_type}")
        logger.info(f"抽取完成 - 表：{len(self.result.tables)}")

        if enable_enrichment:
            logger.info("=" * 50)
            logger.info("阶段 2: AI 语义增强 (Enrichment)")
            self.enrich(enable_concepts=True, enable_relations=True)
            logger.info(f"增强完成 - 概念：{len(self.result.concepts)}, 关系：{len(self.result.relationships)}")

        logger.info("=" * 50)
        logger.info("阶段 3: SQL 预编译 (Compiler)")
        self.compile()
        logger.info(f"预编译完成 - JOIN SQL: {len(self.result.relationships)}")

        logger.info("=" * 50)
        logger.info("阶段 4: Neo4j 装载 (Loader)")
        stats = self.load(neo4j_client=neo4j_client)

        logger.info("=" * 50)
        logger.info("✅ 知识图谱全链路构建完成！")
        logger.info(f"图谱统计：{stats}")
        return {
            "extract": {"databases": len(self.result.databases), "tables": len(self.result.tables),
                       "columns": sum(len(t.columns) for t in self.result.tables)},
            "enrichment": {"concepts": len(self.result.concepts), "relationships": len(self.result.relationships)},
            "load": stats
        }


def run_pipeline(source_type: Literal["live_db", "offline"] = "live_db",
                 source_config: Optional[Dict] = None, neo4j_client=None,
                 llm_provider: str = "openai", llm_model: str = "gpt-4",
                 enable_enrichment: bool = True, dialect: str = "mysql") -> Dict[str, Any]:
    """运行知识图谱构建流水线（便捷函数）"""
    pipeline = GraphBuilderPipeline(
        neo4j_client=neo4j_client, llm_provider=llm_provider,
        llm_model=llm_model, dialect=dialect
    )
    return pipeline.run_full_pipeline(
        source_type=source_type, source_config=source_config,
        enable_enrichment=enable_enrichment, neo4j_client=neo4j_client
    )
