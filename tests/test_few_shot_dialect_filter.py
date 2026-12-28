"""Task 5（spec §5.4）：few-shot 方言过滤。

legacy MySQL 历史（sql_dialect='mysql'）不得注入 SQLite 生成提示；新历史默认
sql_dialect='sqlite'；治理 few-shot 路径（governance_validated + semantic_* 身份）
行为不变；dialect=None 保持旧行为（向后兼容）。

fixture 策略沿用 tests/test_sqlite_client.py：真实种子初始化的临时文件库。
fresh 基线历史 50 行（max id 79）中含 6 条双 success 的 mysql 方言旧行——正是
spec §5.4 要排除的污染源；功能断言全部相对该基线计算（同 test_sqlite_client 策略）。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from core.history.identity import GovernedHistoryIdentity
from core.history.proof import (
    GovernedHistoryFinalization,
    GovernedHistorySave,
    create_history_proof_pair,
)
from core.history.sqlite_client import SQLiteClient

_SHA = "a" * 64


@pytest.fixture()
def client(tmp_path):
    instance = SQLiteClient(str(tmp_path / "few_shot_dialect.db"))
    assert instance.connect() is True
    try:
        yield instance
    finally:
        instance.close()


def _offline_generator(db, **kwargs):
    """相似度恒为 1，不允许用向量未命中掩盖来源隔离错误。"""
    pytest.importorskip("faiss")
    from core.chain.sql_chain import SQLGenerationChain
    from core.embedding_factory import EmbeddingFactory
    from core.retrieval.bm25_tfidf import KnowledgeRetriever
    from core.sql.generator import SQLGenerator

    factory = EmbeddingFactory(provider="offline", dimensions=4)
    factory.get_embedding = Mock(return_value=np.ones(4, dtype=np.float32))
    factory.get_embeddings_batch = Mock(
        side_effect=lambda texts: np.ones((len(texts), 4), dtype=np.float32)
    )
    retriever = KnowledgeRetriever(embedding_factory=factory)
    model = Mock()
    model.invoke.return_value.content = "SELECT 1"
    model.ainvoke = AsyncMock(return_value=SimpleNamespace(content="SELECT 1"))
    return SQLGenerator(model, retriever, SQLGenerationChain(model), db_client=db, **kwargs)


def _insert_history_row(
    client,
    *,
    dialect,
    user_query,
    generated_sql="SELECT 1",
    validation_status="success",
    execution_status="success",
):
    """直插一条指定方言的历史行（模拟迁移旧行/新行），返回其 id。"""
    client.execute_update(
        """
        INSERT INTO sql_generation_history
        (session_id, user_query, generated_sql, sql_dialect,
         validation_status, execution_status)
        VALUES (:session_id, :user_query, :generated_sql, :sql_dialect,
                :validation_status, :execution_status)
        """,
        {
            "session_id": f"session-{user_query}",
            "user_query": user_query,
            "generated_sql": generated_sql,
            "sql_dialect": dialect,
            "validation_status": validation_status,
            "execution_status": execution_status,
        },
        raise_on_error=True,
    )
    rows = client.execute_query(
        "SELECT id FROM sql_generation_history WHERE user_query = :user_query",
        {"user_query": user_query},
    )
    return rows[0]["id"]


def _dual_success_ids_by_dialect(client):
    """基线：当前库中满足 few-shot 双 success 条件的行 id（按方言分组）。"""
    rows = client.execute_query(
        "SELECT id, sql_dialect FROM sql_generation_history "
        "WHERE validation_status = 'success' AND execution_status = 'success'"
    )
    by_dialect = {}
    for row in rows:
        by_dialect.setdefault(row["sql_dialect"], set()).add(row["id"])
    return by_dialect


# ==================== legacy 路径方言过滤 ====================

def test_mysql_history_excluded_from_sqlite_few_shot(client):
    baseline = _dual_success_ids_by_dialect(client)
    baseline_mysql = baseline.get("mysql", set())
    baseline_sqlite = baseline.get("sqlite", set())
    # 种子确含双 success 的 mysql 旧行（真实污染源），过滤必须将其排除
    assert baseline_mysql

    mysql_id = _insert_history_row(
        client,
        dialect="mysql",
        user_query="legacy mysql 问题",
        generated_sql="SELECT DATE_FORMAT(created_at, '%Y-%m') FROM orders",
    )
    sqlite_id = _insert_history_row(
        client,
        dialect="sqlite",
        user_query="sqlite 新问题",
        generated_sql="SELECT strftime('%Y-%m', created_at) FROM orders",
    )
    # 双 success 过滤仍生效：同方言的失败行不得进入 few-shot
    _insert_history_row(
        client,
        dialect="sqlite",
        user_query="sqlite 失败问题",
        validation_status="fail",
    )

    sqlite_rows = client.get_successful_history_for_few_shot(dialect="sqlite")
    assert {row["id"] for row in sqlite_rows} == baseline_sqlite | {sqlite_id}
    # 种子 mysql 旧行与新增 mysql 行均被排除
    assert not (baseline_mysql | {mysql_id}) & {row["id"] for row in sqlite_rows}

    mysql_rows = client.get_successful_history_for_few_shot(dialect="mysql")
    assert {row["id"] for row in mysql_rows} == baseline_mysql | {mysql_id}

    # dialect=None（含显式传入）保持旧行为：返回全部双 success 历史（向后兼容）
    expected_all = baseline_mysql | baseline_sqlite | {mysql_id, sqlite_id}
    all_rows = client.get_successful_history_for_few_shot()
    assert {row["id"] for row in all_rows} == expected_all
    explicit_none = client.get_successful_history_for_few_shot(dialect=None)
    assert {row["id"] for row in explicit_none} == expected_all


def test_new_history_defaults_sqlite(client):
    history_id = client.save_sql_history(
        "新问题", "SELECT 1", validation_status="success"
    )
    assert history_id is not None
    detail = client.get_history_detail(history_id)
    assert detail["sql_dialect"] == "sqlite"

    # 迁移旧行保持 mysql，且不被 sqlite few-shot 检索命中
    mysql_id = _insert_history_row(client, dialect="mysql", user_query="legacy 旧行")
    assert client.get_history_detail(mysql_id)["sql_dialect"] == "mysql"

    # 新行执行成功后进入 sqlite few-shot；mysql 旧行不进入
    assert client.update_sql_execution(history_id, "success") is True
    sqlite_ids = {
        row["id"] for row in client.get_successful_history_for_few_shot(dialect="sqlite")
    }
    assert history_id in sqlite_ids
    assert mysql_id not in sqlite_ids
    mysql_ids = {
        row["id"] for row in client.get_successful_history_for_few_shot(dialect="mysql")
    }
    assert history_id not in mysql_ids
    assert mysql_id in mysql_ids


def test_dialect_filter_adds_sql_dialect_predicate():
    """过滤落在客户端查询（WHERE sql_dialect=:dialect），参数化绑定。"""
    instance = SQLiteClient(":memory:")
    instance.execute_query = Mock(return_value=[])

    instance.get_successful_history_for_few_shot(limit=12, dialect="sqlite")

    query, params = instance.execute_query.call_args.args
    normalized_query = " ".join(query.split()).lower()
    assert "validation_status = 'success'" in normalized_query
    assert "execution_status = 'success'" in normalized_query
    assert "sql_dialect = :dialect" in normalized_query
    assert params == {"limit": 12, "dialect": "sqlite"}


def test_no_dialect_keeps_legacy_query_shape():
    """dialect=None 不引入 sql_dialect 谓词/参数（既有查询形状不变）。"""
    instance = SQLiteClient(":memory:")
    instance.execute_query = Mock(return_value=[])

    instance.get_successful_history_for_few_shot(limit=12)

    query, params = instance.execute_query.call_args.args
    normalized_query = " ".join(query.split()).lower()
    assert "sql_dialect" not in normalized_query
    assert params == {"limit": 12}


# ==================== 治理路径不受影响 ====================

def test_governed_few_shot_unaffected(tmp_path):
    issuer, verifier = create_history_proof_pair()
    instance = SQLiteClient(
        str(tmp_path / "governed_few_shot.db"), governance_proof_verifier=verifier
    )
    assert instance.connect() is True
    try:
        command = GovernedHistorySave(
            session_id="gov-session",
            user_query="治理问题",
            generated_sql="SELECT SUM(trans_amount) FROM transaction_record",
            matched_knowledge_json=None,
            retrieval_query="治理问题",
            validation_status="success",
            validation_error=None,
            semantic_datasource="sales",
            semantic_dialect="mysql",
            semantic_version="1.0.0",
            semantic_content_sha256=_SHA,
        )
        history_id = instance.save_governed_sql_history(command, issuer.issue(command))
        assert history_id is not None
        finalize = GovernedHistoryFinalization(
            history_id=history_id,
            session_id=command.session_id,
            user_query=command.user_query,
            generated_sql=command.generated_sql,
            execution_status="success",
            execution_error=None,
            execution_result_json='{"row_count": 1}',
            semantic_datasource="sales",
            semantic_dialect="mysql",
            semantic_version="1.0.0",
            semantic_content_sha256=_SHA,
        )
        assert instance.finalize_governed_sql_execution(
            finalize, issuer.issue(finalize)
        ) is True

        # legacy 双 success 行（两种方言）不得混入治理检索
        legacy_mysql = _insert_history_row(instance, dialect="mysql", user_query="legacy mysql")
        legacy_sqlite = _insert_history_row(instance, dialect="sqlite", user_query="legacy sqlite")

        rows = instance.get_successful_history_for_few_shot(
            limit=100,
            semantic_datasource="sales",
            semantic_dialect="mysql",
            semantic_version="1.0.0",
            semantic_content_sha256=_SHA,
            governance_validated=True,
        )
        assert [row["id"] for row in rows] == [history_id]
        assert legacy_mysql not in {row["id"] for row in rows}
        assert legacy_sqlite not in {row["id"] for row in rows}
        assert instance.get_history_detail(history_id)["sql_dialect"] == command.semantic_dialect
        for dialect in ("sqlite", "mysql", None):
            assert history_id not in {
                r["id"] for r in instance.get_successful_history_for_few_shot(dialect=dialect)
            }

        # 身份不匹配仍为空；未验证的治理检索仍拒绝（fail-closed 不变）
        assert instance.get_successful_history_for_few_shot(
            semantic_datasource="finance",
            semantic_dialect="mysql",
            semantic_version="1.0.0",
            semantic_content_sha256=_SHA,
            governance_validated=True,
        ) == []
        with pytest.raises(ValueError):
            instance.get_successful_history_for_few_shot(governance_validated=False)
    finally:
        instance.close()


# ==================== 调用方传入当前方言 ====================

@pytest.mark.parametrize("dialect", ["sqlite", "mysql"])
def test_load_few_shot_history_passes_configured_dialect(dialect):
    from core.app_context import ApplicationContext

    context = ApplicationContext({"few_shot_enabled": True, "sql_dialect": dialect})
    context._db_client = Mock(engine=object())
    context._db_client.get_successful_history_for_few_shot.return_value = []
    context._knowledge_retriever = Mock()
    context._correctness_pipeline = None

    context._load_few_shot_history()

    context._db_client.get_successful_history_for_few_shot.assert_called_once_with(
        limit=100, dialect=dialect
    )
    context._knowledge_retriever.build_few_shot_index.assert_called_once_with([])


@pytest.mark.parametrize("dialect", ["sqlite", "mysql"])
def test_populate_retriever_legacy_passes_candidate_dialect(dialect):
    from core.app_context import ApplicationContext

    context = ApplicationContext({"few_shot_enabled": True})
    context._db_client = Mock(engine=object())
    context._db_client.get_table_schema.return_value = []
    context._db_client.get_successful_history_for_few_shot.return_value = []
    context._correctness_pipeline = None
    retriever = Mock()

    context._populate_retriever(
        retriever,
        {"few_shot_enabled": True, "sql_dialect": dialect},
        correctness_pipeline=None,
    )

    context._db_client.get_successful_history_for_few_shot.assert_called_once_with(
        limit=100, dialect=dialect
    )
    retriever.build_few_shot_index.assert_called_once_with([])


@pytest.mark.parametrize("enabled", [False, True])
def test_optional_few_shot_index_cannot_change_a_successful_query(client, enabled):
    from core.sql.generator import SQLGenerator

    retriever = Mock()
    retriever.add_history_record.side_effect = RuntimeError("index unavailable")
    generator = SQLGenerator(
        None, retriever, Mock(dialect="sqlite"), db_client=client,
        config={"few_shot_enabled": enabled},
    )
    sql = "SELECT 1 AS flag"
    history_id = client.save_sql_history(
        "示例", sql, session_id="demo", validation_status="success"
    )
    result = generator.execute_sql(sql, history_id=history_id, session_id="demo")

    assert result["status"] == "success"
    assert result["data"] == [{"flag": 1}]
    assert client.get_history_detail(history_id)["execution_status"] == "success"
    assert retriever.add_history_record.call_count == int(enabled)


def test_live_execution_records_dialect_but_never_promotes_local_examples(client):
    from core.sql.generator import SQLGenerator

    retriever = Mock()
    live = Mock()
    live.get_target_schema.return_value = {"tables": [{"table_name": "orders"}]}
    live.execute.return_value = ([{"id": 1}], False)
    sql = "SELECT id FROM orders"
    chain = SimpleNamespace(
        dialect="mysql", generate=Mock(return_value={"status": "success", "sql": sql})
    )
    generator = SQLGenerator(None, retriever, chain, db_client=client, live_manager=live)
    generated = generator.generate_sql("查询订单", session_id="s", target_database_id="live:mysql")
    history_id = generated["history_id"]
    for target in (None, "live:oracle"):
        mismatch = generator.execute_sql(
            sql, history_id=history_id, session_id="s", execution_target=target,
        )
        assert "数据库目标不匹配" in mismatch["error"]
    live.execute.assert_not_called()
    assert client.get_history_detail(history_id)["execution_status"] == "pending"
    executed = generator.execute_sql(
        sql, history_id=history_id, session_id="s", execution_target="live:mysql",
        allowed_tables=generated["allowed_tables"], allowed_schemas=generated["allowed_schemas"],
    )
    assert executed["status"] == "success"
    retriever.add_history_record.assert_not_called()

    client.close()
    assert client.connect()
    row = client.get_history_detail(history_id)
    assert row["execution_status"] == "success"
    assert row["sql_dialect"] == "mysql" and row["is_live_target"] == 1
    for dialect in ("sqlite", "mysql", None):
        examples = client.get_successful_history_for_few_shot(dialect=dialect)
        assert history_id not in {example["id"] for example in examples}


@pytest.mark.asyncio
async def test_named_sqlite_history_separated_after_upgrade_and_restart(tmp_path):
    from core.sql.generator import SQLGenerator

    path = tmp_path / "legacy.db"
    seed = Path(__file__).resolve().parents[1] / "data" / "seed_history.sql"
    with sqlite3.connect(path) as db:
        db.executescript(seed.read_text(encoding="utf-8"))
        assert "is_live_target" not in {c[1] for c in db.execute("PRAGMA table_info(sql_generation_history)")}
        old_id = db.execute("""
            INSERT INTO sql_generation_history
                (user_query, generated_sql, sql_dialect, validation_status, execution_status)
            VALUES ('原有记录', 'SELECT 1', 'sqlite', 'success', 'success')
        """).lastrowid

    client = SQLiteClient(str(path))
    assert client.connect()
    try:
        live = Mock()
        live.get_target_schema.return_value = {"tables": [{"table_name": "orders"}]}
        chain = SimpleNamespace(
            dialect="sqlite", generate_async=AsyncMock(return_value={"status": "success", "sql": "SELECT 1"})
        )
        generator = SQLGenerator(None, None, chain, db_client=client, live_manager=live)
        generated = await generator.generate_sql_async("查询", target_database_id="live:sqlite:orders")
        named_id = generated["history_id"]
        # 模拟外部回写成功状态，验证仅按方言过滤时会漏掉的同方言命名连接。
        assert client.update_sql_execution(named_id, "success")
        assert client.connect()
        assert client.get_history_detail(old_id)["is_live_target"] is None
        assert client.get_history_detail(named_id)["is_live_target"] == 1
        assert client.get_history_detail(named_id)["sql_dialect"] == "sqlite"
        examples = client.get_successful_history_for_few_shot(dialect="sqlite")
        assert {row["id"] for row in examples} == {old_id}
        assert client.get_history_detail(old_id)["target_database_id"] is None
        assert not client.get_successful_history_for_few_shot(dialect="sqlite", target_database_id="kb")
        assert client.get_history_detail(named_id)["target_database_id"] is None
    finally:
        client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("original,other", [("kb-A", "kb-B"), (0, "0"), ("0", 0), (42, "42")])
async def test_knowledge_base_scope_survives_switch_and_restart(client, original, other):
    generator = _offline_generator(client)
    sample = "历史示例-甲库"
    first = generator.generate_sql(sample, target_database_id=original, session_id="a")
    assert first["status"] == "success"
    assert first["target_database_id"] == original
    executed = generator.execute_sql(first["sql"], history_id=first["history_id"], session_id="a")
    assert executed["status"] == "success"
    assert client.get_history_detail(first["history_id"])["target_database_id"] == original
    assert client.get_history_list(session_id="a")[0]["target_database_id"] == original
    for target in (other, None, original):
        result = generator.generate_sql("查询", target_database_id=target, auto_save_history=False)
        assert result["status"] == "success"
        prompt = generator.llm.invoke.call_args.args[0][0].content
        assert (sample in prompt) == (target == original)

    client.close()
    assert client.connect()
    restarted = _offline_generator(client)
    assert sample not in restarted._get_few_shot_examples(
        "查询", dialect="mysql", target_database_id=original,
    )
    for target in (original, other):
        result = await restarted.generate_sql_async(
            "查询", target_database_id=target, auto_save_history=False,
        )
        assert result["status"] == "success"
        prompt = restarted.llm.ainvoke.call_args.args[0][0].content
        assert (sample in prompt) == (target == original)


@pytest.mark.parametrize("change", ["delete", "fail", "prune"])
def test_successful_history_is_revoked_across_instances(tmp_path, change):
    path = str(tmp_path / "shared.db")
    a = SQLiteClient(path, history_max_records=1)
    b = SQLiteClient(path, history_max_records=1)
    assert a.connect() and b.connect()
    try:
        generator = _offline_generator(a)
        retriever = generator.knowledge_retriever
        for i in range(3):
            sql = f"SELECT {i}"
            hid = a.save_sql_history(f"样本{i}", sql, session_id="s", validation_status="success")
            assert generator.execute_sql(sql, history_id=hid, session_id="s")["status"] == "success"
            assert [r["id"] for r in retriever.history_records] == [hid]
            assert retriever.history_index.ntotal == len(retriever.history_embeddings) == 1
            assert "execution_result" not in retriever.history_records[0]
        assert "样本2" in generator._get_few_shot_examples("下一条")
        if change == "delete":
            assert not b.delete_history(hid, expected_sql="SELECT 99")
            assert b.get_history_detail(hid)
            assert b.delete_history(hid, expected_sql=sql)
            assert not b.delete_history(hid, expected_sql=sql)
        elif change == "fail":
            assert b.update_sql_execution(hid, "fail")
        else:
            assert b.save_sql_history("新问题", "SELECT 4")
        assert generator.generate_sql("下一条", auto_save_history=False)["status"] == "success"
        assert "样本" not in generator.llm.invoke.call_args.args[0][0].content
        assert retriever.history_records == [] and retriever.history_index is None
        assert len(retriever.history_embeddings) == 0
    finally:
        a.close()
        b.close()


@pytest.mark.parametrize("field", [
    "semantic_datasource", "semantic_dialect", "semantic_version", "semantic_content_sha256", "governance_validated",
])
def test_ordinary_examples_exclude_incomplete_governance_identity(client, field):
    hid = client.save_sql_history("隔离测试", "SELECT 1", validation_status="success")
    assert client.update_sql_execution(hid, "success")
    assert client.execute_update(
        f"UPDATE sql_generation_history SET {field} = 1 WHERE id = :id", {"id": hid}
    ) == 1
    assert hid not in {row["id"] for row in client.get_successful_history_for_few_shot()}


def test_governed_revalidation_can_only_remove_local_promotions(tmp_path):
    issuer, verifier = create_history_proof_pair()
    db = SQLiteClient(str(tmp_path / "audit.db"), governance_proof_verifier=verifier)
    assert db.connect()
    try:
        identity = GovernedHistoryIdentity("sales", "mysql", "1.0.0", _SHA)
        params = dict(
            session_id="s", user_query="已审计样例", generated_sql="SELECT 1",
            semantic_datasource="sales", semantic_dialect="mysql",
            semantic_version="1.0.0", semantic_content_sha256=_SHA,
        )
        command = GovernedHistorySave(
            **params, matched_knowledge_json=None, retrieval_query=None,
            validation_status="success", validation_error=None,
        )
        hid = db.save_governed_sql_history(command, issuer.issue(command))
        final = GovernedHistoryFinalization(
            **params, history_id=hid, execution_status="success",
            execution_error=None, execution_result_json=None,
        )
        assert db.finalize_governed_sql_execution(final, issuer.issue(final))
        assert db.connect()
        assert "已审计样例" not in _offline_generator(db)._get_few_shot_examples("查询", dialect="mysql")
        generator = _offline_generator(db, correctness_pipeline=object())

        def prompt(target):
            return generator._get_few_shot_examples(
                "查询", governance_identity=identity, target_database_id=target,
            )

        assert "已审计样例" not in prompt("kb")
        generator._promote_history_to_few_shot(
            hid, expected_history=dict(db.get_history_detail(hid), target_database_id="kb"),
            governance_identity=identity, dialect="mysql",
        )
        assert "已审计样例" in prompt("kb")
        assert "已审计样例" not in prompt("other")
        assert "已审计样例" in prompt("kb")
        assert db.execute_update(
            "UPDATE sql_generation_history SET generated_sql='SELECT 2' WHERE id=:id", {"id": hid},
        ) == 1
        assert "已审计样例" not in prompt("kb")
        assert generator.knowledge_retriever.history_records == []
    finally:
        db.close()
