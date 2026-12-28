"""普通修复应沿用原问题和可核实的本地表范围，保留原执行历史。"""
from unittest.mock import AsyncMock, Mock

import pytest

from core.chain.sql_chain import SQLGenerationChain
from core.history.sqlite_client import SQLiteClient
from core.sql.generator import SQLGenerator


@pytest.fixture
def repair(tmp_path):
    client = SQLiteClient(str(tmp_path / "repair.db"))
    assert client.connect()
    try:
        client.execute_update("CREATE TABLE invoices (id INTEGER)", raise_on_error=True)
        client.execute_update("INSERT INTO invoices VALUES (123)", raise_on_error=True)
        client.execute_update("CREATE TABLE other_accounts (id INTEGER)", raise_on_error=True)
        model = Mock()
        model.invoke.return_value.content = "SELECT id FROM invoices"
        retriever = Mock()
        retriever.retrieve_all.return_value = []
        generator = SQLGenerator(
            model, retriever, SQLGenerationChain(model), db_client=client,
            config={"few_shot_enabled": False}, live_manager=Mock(),
        )
        yield generator, client, model
    finally:
        client.close()


def test_first_validation_failure_repaired_as_separate_verified_history(repair):
    generator, db, model = repair
    model.invoke.return_value.content = "SELECT FROM invoices"
    first = generator.generate_sql("查询发票编号", session_id="s")
    original = db.get_history_detail(first["history_id"])
    assert original["validation_status"] == "fail"
    model.invoke.return_value.content = "SELECT id FROM invoices"
    result = generator.fix_and_retry(first["history_id"], first["error"], session_id="s")

    assert result["data"] == [{"id": 123}]
    assert result["source_history_id"] == first["history_id"] != result["history_id"]
    assert result["allowed_tables"] == ["invoices"]
    assert "other_accounts" not in model.invoke.call_args.args[0][-1].content
    assert db.get_history_detail(first["history_id"]) == original
    fixed = db.get_history_detail(result["history_id"])
    assert fixed["validation_status"] == fixed["execution_status"] == "success"
    assert fixed["validation_error"] is None and fixed["execution_error"] is None
    for name in ("session_id", "user_query", "sql_dialect", "target_database_id", "retrieval_query"):
        assert fixed[name] == original[name]


def test_knowledge_base_repair_uses_original_dialect_and_source(repair):
    generator, db, model = repair
    generator._switch_dialect_if_needed("oracle")
    generator.neo4j_client = Mock(driver=object())
    generator.neo4j_client.execute_query.side_effect = [[
        {"table_name": "invoices", "columns": [{"table_name": "invoices", "column_name": "id"}]},
    ], []]
    history_id = db.save_sql_history(
        "查询发票编号", "SELECT num FROM invoices", session_id="s",
        validation_status="success", target_database_id="billing", sql_dialect="mysql",
    )
    assert db.update_sql_execution(history_id, "fail", execution_error="unknown column")
    result = generator.fix_and_retry(history_id, "unknown column", session_id="s")
    assert result["data"] == [{"id": 123}]
    assert "mysql" in model.invoke.call_args.args[0][0].content
    assert generator.sql_chain.dialect == "oracle"
    assert generator.neo4j_client.execute_query.call_args.args[1] == {"database_id": "billing"}
    fixed = db.get_history_detail(result["history_id"])
    assert fixed["target_database_id"] == "billing"
    assert fixed["sql_dialect"] == "mysql"
    assert db.get_history_detail(history_id)["execution_status"] == "fail"


@pytest.mark.parametrize(("session", "source"), [
    (None, {}), ("other", {}), ("s", {"live_dialect": "mysql"}),
    ("s", {"live_dialect": "sqlite"}), ("s", {"target_database_id": "unavailable"}),
])
def test_unverifiable_repair_does_not_use_same_named_local_table(repair, session, source):
    generator, db, model = repair
    history_id = db.save_sql_history(
        "查询发票编号", "SELECT num FROM invoices", session_id="s", validation_status="fail", **source,
    )
    original = db.get_history_detail(history_id)
    db.execute_query_limited = Mock(wraps=db.execute_query_limited)
    result = generator.fix_and_retry(history_id, "unknown column", session_id=session)
    assert result["status"] == "error" and "重新生成" in result["error"]
    model.invoke.assert_not_called()
    db.execute_query_limited.assert_not_called()
    generator.live_manager.execute.assert_not_called()
    assert db.get_history_detail(history_id) == original


@pytest.mark.parametrize("change", [
    {"is_live_target": None}, {"semantic_datasource": "finance"},
    {"governance_validated": True}, {"generated_sql": "SELECT id FROM"},
])
def test_unknown_source_or_governed_history_is_not_an_ordinary_repair(repair, change):
    generator, db, model = repair
    db.get_history_detail = Mock(return_value={
        "session_id": "s", "generated_sql": "SELECT num FROM invoices", "sql_dialect": "sqlite",
        "is_live_target": 0, **change,
    })
    result = generator.fix_and_retry(1, "unknown column", session_id="s")
    assert result["status"] == "error" and "重新生成" in result["error"]
    model.invoke.assert_not_called()


@pytest.mark.parametrize("candidate", ["SELECT id FROM", "SELECT id FROM other_accounts"])
def test_invalid_or_out_of_scope_repair_never_overwrites_history(repair, candidate):
    generator, db, model = repair
    history_id = db.save_sql_history(
        "查询发票编号", "SELECT num FROM invoices", session_id="s", validation_status="fail",
    )
    original = db.get_history_detail(history_id)
    generator.config.update(sql_validation_enabled=False, sql_scope_enforcement=False)
    model.invoke.return_value.content = candidate
    db.execute_query_limited = Mock(wraps=db.execute_query_limited)
    result = generator.fix_and_retry(history_id, "unknown column", session_id="s")
    assert result["status"] == "error"
    db.execute_query_limited.assert_not_called()
    assert db.get_history_detail(history_id) == original
    assert [row["id"] for row in db.get_history_list(session_id="s")] == [history_id]


def test_repair_honors_history_switch_and_rechecks_original_after_model_call(repair):
    generator, db, model = repair
    history_id = db.save_sql_history(
        "查询发票编号", "SELECT num FROM invoices", session_id="s", validation_status="fail",
    )
    generator.config["history_auto_save"] = False
    result = generator.fix_and_retry(history_id, "unknown column", session_id="s")
    assert result["status"] == "success" and "history_id" not in result
    assert [row["id"] for row in db.get_history_list(session_id="s")] == [history_id]

    def delete_during_repair(_messages):
        assert db.delete_history(history_id)
        return Mock(content="SELECT id FROM invoices")

    model.invoke.side_effect = delete_during_repair
    db.execute_query_limited = Mock(wraps=db.execute_query_limited)
    assert generator.fix_and_retry(history_id, "unknown column", session_id="s")["status"] == "error"
    db.execute_query_limited.assert_not_called()


@pytest.mark.asyncio
async def test_repair_keeps_the_final_filter_or_declines_before_calling_the_model():
    sql = "SELECT " + ", ".join(
        f"SUM(CASE WHEN amount > {i} THEN 1 END) AS c{i}" for i in range(33)
    ) + " FROM invoices WHERE currency = 'CNY'"
    model = Mock()
    model.invoke.return_value.content = "SELECT id FROM invoices"
    model.ainvoke = AsyncMock(return_value=model.invoke.return_value)
    chain = SQLGenerationChain(model)
    chain.fix_sql(sql, "missing field", {})
    await chain.fix_sql_async(sql, "missing field", {})
    for call in (model.invoke, model.ainvoke):
        messages = call.call_args.args[0]
        assert "WHERE currency = 'CNY'" in messages[-1].content
        assert sum(len(m.content) for m in messages) <= chain.prompt_max_length
    small = SQLGenerationChain(model, prompt_max_length=500)
    assert small.fix_sql(sql, "missing field", {})["status"] == "fix_failed"
    assert (await small.fix_sql_async(sql, "missing field", {}))["status"] == "fix_failed"
    model.invoke.assert_called_once()
    model.ainvoke.assert_awaited_once()


def test_repair_cannot_execute_nonexistent_column(repair):
    generator, db, model = repair
    model.invoke.return_value.content = "SELECT missing FROM invoices"
    first = generator.generate_sql("查询发票编号", session_id="s")
    original = db.get_history_detail(first["history_id"])
    assert original["validation_status"] == "fail"
    model.invoke.return_value.content = "SELECT wrong FROM invoices"
    generator.execute_sql = Mock()
    result = generator.fix_and_retry(first["history_id"], first["error"], session_id="s")
    assert result["status"] == "error" and "wrong" in result["error"]
    generator.execute_sql.assert_not_called()
    assert db.get_history_detail(first["history_id"]) == original
