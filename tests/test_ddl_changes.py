"""多语句建表脚本中的后续定义必须归属明确、整条生效，不能执行 SQL。"""
from unittest.mock import Mock

import pytest

from app.ddl_builder import _preview_json
from core.graph_builder import GraphBuilderPipeline
from core.graph_builder.ddl_targets import bind_ddl, plan_ddl
from core.graph_builder.enrichment import concept_tagger, relation_infer
from core.knowledge.graph_scope import GraphConflict


SALES = """CREATE TABLE sales.orders (id INT);
ALTER TABLE sales.orders ADD COLUMN code VARCHAR(20) COMMENT '代号', ADD COLUMN qty INT NOT NULL;
ALTER TABLE sales.orders ADD CONSTRAINT pk_orders PRIMARY KEY (id, code);
COMMENT ON COLUMN sales.orders.qty IS '数量; 含税, 客户''s';
ALTER TABLE sales.orders COMMENT='订单';
"""


def test_mysql_multi_action_alter_and_comments_change_the_final_schema():
    pipeline = GraphBuilderPipeline()
    preview = pipeline.preview_ddl(SALES)
    assert [d.statement for d in preview.diagnostics] == [
        "CREATE TABLE", "ALTER TABLE", "ALTER TABLE", "COMMENT ON COLUMN", "ALTER TABLE",
    ]
    assert not preview.errors
    table, = pipeline.result.tables
    assert table.description == "订单"
    assert [db.name for db in pipeline.result.databases] == ["sales"]
    assert [(c.name, c.is_primary_key, c.is_nullable, c.description) for c in table.columns] == [
        ("id", True, False, None), ("code", True, False, "代号"), ("qty", False, False, "数量; 含税, 客户's"),
    ]
    assert preview.diagnostics[3].target == "sales.orders.qty"
    assert table.create_statement == SALES.rstrip()
    assert "订单" not in _preview_json(preview)


@pytest.mark.parametrize(("dialect", "definition"), [
    ("mysql", "ADD (amount DECIMAL(18,2), code VARCHAR(30))"),
    ("mysql", "ADD COLUMN (amount DECIMAL(18,2), code VARCHAR(30))"),
    ("postgresql", "ADD COLUMN amount DECIMAL(18,2), ADD COLUMN code VARCHAR(30)"),
    ("oracle", "ADD (amount NUMBER(18,2), code VARCHAR2(30))"),
    ("hive", "ADD COLUMNS (amount DECIMAL(18,2), code STRING)"),
    ("sparksql", "ADD COLUMNS (amount DECIMAL(18,2), code STRING)"),
])
def test_add_multiple_columns_respects_the_selected_dialect(dialect, definition):
    result = GraphBuilderPipeline(dialect=dialect).preview_ddl(
        f"CREATE TABLE entries (id INT); ALTER TABLE entries {definition};"
    ).require_valid()
    assert [c.name for c in result.tables[0].columns] == ["id", "amount", "code"]


def test_add_respects_mysql_order_and_only_identical_modify_may_supply_a_comment():
    preview = GraphBuilderPipeline().preview_ddl("""
        CREATE TABLE t (qty INT, price DECIMAL(12,2) NOT NULL);
        ALTER TABLE t ADD COLUMN first_id INT FIRST, ADD COLUMN note VARCHAR(20) AFTER qty;
        ALTER TABLE t MODIFY COLUMN price DECIMAL(12,2) NOT NULL COMMENT '商品价格';
        ALTER TABLE t ADD COLUMN optional_id BIGINT PRIMARY KEY;
    """)
    table, = preview.require_valid().tables
    assert [c.name for c in table.columns] == ["first_id", "qty", "note", "price", "optional_id"]
    assert table.columns[3].description == "商品价格" and not table.columns[3].is_nullable
    assert table.columns[4].is_primary_key and not table.columns[4].is_nullable


def test_hive_partitions_remain_last_and_table_properties_do_not_mutate_other_properties():
    result = GraphBuilderPipeline(dialect="hive").preview_ddl("""
        CREATE TABLE t (id BIGINT) PARTITIONED BY (dt STRING);
        ALTER TABLE t ADD COLUMNS (total INT COMMENT '件数');
        ALTER TABLE t SET TBLPROPERTIES ('comment'='流水');
        ALTER TABLE t ALTER COLUMN dt COMMENT '日期';
    """).require_valid()
    table, = result.tables
    assert table.description == "流水"
    assert [(c.name, c.description, c.is_partition) for c in table.columns] == [
        ("id", None, False), ("total", "件数", False), ("dt", "日期", True),
    ]


def test_quoted_identifiers_and_postgres_only_use_dialect_matching():
    result = GraphBuilderPipeline(dialect="postgresql").preview_ddl("""
        CREATE TABLE public."Order Facts" ("Order ID" BIGINT);
        ALTER TABLE ONLY public."Order Facts" ADD CONSTRAINT pk PRIMARY KEY ("Order ID");
        COMMENT ON TABLE public."Order Facts" IS '订单';
        COMMENT ON COLUMN public."Order Facts"."Order ID" IS '订单 ID';
    """).require_valid()
    table, = result.tables
    assert table.description == "订单"
    col, = table.columns
    assert col.description == "订单 ID" and col.is_primary_key and not col.is_nullable


def test_new_keys_and_columns_take_part_in_final_rule_joins():
    source = """
        CREATE TABLE sales.customers (account INT);
        CREATE TABLE sales.orders (order_no INT);
        ALTER TABLE sales.customers ADD PRIMARY KEY(account);
        ALTER TABLE sales.orders ADD COLUMN customer_id INT;
        INSERT INTO sales.orders VALUES(7, 8);
        SELECT 'ALTER TABLE sales.orders DROP COLUMN order_no';
    """
    preview = GraphBuilderPipeline().preview_ddl(source)
    assert [d.status for d in preview.diagnostics[-2:]] == ["skipped", "skipped"]
    edge, = preview.require_valid().relationships
    assert (edge.from_table, edge.from_column, edge.to_table, edge.to_column) == (
        "orders", "customer_id", "customers", "account",
    )


def test_same_names_respect_use_and_explicit_database_qualifiers():
    result = GraphBuilderPipeline().preview_ddl("""
        CREATE TABLE sales.orders (id INT);
        CREATE TABLE finance.orders (id INT);
        USE sales;
        ALTER TABLE orders ADD COLUMN amount DOUBLE;
        COMMENT ON COLUMN finance.orders.id IS '财务';
        COMMENT ON TABLE orders IS '销售';
    """).require_valid()
    sales, finance = result.tables
    assert [c.name for c in sales.columns] == ["id", "amount"]
    assert sales.description == "销售" and sales.columns[0].description is None
    assert len(finance.columns) == 1 and finance.columns[0].description == "财务"


@pytest.mark.parametrize("statement", [
    "ALTER TABLE missing ADD COLUMN x INT",
    "ALTER TABLE elsewhere.t ADD COLUMN x INT",
    "ALTER TABLE t ADD COLUMN x INT, ADD COLUMN ID INT",
    "ALTER TABLE t ADD COLUMN x INT, ADD COLUMN x INT",
    "ALTER TABLE t ADD COLUMN IF NOT EXISTS id BIGINT",
    "ALTER TABLE t ADD COLUMN x INT, ADD PRIMARY KEY (bad)",
    "ALTER TABLE t ADD COLUMN x INT,",
    "ALTER TABLE t ADD COLUMN x INT AFTER absent",
    "ALTER TABLE t ADD PRIMARY KEY (id, ID)",
    "ALTER TABLE t ADD COLUMN bad",
    "ALTER TABLE t ADD COLUMN x BIGINT, DROP COLUMN id",
    "ALTER TABLE t DROP COLUMN id",
    "ALTER TABLE t DROP PRIMARY KEY",
    "ALTER TABLE t RENAME COLUMN id TO n",
    "ALTER TABLE t MODIFY COLUMN id BIGINT COMMENT 'private-value'",
    "ALTER TABLE t MODIFY COLUMN id INT COMMENT 'private-value'",
    "ALTER TABLE t ALTER COLUMN id SET DEFAULT 7",
    "ALTER TABLE t CHANGE COLUMN id id2 INT",
    "ALTER TABLE t SET TBLPROPERTIES ('comment'='private-value', 'location'='other')",
    "COMMENT ON COLUMN t.missing IS 'private-value'",
    "COMMENT ON COLUMN t.id IS NULL",
    "COMMENT ON TABLE t IS '   '",
    "COMMENT ON TABLE t IS concat('private-value','suffix')",
    "COMMENT ON TABLE elsewhere.t IS 'private-value'",
    "DROP TABLE IF EXISTS t",
    "DROP DATABASE sales",
    "RENAME TABLE t TO dst",
    "TRUNCATE TABLE t",
    "CREATE OR REPLACE TABLE t (new_col INT)",
    "INSERT INTO t VALUES (1) ALTER TABLE t ADD COLUMN missing INT",
    "INSERT INTO t VALUES (1) COMMENT ON TABLE t IS 'private-value'",
])
def test_unsupported_or_ambiguous_actions_reject_all_writes_and_never_partially_apply(statement, tmp_path, caplog):
    source = f"CREATE TABLE t (id INT NOT NULL);\n/* plan\n   details */\n{statement};\nSELECT 1;"
    graph = Mock()
    pipeline = GraphBuilderPipeline(neo4j_client=graph)
    preview = pipeline.preview_ddl(source)
    assert [(e.number, e.line) for e in preview.errors] == [(2, 4)]
    assert preview.diagnostics[-1].status == "skipped"
    assert "private-value" not in str(preview.diagnostics) + caplog.text
    assert [db.name for db in preview.result.databases] == ["default"]
    table, = preview.result.tables
    assert [c.name for c in table.columns] == ["id"]
    assert not table.columns[0].is_primary_key and not table.columns[0].is_nullable
    assert table.description is None
    assert table.create_statement == "CREATE TABLE t (id INT NOT NULL);"
    assert pipeline.result is None
    with pytest.raises(ValueError, match="extract"):
        pipeline.load()
    graph.execute_write_transaction.assert_not_called()
    graph.execute_query.assert_not_called()
    path = tmp_path / "ddl.sql"
    path.write_text(source, encoding="utf-8")
    with pytest.raises(ValueError, match="第 2 条（第 4 行）"):
        GraphBuilderPipeline().extract_from_files(str(path))


@pytest.mark.parametrize("source", [
    "ALTER TABLE t ADD x INT; CREATE TABLE t(id INT)",
    "COMMENT ON TABLE t IS 'later'; CREATE TABLE t(id INT)",
    "CREATE TABLE a.t(id INT); CREATE TABLE b.t(id INT); ALTER TABLE t ADD x INT",
    "CREATE TABLE a.t(id INT); CREATE TABLE b.t(id INT); COMMENT ON COLUMN t.id IS 'ambiguous'",
    "CREATE TABLE t(id INT PRIMARY KEY); ALTER TABLE t ADD PRIMARY KEY(id)",
    "CREATE TABLE t(id INT PRIMARY KEY); ALTER TABLE t ADD x INT PRIMARY KEY",
    "CREATE TABLE t(id INT); COMMENT ON COLUMN t.id IS 'a'; COMMENT ON COLUMN t.id IS 'b'",
])
def test_incremental_definitions_require_one_preceding_owner(source):
    pipeline = GraphBuilderPipeline()
    assert pipeline.preview_ddl(source).errors
    assert not pipeline.result


def test_changed_supplemental_comments_invalidate_previous_review_without_going_to_model(monkeypatch):
    factory = Mock()
    factory.return_value.invoke.return_value.content = '{"orders":{"concept":"fact","tags":["sale"]}}'
    monkeypatch.setattr(concept_tagger, "create_llm", factory)
    monkeypatch.setattr(relation_infer, "create_llm", factory)
    graph = Mock(execute_query=Mock(return_value=[]))
    pipeline = GraphBuilderPipeline(llm_provider="ollama")
    result = pipeline.preview_ddl(SALES).require_valid()
    reviewed = plan_ddl(graph, result)
    suggestions = pipeline.suggest_ddl()
    factory.return_value.invoke.assert_called_once()
    prompt = factory.return_value.invoke.call_args.args[0]
    assert "orders" in prompt and "qty" in prompt
    assert all(text not in prompt for text in ("代号", "数量", "订单", "含税"))
    changed = pipeline.preview_ddl(SALES.replace("数量", "件数")).require_valid()
    assert plan_ddl(graph, changed)[0].digest != reviewed[0].digest
    with pytest.raises(GraphConflict):
        bind_ddl(graph, changed, reviewed)
    with pytest.raises(GraphConflict):
        pipeline.accept_ddl(suggestions, concepts={0}, joins=set())


def test_database_qualifier_respects_quoted_names_and_dialect_case_folding():
    pipeline = GraphBuilderPipeline(dialect="postgresql")
    result = pipeline.preview_ddl("""
        CREATE TABLE Sales.Orders (id INT);
        ALTER TABLE sales.orders ADD COLUMN code TEXT;
        COMMENT ON COLUMN sales.ORDERS.code IS '编码';
    """).require_valid()
    assert [d.name for d in result.databases] == ["Sales"]
    assert result.tables[0].columns[-1].description == "编码"
    preview = pipeline.preview_ddl("""
        CREATE TABLE "Sales".orders (id INT);
        COMMENT ON TABLE Sales.orders IS 'must not attach';
    """)
    assert [e.number for e in preview.errors] == [2]
    assert preview.result.tables[0].description is None


def test_duplicate_inline_comments_reject_the_entire_alter():
    preview = GraphBuilderPipeline().preview_ddl("""
        CREATE TABLE t(id INT);
        ALTER TABLE t ADD x INT COMMENT 'before' COMMENT 'after';
    """)
    assert [row.number for row in preview.errors] == [2]
    assert len(preview.result.tables[0].columns) == 1
