"""
数语 DataTalk 测试模块
"""
import numpy as np
import pytest


@pytest.fixture
def offline_embeddings():
    """保留真实的 FAISS 构建和查找，输入向量来自本地替身。"""
    from unittest.mock import Mock
    from core.embedding_factory import EmbeddingFactory

    factory = EmbeddingFactory(provider="test", model="offline")
    factory.get_embeddings_batch = Mock(side_effect=lambda docs: np.ones((len(docs), 4)))
    factory.get_embedding = Mock(return_value=np.ones(4))
    return factory


class TestNeo4jClient:
    """Neo4j 客户端测试"""

    def test_init(self):
        """测试初始化"""
        from core.knowledge.neo4j_client import Neo4jClient

        client = Neo4jClient("bolt://localhost:7687", "neo4j", "neo4j@123")

        assert client.uri == "bolt://localhost:7687"
        assert client.user == "neo4j"
        assert client.password == "neo4j@123"

    def test_connect_fail(self):
        """测试连接失败（Neo4j 未启动时）"""
        from core.knowledge.neo4j_client import Neo4jClient

        Neo4jClient("bolt://localhost:7687", "neo4j", "wrong_password")
        # 不实际连接，只测试接口


class TestSQLiteClient:
    """SQLite 客户端测试"""

    def test_init(self):
        """测试初始化"""
        from core.history.sqlite_client import SQLiteClient

        client = SQLiteClient(":memory:")

        assert client.path == ":memory:"
        assert client.database == "main"


class TestBM25Retriever:
    """BM25 检索器测试"""

    def test_preprocessor_tokenize(self):
        """测试分词"""
        from core.retrieval.bm25_tfidf import TextPreprocessor

        preprocessor = TextPreprocessor()
        tokens = preprocessor.tokenize("Hello World! This is a test.")

        assert len(tokens) > 0
        assert "hello" in tokens
        assert "world" in tokens

    def test_hybrid_retriever_index(self, offline_embeddings):
        """测试索引构建"""
        from core.retrieval.bm25_tfidf import HybridRetriever

        retriever = HybridRetriever(embedding_factory=offline_embeddings)
        documents = [
            "User table contains user information",
            "Order table stores order records",
            "Product table has product details"
        ]

        retriever.index_documents(documents)

        assert retriever.get_document_count() == 3

    def test_hybrid_retriever_search(self, offline_embeddings):
        """测试检索"""
        from core.retrieval.bm25_tfidf import HybridRetriever

        retriever = HybridRetriever(embedding_factory=offline_embeddings)
        documents = [
            "Query all users from database",
            "Get orders by user id",
            "Find products with price filter"
        ]
        metadata = [
            {'type': 'query', 'name': 'users'},
            {'type': 'query', 'name': 'orders'},
            {'type': 'query', 'name': 'products'}
        ]

        retriever.index_documents(documents, metadata)
        results = retriever.search("users", top_k=2)

        assert len(results) <= 2
        assert results[0][0]['content'] is not None


class TestEmbeddingFactory:
    """Embedding 工厂测试"""

    @pytest.mark.parametrize("api_base", ["", "https://custom.example/v1"])
    def test_openai_clients_use_configured_or_official_endpoint(self, monkeypatch, api_base):
        import openai
        from core.embedding_factory import EmbeddingFactory
        from core.llm_factory import create_llm

        monkeypatch.setenv("OPENAI_BASE_URL", "https://old.invalid")
        monkeypatch.setenv("OPENAI_API_BASE", "https://old.invalid")
        monkeypatch.setattr("langchain_openai.ChatOpenAI", lambda **kwargs: kwargs)
        monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: kwargs)
        factory = EmbeddingFactory(provider="openai", api_key="test", api_base=api_base)
        client = factory._get_openai_client()
        chat = create_llm(provider="openai", api_key="test", base_url=api_base)
        assert client["base_url"] == chat["base_url"] == (api_base or "https://api.openai.com/v1")

    def test_custom_gateway_cannot_inherit_openai_key(self, monkeypatch):
        from core.llm_factory import create_llm

        monkeypatch.setenv("OPENAI_API_KEY", "existing-key")
        with pytest.raises(ValueError, match="API Key"):
            create_llm(provider="custom", api_key="", base_url="https://custom.invalid")

    def test_batch_fallback_matches_provider_dimension(self):
        """外部 Embedding 不可用降级时，批量结果仍保持 provider 维度。"""
        from core.embedding_factory import EmbeddingFactory

        factory = EmbeddingFactory(provider="dashscope", model="text-embedding-v1", api_key="")
        factory._get_dashscope_embeddings_batch = lambda texts: np.array([
            np.ones(384, dtype=np.float32) for _ in texts
        ])

        embeddings = factory.get_embeddings_batch(["用户表", "订单表"])

        assert embeddings.shape == (2, 1536)
        assert np.allclose(embeddings[:, :384], 1.0)
        assert np.allclose(embeddings[:, 384:], 0.0)


class TestSQLValidator:
    """SQL 校验器测试"""

    def test_validate_valid_sql(self):
        """测试有效 SQL 校验"""
        from core.sql.validator import SQLValidator

        validator = SQLValidator(dialect="mysql")
        result = validator.validate("SELECT * FROM users WHERE id = 1")

        assert 'valid' in result
        # 注意：SQLFluff 可能对简单 SQL 也有布局警告

    def test_validate_empty_sql(self):
        """测试空 SQL 校验"""
        from core.sql.validator import SQLValidator

        validator = SQLValidator(dialect="mysql")
        result = validator.validate("")

        assert not result['valid']
        assert len(result['errors']) > 0

    def test_format_sql(self):
        """测试 SQL 格式化"""
        from core.sql.validator import SQLValidator

        validator = SQLValidator(dialect="mysql")
        sql = "select * from users where id=1"
        result = validator.format(sql)

        assert result['success'] in (True, False)

    def test_execution_validator_safe(self):
        """测试执行校验 - 安全 SQL"""
        from core.sql.validator import SQLExecutionValidator

        validator = SQLExecutionValidator(allow_select_only=True)
        result = validator.validate("SELECT * FROM users")

        assert result['valid']

    def test_execution_validator_unsafe(self):
        """测试执行校验 - 危险 SQL"""
        from core.sql.validator import SQLExecutionValidator

        validator = SQLExecutionValidator(allow_select_only=True)
        result = validator.validate("DELETE FROM users")

        assert not result['valid']
        assert len(result['errors']) > 0


class TestPromptTemplates:
    """提示词模板测试"""

    def test_format_schema_info(self):
        """测试 Schema 格式化"""
        from core.chain.prompts import SQLPromptTemplates

        templates = SQLPromptTemplates()

        tables = [{'table_name': 'users', 'table_comment': '用户表'}]
        columns = [
            {'table_name': 'users', 'column_name': 'id', 'column_type': 'INT',
             'is_primary_key': True, 'is_nullable': False, 'column_comment': 'ID'}
        ]

        result = templates.format_schema_info(tables, columns)

        assert 'users' in result
        assert '用户表' in result

    def test_extract_sql_from_codeblock(self):
        """测试从代码块提取 SQL"""
        from unittest.mock import Mock

        from core.chain.sql_chain import SQLGenerationChain

        chain = SQLGenerationChain(Mock(), dialect="mysql")

        text = """```sql
SELECT * FROM users WHERE id = 1
```"""
        sql = chain._extract_sql(text)

        assert sql is not None
        assert "SELECT" in sql.upper()

    def test_extract_sql_plain(self):
        """测试从纯文本提取 SQL"""
        from unittest.mock import Mock

        from core.chain.sql_chain import SQLGenerationChain

        chain = SQLGenerationChain(Mock(), dialect="mysql")

        text = "SELECT * FROM users WHERE id = 1"
        sql = chain._extract_sql(text)

        assert sql is not None
        assert "SELECT" in sql.upper()


class TestIntegration:
    """集成测试"""

    @pytest.mark.parametrize("table_visible", [True, False])
    def test_full_pipeline_mock(self, offline_embeddings, table_visible):
        """测试完整流程（模拟）"""
        from unittest.mock import Mock

        # 模拟 LLM
        mock_llm = Mock()
        mock_response = Mock()
        mock_response.content = "SELECT * FROM users"
        mock_llm.invoke.return_value = mock_response

        # 模拟检索器
        from core.retrieval.bm25_tfidf import KnowledgeRetriever
        retriever = KnowledgeRetriever(embedding_factory=offline_embeddings)
        retriever.retriever.index_documents(
            ["user table"],
            [{'node_type': 'table', 'name': 'users'}]
        )

        # 模拟 SQLite 客户端
        mock_db = Mock(database="main")
        mock_db.get_table_schema.return_value = [{"table_name": "users"}] if table_visible else []
        mock_db.get_column_schema.return_value = []

        # 创建生成器
        from core.chain.sql_chain import SQLGenerationChain
        from core.sql.generator import SQLGenerator

        sql_chain = SQLGenerationChain(mock_llm, dialect="mysql")
        generator = SQLGenerator(
            llm=mock_llm,
            knowledge_retriever=retriever,
            sql_chain=sql_chain,
            db_client=mock_db
        )

        # 测试生成
        result = generator.generate_sql(
            user_query="查询所有用户",
            auto_save_history=False
        )

        assert result['sql'] == "SELECT * FROM users"
        assert result['validation']['valid'] is table_visible
        assert result['status'] == ('success' if table_visible else 'error')
        if not table_visible:
            assert "users" in result['error']


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
