"""DDL 预览和增强验收。数据库、模型与重跑通知均使用本地替身。"""
import json
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from loguru import logger
from streamlit.testing.v1 import AppTest

from app.ddl_builder import _preview_json
from core.graph_builder import GraphBuilderPipeline
from core.graph_builder.ddl_targets import plan_ddl
from core.graph_builder.enrichment import concept_tagger, relation_infer

SINGLE_TABLE = "CREATE TABLE orders (id INT PRIMARY KEY, note TEXT DEFAULT 'private-data' COMMENT 'private-doc');"
TWO_TABLES = SINGLE_TABLE + "CREATE TABLE customers (id INT, name TEXT);"
ONE_TAG = '{"orders":{"tags":["订单"],"concept":"交易"}}'
TWO_TAGS = '{"orders":{"tags":["订单"]}, "customers":{"tags":["客户"]}}'


@pytest.fixture(autouse=True)
def model_factory(monkeypatch):
    factory = Mock()
    factory.return_value.invoke.return_value.content = ONE_TAG
    monkeypatch.setattr(concept_tagger, "create_llm", factory)
    monkeypatch.setattr(relation_infer, "create_llm", factory)
    return factory


def test_all_statements_have_diagnostics_and_partial_results_never_write(tmp_path, model_factory):
    sql = "\ufeff-- lead\r\n/* comment;\r\n  */\r\n" + SINGLE_TABLE + """
        INSERT INTO orders VALUES (1, 'private-input;\nmore');
        /* inline */ CREATE TABLE private_bad (id INT,);
        CREATE INDEX by_id ON orders(id); CREATE TABLE also_bad (bad);
        CREATE TABLE ok(id INT)
    """
    graph = Mock()
    pipeline = GraphBuilderPipeline(neo4j_client=graph)
    pipeline.preview_ddl(SINGLE_TABLE)
    assert pipeline.result
    preview = pipeline.preview_ddl(sql)
    assert [(d.number, d.line, d.status) for d in preview.diagnostics] == [
        (1, 4, "success"), (2, 5, "skipped"), (3, 7, "failed"), (4, 8, "skipped"),
        (5, 8, "failed"), (6, 9, "success"),
    ]
    assert [table.name for table in preview.result.tables] == ["orders", "ok"]
    report = _preview_json(preview)
    assert "private" not in report
    assert "create_statement" not in report
    assert json.loads(report)["schema"]["tables"][0]["columns"][0]["is_nullable"] is False
    assert pipeline.result is None
    with pytest.raises(ValueError, match="extract"):
        pipeline.load()
    pipeline.result = preview.result
    with pytest.raises(ValueError, match="禁止部分写入"):
        pipeline.load()
    path = tmp_path / "schema.sql"
    path.write_text(sql, encoding="utf-8")
    with pytest.raises(ValueError, match="第 3 条（第 7 行）.*共 2 条失败"):
        GraphBuilderPipeline().extract_from_files(str(path))
    graph.execute_query.assert_not_called()
    graph.execute_write_transaction.assert_not_called()
    model_factory.assert_not_called()


def test_ambiguous_or_bad_context_never_reports_success_for_unqualified_tables():
    sql = """
        USE ok;
        USE bad.target;
        CREATE TABLE unknown_db (id INT);
        CREATE TABLE sales.explicit_table (id INT);
        USE sales;
        CREATE TABLE explicit_table (id INT);
        CREATE TABLE fine (id INT);
    """
    preview = GraphBuilderPipeline().preview_ddl(sql)
    assert [d.line for d in preview.errors] == [3, 4, 7]
    assert [(t.database, t.name) for t in preview.result.tables] == [
        ("sales", "explicit_table"), ("sales", "fine"),
    ]


def test_misspelled_or_merged_declarations_are_not_treated_as_data_statements():
    preview = GraphBuilderPipeline().preview_ddl("""
        CREATE TABLE ok (id INT);
        CREATE USER name IDENTIFIED BY 'private-password';
        SHOW CREATE TABLE ok;
        CREAT TABLE incomplete (id INT);
        CREATE TABL missing (id INT);
        INSERT INTO ok VALUES (1) CREATE TABLE miss (id INT);
    """)
    assert [d.status for d in preview.diagnostics] == [
        "success", "skipped", "skipped", "failed", "failed", "failed",
    ]
    assert "private-password" not in _preview_json(preview)


def test_ddl_submission_returns_committed_id_without_global_counts_or_extra_queries():
    graph = Mock(driver=True)
    graph.execute_query.return_value = []
    pipeline = GraphBuilderPipeline()
    preview = pipeline.preview_ddl(SINGLE_TABLE)
    review = plan_ddl(graph, preview.result)
    written = []

    def run(query, params):
        assert params, "DDL 页面不应查询全图统计"
        if "names" in params:
            return []
        if "databases" in params:
            written.append(params["databases"][0]["database_id"])
        return [SimpleNamespace(data=lambda: {"count": len(next(iter(params.values())))})]

    graph.execute_write_transaction.side_effect = lambda work: work(SimpleNamespace(run=run))
    stats = pipeline.load(graph, reviewed_ddl=review, include_graph_stats=False)
    assert stats["columns"] == 2
    assert written == [pipeline.loaded_database_id]
    assert pipeline.loaded_database_id.startswith("ddl:")
    graph.execute_query.assert_called_once()

    def rollback(work):
        work(SimpleNamespace(run=run))
        raise RuntimeError("rollback")

    graph.execute_write_transaction.side_effect = rollback
    with pytest.raises(RuntimeError, match="rollback"):
        pipeline.load(graph, reviewed_ddl=review, include_graph_stats=False)
    assert pipeline.loaded_database_id is None


def test_model_only_sees_announced_schema_and_respects_no_target_case(model_factory):
    pipeline = GraphBuilderPipeline(llm_provider="ollama", llm_model="local-model")
    pipeline.preview_ddl(TWO_TABLES)
    invoke = model_factory.return_value.invoke
    invoke.side_effect = [
        SimpleNamespace(content=TWO_TAGS),
        SimpleNamespace(content='[{"from_table":"orders","from_column":"id",'
                                '"to_table":"customers","to_column":"id"}]'),
    ]
    pipeline.enrich()
    assert pipeline.enrichment_status == "executed"
    assert len(pipeline.result.concepts) == 2
    assert len(pipeline.result.relationships) == 1
    assert "private-" not in str(invoke.call_args_list)
    assert "[PK]" in invoke.call_args.args[0]
    pipeline.preview_ddl("CREATE TABLE sales.a(id INT); CREATE TABLE finance.a(id INT)")
    pipeline.enrich()
    assert pipeline.enrichment_status == "skipped"
    assert invoke.call_count == 2


@pytest.mark.parametrize("bad", ["not json", "{}", '{"wrong":{"tags":[]}}', '""', '{"orders":3}'])
def test_invalid_concepts_do_not_write_placeholder_data(model_factory, bad):
    pipeline = GraphBuilderPipeline()
    pipeline.preview_ddl(SINGLE_TABLE)
    model_factory.return_value.invoke.return_value.content = bad
    pipeline.enrich()
    assert pipeline.enrichment_status == "degraded"
    assert not pipeline.result.concepts


@pytest.mark.parametrize("bad", ["malformed", "{}", '[{"from_table":"unknown"}]', RuntimeError("private-error")])
def test_invalid_relationships_do_not_partially_apply_concepts(model_factory, bad):
    pipeline = GraphBuilderPipeline()
    pipeline.preview_ddl(TWO_TABLES)
    model_factory.return_value.invoke.side_effect = [
        SimpleNamespace(content=TWO_TAGS), bad if isinstance(bad, Exception) else SimpleNamespace(content=bad),
    ]
    pipeline.enrich()
    assert pipeline.enrichment_status == "degraded"
    assert not pipeline.result.concepts
    assert not pipeline.result.relationships


def _page(sql=SINGLE_TABLE, *, connected=True, provider="ollama", key="", url="http://local-model:11435"):
    from core.knowledge.graph_versions import GraphRevision

    graph = Mock(driver=True, uri="bolt://unused", user="tester", database="graph")
    graph.execute_query.return_value = []
    load = Mock(return_value={
        "databases": 1, "tables": 1, "columns": 2, "concepts": 1,
        "relationships": 0, "weight_normalized": 0,
    })
    refresh = Mock()
    config = dict(llm_provider=provider, llm_model="selected-model", llm_api_key=key, llm_base_url=url)
    app = AppTest.from_string("""
from unittest.mock import patch
import streamlit as st
from app import ddl_builder as ddl

def load(pipeline, *args, **kwargs):
    st.session_state.submitted = pipeline.result.model_copy(deep=True)
    st.session_state.protected = pipeline._ddl_ai_concepts
    return st.session_state.load(*args, **kwargs)

with (
    patch.object(ddl.GraphBuilderPipeline, "load", load),
    patch.object(ddl, "refresh_graph", st.session_state.refresh),
):
    ddl._render_ddl(st.session_state.source, st.session_state.app_context.neo4j_client)
""", default_timeout=10)
    app.session_state["app_context"] = SimpleNamespace(config=config, neo4j_client=graph)
    app.session_state["_graph_seen"] = ((id(graph), graph.user), GraphRevision("isolated", 1, 0, True))
    app.session_state["kg_connected"] = connected
    app.session_state["source"] = sql
    app.session_state["load"] = load
    app.session_state["refresh"] = refresh
    app.run()
    assert not app.exception
    return SimpleNamespace(app=app, graph=graph, config=config, load=load, refresh=refresh)


@pytest.mark.parametrize(("sql", "connected"), [
    (SINGLE_TABLE, False), (SINGLE_TABLE + "CREATE TABLE invalid(a INT,);", True), ("SELECT 1;", True),
])
def test_offline_and_error_previews_can_be_downloaded_but_not_written(sql, connected, model_factory):
    page = _page(sql, connected=connected)
    assert page.app.get("download_button")
    assert not page.app.button
    assert page.app.warning or page.app.error
    page.graph.execute_query.assert_not_called()
    page.load.assert_not_called()
    page.refresh.assert_not_called()
    model_factory.assert_not_called()


def _click(app, label):
    next(button for button in app.button if button.label == label).click().run()
    assert not app.exception


def _check(app, label):
    next(box for box in app.checkbox if box.label == label).check().run()
    assert not app.exception


def test_ollama_without_key_generates_then_publishes_only_approved_suggestions(model_factory):
    page = _page()
    assert not page.app.checkbox[0].disabled
    assert not page.app.checkbox[0].value
    captions = str([c.value for c in page.app.caption])
    assert "selected-model" in captions and "1 张表" in captions
    page.app.checkbox[0].check().run()
    model_factory.assert_not_called()
    page.app.button[0].click().run()
    assert not page.app.exception
    model_factory.assert_called_once_with(
        provider="ollama", model="selected-model", api_key=None, base_url="http://local-model:11435",
    )
    page.load.assert_not_called()
    page.refresh.assert_not_called()
    assert not page.app.checkbox[1].value
    _check(page.app, "采纳概念 1")
    _click(page.app, "发布结构和所选建议")
    model_factory.assert_called_once()
    assert page.app.session_state.protected
    assert page.app.session_state.submitted.concepts[0].name == "交易"
    page.load.assert_called_once()
    assert page.load.call_args.kwargs["reviewed_ddl"][0].name == "default_db"
    message = page.refresh.call_args.kwargs["message"]
    assert "AI 增强已执行" in message and "1 个知识库" in message and "2 个字段" in message


@pytest.mark.parametrize(("provider", "key"), [
    ("openai", "  "), ("deepseek", ""), ("unknown", "private-key"), ("azure", "private-key"),
])
def test_unconfigured_provider_skips_model_and_can_still_write_structure(provider, key, model_factory):
    page = _page(provider=provider, key=key, url="")
    assert page.app.checkbox[0].disabled
    page.app.button[0].click().run()
    assert not page.app.exception
    model_factory.assert_not_called()
    page.load.assert_called_once()
    assert "AI 增强已跳过" in page.refresh.call_args.kwargs["message"]


def test_changing_endpoint_and_model_invalidates_checkbox_and_stale_submit(model_factory):
    page = _page()
    page.app.checkbox[0].check().run()
    page.config.update(llm_provider="openai", llm_api_key="private-key", llm_model="latest", llm_base_url="")
    page.app.button[0].click().run()
    assert not page.app.exception
    assert not page.app.checkbox[0].value
    model_factory.assert_not_called()
    page.load.assert_not_called()
    page.app.checkbox[0].check().run()
    page.app.button[0].click().run()
    model_factory.assert_called_once_with(provider="openai", model="latest", api_key="private-key", base_url=None)
    page.load.assert_not_called()
    _click(page.app, "仅发布结构和规则关系")
    assert not page.app.session_state.submitted.concepts
    page.load.assert_called_once()


def test_model_failure_and_driver_error_never_show_credentials(model_factory):
    model_factory.side_effect = RuntimeError("private-model-api-key")
    logs = StringIO()
    sink = logger.add(logs)
    try:
        page = _page()
        page.app.checkbox[0].check().run()
        page.app.button[0].click().run()
        page.load.assert_not_called()
        assert page.app.warning
        _click(page.app, "仅发布结构和规则关系")
        assert "AI 增强已降级" in page.refresh.call_args.kwargs["message"]
        assert not page.app.session_state.submitted.concepts
        page.load.side_effect = ValueError("private-driver-url")
        page.app.run()
        _click(page.app, "开始构建")
        assert page.app.error
        assert not page.app.exception
        page.refresh.assert_called_once()
    finally:
        logger.remove(sink)
    assert "private" not in logs.getvalue()
    assert "private" not in str([item.value for item in [*page.app.error, *page.app.caption]])


def _concept_transaction(*, concept_overrides=None, new=False):
    """模拟同一事务内的锁名、归属检查与写入，未提交的数据库占位也必须回滚。"""
    existing = [] if new else [{
        "name": "sales", "database_id": 0, "managed": False, "dialect": "mysql", "digest": None,
    }]
    graph = Mock(driver=True)
    graph.execute_query.side_effect = lambda query, params, **kw: existing if "names" in params else []
    graph.committed = []
    graph.pending = []
    graph.checks = []

    def run(query, params):
        if "names" in params:
            return [SimpleNamespace(data=lambda: existing[0])] if existing else []
        if "ddl_targets" in params:
            return []
        if "claim" in params:
            assert "MERGE (c:BusinessConcept" in query
            assert "ON MATCH SET c.name = c.name" in query
            assert "REMOVE c.ddl_claim" in query
            assert "MAPPED_TO" in query and "HAS_TABLE|CONTAINS" in query
            ref, = params["refs"]
            graph.checks.append(ref)
            row = {
                "name": ref["name"], "owner": ref["database_id"], "source": "ddl_ai",
                "exclusive": True, "created": new, "tables": ["orders"], "edge_count": 1,
                "mappings": [["orders", 0, 0]],
                **(concept_overrides or {}),
            }
            return [SimpleNamespace(data=lambda: row)]
        graph.pending.append(params)
        return [SimpleNamespace(data=lambda: {"count": len(next(iter(params.values())))})]

    def transaction(work):
        result = work(SimpleNamespace(run=run))
        graph.committed.extend(graph.pending)
        return result

    graph.execute_write_transaction.side_effect = transaction
    return graph


@pytest.mark.parametrize("overrides", [
    {"source": None}, {"source": "git_semantic_model"}, {"owner": "0"}, {"owner": False},
    {"owner": None}, {"exclusive": False}, {"tables": ["different"]},
    {"edge_count": 2}, {"mappings": []}, {"mappings": [["orders", 0, "0"]]},
    {"mappings": [["orders", 1, 0]]}, {"mappings": [["orders", 0, 0], ["orders", 0, 1]]},
])
def test_ddl_ai_conflict_aborts_before_any_metadata_update(overrides):
    from core.knowledge.graph_scope import GraphConflict

    pipeline = GraphBuilderPipeline()
    preview = pipeline.preview_ddl(SINGLE_TABLE, "sales")
    graph = _concept_transaction(concept_overrides=overrides)
    review = plan_ddl(graph, preview.result)
    pipeline.enrich()
    # 复用流水线时即使后一次调用跳过增强，也不能失去先前已生成概念的保护。
    pipeline.enrich(enable_concepts=False, enable_relations=False)
    with pytest.raises(GraphConflict, match="关闭 AI 增强"):
        pipeline.load(graph, reviewed_ddl=review, include_graph_stats=False)
    assert not graph.committed
    assert graph.pending == [{"targets": [{"database_id": 0, "name": "sales"}]}]
    assert pipeline.loaded_database_id is None


@pytest.mark.parametrize("new", [True, False])
def test_ddl_ai_reserves_concepts_under_persistent_database_id(new):
    pipeline = GraphBuilderPipeline()
    preview = pipeline.preview_ddl(SINGLE_TABLE, "sales")
    graph = _concept_transaction(new=new)
    review = plan_ddl(graph, preview.result)
    pipeline.enrich()
    stats = pipeline.load(graph, reviewed_ddl=review, include_graph_stats=False)
    assert stats["concepts"] == 1
    assert graph.checks == [{"name": "交易", "database_id": pipeline.loaded_database_id}]
    assert any("concepts" in write for write in graph.committed)


def test_ddl_ai_duplicate_concept_names_can_only_span_tables_in_one_database(model_factory):
    from core.knowledge.graph_scope import GraphConflict

    model_factory.return_value.invoke.return_value.content = (
        '{"orders":{"concept":"交易","tags":["订单"]},"customers":{"concept":"交易","tags":["客户"]}}'
    )
    for cross_database in (True, False):
        pipeline = GraphBuilderPipeline()
        sql = TWO_TABLES.replace("TABLE customers", "TABLE other.customers") if cross_database else TWO_TABLES
        preview = pipeline.preview_ddl(sql, "sales")
        graph = _concept_transaction(new=True)
        review = plan_ddl(graph, preview.result)
        pipeline.enrich(enable_relations=False)
        if cross_database:
            with pytest.raises(GraphConflict, match="关闭 AI 增强"):
                pipeline.load(graph, reviewed_ddl=review, include_graph_stats=False)
            assert not graph.committed and not graph.checks
        else:
            stats = pipeline.load(graph, reviewed_ddl=review, include_graph_stats=False)
            assert stats["concepts"] == 1
            concept, = next(item["concepts"] for item in graph.committed if "concepts" in item)
            assert concept["mapped_tables"] == ["orders", "customers"]
            assert concept["tags"] == ["订单", "客户"]


def test_ddl_ai_guard_never_runs_for_existing_json_enrichment():
    pipeline = GraphBuilderPipeline()
    preview = pipeline.preview_ddl(SINGLE_TABLE, "sales")
    preview.result.metadata["source_type"] = "offline_json"
    graph = _concept_transaction()
    pipeline.enrich()
    pipeline.load(graph, include_graph_stats=False)
    assert not graph.checks
    assert any("concepts" in write for write in graph.committed)


def test_ui_mixed_rule_and_ai_edges_only_submit_selected_candidates(model_factory):
    source = """
        CREATE TABLE customers (id INT PRIMARY KEY);
        CREATE TABLE orders (customer_id INT, sku INT, code INT);
        CREATE TABLE products (sku INT, code INT);
    """
    invoke = model_factory.return_value.invoke
    invoke.side_effect = [
        SimpleNamespace(content=json.dumps({
            "orders": {"concept": "交易", "tags": ["订单"]},
            "customers": {"concept": "客户", "tags": ["会员"]},
            "products": {"concept": "商品", "tags": ["库存"]},
        })),
        SimpleNamespace(content=json.dumps([
            {"from_table": a, "from_column": b, "to_table": c, "to_column": d}
            for a, b, c, d in (
                ("orders", "customer_id", "customers", "id"),  # 已有规则关系
                ("customers", "id", "orders", "customer_id"),  # 已有关系的反向重复
                ("orders", "sku", "products", "sku"),
                ("orders", "code", "products", "code"),
            )
        ])),
    ]
    page = _page(source)
    assert "规则推断的 JOIN 关系 · 1 条" in str([c.value for c in page.app.caption])
    fields = next(df.value for df in page.app.dataframe if "数据类型" in df.value.columns)
    assert len(fields) == 6 and fields["主键"].sum() == 1
    _check(page.app, "启用 AI 增强")
    assert [b.label for b in page.app.button] == ["生成 AI 建议"]
    _click(page.app, "生成 AI 建议")
    assert invoke.call_count == 2
    page.load.assert_not_called()
    assert [box.label for box in page.app.checkbox[1:]] == [
        "采纳概念 1", "采纳概念 2", "采纳概念 3", "采纳关系 1", "采纳关系 2",
    ]
    assert all(not box.value for box in page.app.checkbox[1:])
    _check(page.app, "采纳概念 2")
    _check(page.app, "采纳关系 1")
    page.load.assert_not_called()
    _click(page.app, "发布结构和所选建议")
    submitted = page.app.session_state.submitted
    concept, = submitted.concepts
    assert concept.name == "客户" and concept.mapped_tables == ["customers"]
    assert page.app.session_state.protected
    assert [(e.from_column, e.to_column, e.source) for e in submitted.relationships] == [
        ("customer_id", "id", "ddl_rule"), ("sku", "sku", "ddl_ai"),
    ]
    assert all(edge.join_sql for edge in submitted.relationships)
    assert invoke.call_count == 2
    page.load.assert_called_once()
    assert "_ddl_suggestions" not in page.app.session_state


@pytest.mark.parametrize("change", [
    "source", "target", "model", "credential", "endpoint", "graph", "driver", "generation", "revision",
])
def test_ui_cannot_replay_selected_suggestions_against_changed_inputs(model_factory, change):
    page = _page(provider="openai", key="private-key", url="https://unit.test/private-url")
    _check(page.app, "启用 AI 增强")
    _click(page.app, "生成 AI 建议")
    _check(page.app, "采纳概念 1")
    state = page.app.session_state
    draft = str((state["_ddl_request"], state["_ddl_suggestions"]))
    assert "private-" not in draft and "CREATE TABLE" not in draft
    if change == "source":
        state["source"] = SINGLE_TABLE + "-- same tables but a different file"
    elif change == "target":
        existing = [{
            "name": "default_db", "database_id": 0, "managed": False, "dialect": "mysql", "digest": None,
        }]
        page.graph.execute_query.side_effect = lambda query, params, **kw: existing if "names" in params else []
    elif change == "model":
        page.config["llm_model"] = "new-model"
    elif change == "credential":
        page.config["llm_api_key"] = "rotated-key"
    elif change == "endpoint":
        page.config["llm_base_url"] = "https://changed.unit.test"
    elif change == "graph":
        other = Mock(driver=True, uri="bolt://unused", user="tester", database="graph")
        other.execute_query.return_value = []
        state["app_context"].neo4j_client = other
    elif change == "driver":
        page.graph.driver = Mock()
    elif change == "generation":
        state["_graph_upload_generation"] = 1
    else:
        from core.knowledge.graph_versions import GraphRevision

        state["_graph_seen"] = ((id(page.graph), page.graph.user), GraphRevision("isolated", 2, 0, True))
    _click(page.app, "发布结构和所选建议")
    page.load.assert_not_called()
    page.refresh.assert_not_called()
    model_factory.assert_called_once()
    assert "_ddl_suggestions" not in state
    assert not any(box.value for box in page.app.checkbox)


def test_regeneration_and_disabling_ai_both_discard_prior_choices(model_factory):
    page = _page()
    _check(page.app, "启用 AI 增强")
    _click(page.app, "生成 AI 建议")
    _check(page.app, "采纳概念 1")
    model_factory.return_value.invoke.return_value.content = '{"orders":{"concept":"改名","tags":["发货"]}}'
    _click(page.app, "生成 AI 建议")
    assert not page.app.checkbox[1].value
    assert model_factory.call_count == 2
    assert "改名" in str([t.value for t in page.app.text])
    page.load.assert_not_called()
    _check(page.app, "采纳概念 1")
    page.app.checkbox[0].uncheck().run()
    _click(page.app, "开始构建")
    assert not page.app.session_state.submitted.concepts
    assert not page.app.session_state.protected
    assert model_factory.call_count == 2
    assert "AI 增强已跳过" in page.refresh.call_args.kwargs["message"]


@pytest.mark.parametrize("change", ["disconnected", "invalid", "cannot_verify"])
def test_interrupted_ddl_review_is_not_resumed_after_recovery(model_factory, change):
    page = _page()
    _check(page.app, "启用 AI 增强")
    _click(page.app, "生成 AI 建议")
    _check(page.app, "采纳概念 1")
    if change == "disconnected":
        page.app.session_state["kg_connected"] = False
    elif change == "invalid":
        page.app.session_state["source"] = SINGLE_TABLE + "CREATE TABLE bad (x INT,);"
    else:
        page.graph.execute_query.side_effect = ValueError("private error")
    _click(page.app, "发布结构和所选建议")
    assert not page.app.button
    page.app.session_state["kg_connected"] = True
    page.app.session_state["source"] = SINGLE_TABLE
    page.graph.execute_query.side_effect = None
    page.app.run()
    assert not page.app.checkbox[0].value
    page.load.assert_not_called()
    model_factory.assert_called_once()


def test_suggestions_require_valid_ddl_and_cannot_be_applied_to_changed_schema(model_factory):
    from core.knowledge.graph_scope import GraphConflict

    pipeline = GraphBuilderPipeline(llm_provider="ollama")
    pipeline.preview_ddl(SINGLE_TABLE)
    suggestions = pipeline.suggest_ddl()
    assert not pipeline.result.concepts
    for selected in ({-1}, {1}, {False}, {"0"}):
        with pytest.raises(GraphConflict):
            pipeline.accept_ddl(suggestions, concepts=selected, joins=set())
    pipeline.preview_ddl(SINGLE_TABLE.replace("note", "different_column"))
    with pytest.raises(GraphConflict):
        pipeline.accept_ddl(suggestions, concepts={0}, joins=set())
    pipeline.result.metadata["source_type"] = "offline_json"
    with pytest.raises(GraphConflict):
        pipeline.suggest_ddl()
    model_factory.assert_called_once()


def test_approved_concepts_remain_protected_from_other_owners(model_factory):
    from core.knowledge.graph_scope import GraphConflict

    pipeline = GraphBuilderPipeline(llm_provider="ollama")
    preview = pipeline.preview_ddl(SINGLE_TABLE, "sales")
    suggestions = pipeline.suggest_ddl()
    graph = _concept_transaction(concept_overrides={"owner": "ddl:other"})
    targets = plan_ddl(graph, preview.result)
    pipeline.accept_ddl(suggestions, concepts={0}, joins=set())
    with pytest.raises(GraphConflict, match="关闭 AI 增强"):
        pipeline.load(graph, reviewed_ddl=targets, include_graph_stats=False)
    assert not graph.committed
    model_factory.assert_called_once()


def test_unrecognized_provider_and_echoed_credentials_are_never_published(model_factory):
    pipeline = GraphBuilderPipeline(llm_provider="unknown", llm_config={"api_key": "private-key"})
    pipeline.preview_ddl(SINGLE_TABLE)
    assert pipeline.suggest_ddl().status == "skipped"
    model_factory.assert_not_called()
    model_factory.return_value.invoke.return_value.content = '{"orders":{"concept":"private-key","tags":["foo"]}}'
    pipeline.llm_provider = "openai"
    suggestions = pipeline.suggest_ddl()
    assert suggestions.status == "degraded"
    assert "private" not in str(suggestions)
    pipeline.accept_ddl(suggestions, concepts=set(), joins=set())
    assert not pipeline.result.concepts


@pytest.mark.parametrize("ai", [True, False])
def test_changed_graph_edges_expire_ddl_confirmation_and_selected_ai_joins(model_factory, ai):
    page = _page(TWO_TABLES)
    root = {"uid": "root", "name": "default_db", "database_id": 0,
            "managed": False, "dialect": "mysql", "digest": None}
    nodes = [{
        "database": "default_db", "uid": name, "labels": ["Table"],
        "props": {"database_id": 0, "name": name, "description": "private-description",
                  "create_statement": "private-ddl"},
        "edges": [{"uid": "db-" + name, "kind": "HAS_TABLE", "start": "root",
                   "end": name, "peer": ["Database"], "props": {}}],
    } for name in ("orders", "customers", "only_in_graph")]
    edge = {
        "uid": "edge", "kind": "CONNECTS", "start": "orders", "end": "customers", "peer": ["Table"],
        "props": {"from_column": "id", "to_column": "id", "weight": 0.2, "join_sql": "private-code"},
    }
    nodes[0]["edges"].append(edge)
    page.graph.execute_query.side_effect = lambda query, params, **kwargs: [root] if "names" in params else nodes
    page.app.run()
    assert not page.app.exception
    assert any("不会删除" in item.value for item in page.app.caption)
    assert page.app.button[0].disabled
    assert any("only_in_graph" in str(table.value) for table in page.app.dataframe)
    assert "private-" not in str([df.value.to_dict() for df in page.app.dataframe])
    _check(page.app, "已核对来源，确认更新上述知识库")
    if ai:
        model_factory.return_value.invoke.side_effect = [
            SimpleNamespace(content=TWO_TAGS),
            SimpleNamespace(content='[{"from_table":"orders","from_column":"id",'
                                    '"to_table":"customers","to_column":"id"}]'),
        ]
        _check(page.app, "启用 AI 增强")
        _click(page.app, "生成 AI 建议")
        _check(page.app, "采纳关系 1")
        impacts = next(df.value for df in page.app.dataframe if "合并影响" in df.value)
        assert impacts.iloc[0]["合并影响"] == "更新 JOIN 属性并重算权重"
    edge["props"]["weight"] = 0.4  # 数据库节点、DDL、表字段均不变。
    _click(page.app, "发布结构和所选建议" if ai else "开始构建")
    page.load.assert_not_called()
    page.refresh.assert_not_called()
    assert "_ddl_suggestions" not in page.app.session_state
    assert not any(c.value for c in page.app.checkbox)
    assert page.app.button[0].disabled
    assert any("已失效" in item.value for item in page.app.warning)


def test_rule_join_exclusion_changes_submission_without_removing_tables():
    page = _page("CREATE TABLE orders (user_id INT); CREATE TABLE users (id INT PRIMARY KEY);")
    choice, = page.app.multiselect
    choice.select(choice.options[0]).run()
    assert not page.app.exception
    _click(page.app, "开始构建")
    submitted = page.app.session_state.submitted
    assert len(submitted.tables) == 2 and not submitted.relationships
