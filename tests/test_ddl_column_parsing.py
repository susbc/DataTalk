"""离线建图的字段、约束与整批失败行为。所有输入都来自临时文件。"""
from unittest.mock import Mock

import pytest

from core.graph_builder import GraphBuilderPipeline


def _extract(tmp_path, sql, dialect="mysql"):
    path = tmp_path / "schema.sql"
    path.write_text(sql, encoding="utf-8")
    return GraphBuilderPipeline().extract_from_files(str(path), db_type=dialect)


def test_mysql_dump_keeps_comment_text_column_names_and_all_tables(tmp_path):
    result = _extract(tmp_path, """
        CREATE TABLE orders (
            id INT,
            keyword VARCHAR(20),
            note VARCHAR(100) COMMENT 'a,b c',
            PRIMARY KEY(id)
        );
        CREATE TABLE IF NOT EXISTS events (
            event_id BIGINT AUTO_INCREMENT PRIMARY KEY,
            check_value DECIMAL(18,2) DEFAULT -0.50,
            unique_name VARCHAR(30) DEFAULT 'x, y' COMMENT 'it''s (ok); NOT NULL, PRIMARY KEY',
            index_code TINYINT NULL,
            KEY idx (index_code),
            UNIQUE KEY uk (unique_name)
        ) ENGINE=InnoDB AUTO_INCREMENT=2 DEFAULT CHARSET=utf8mb4 COMMENT='事件, 状态';
    """)
    orders, events = result.tables
    assert [orders.name, events.name] == ["orders", "events"]
    assert [c.name for c in orders.columns] == ["id", "keyword", "note"]
    assert orders.columns[0].is_primary_key and not orders.columns[0].is_nullable
    assert orders.columns[1].data_type == "VARCHAR"
    assert orders.columns[2].description == "a,b c"
    assert events.description == "事件, 状态"
    assert [c.name for c in events.columns] == ["event_id", "check_value", "unique_name", "index_code"]
    assert events.columns[1].data_type == "DECIMAL"
    assert events.columns[1].default_value == "-0.50"
    assert events.columns[2].default_value == "'x, y'"
    assert events.columns[2].description == "it's (ok); NOT NULL, PRIMARY KEY"
    assert events.columns[2].is_nullable and not events.columns[2].is_primary_key
    assert events.columns[3].is_nullable


def test_multi_database_qualified_names_and_named_composite_key(tmp_path):
    result = _extract(tmp_path, """
        CREATE DATABASE `sales-db` DEFAULT CHARACTER SET utf8mb4;
        CREATE SCHEMA warehouse;
        USE `sales-db`;
        CREATE TABLE `order-lines` (
            order_id BIGINT,
            line_id BIGINT,
            notes TEXT,
            CONSTRAINT pk_line PRIMARY KEY (ORDER_ID, `line_id`)
        );
        CREATE TABLE warehouse.log (id INT, PRIMARY KEY(id));
    """)
    assert [db.name for db in result.databases] == ["sales-db", "warehouse"]
    lines, log = result.tables
    assert lines.database_id == result.databases[0].database_id
    assert log.database_id == result.databases[1].database_id
    assert [(c.is_primary_key, c.is_nullable) for c in lines.columns] == [
        (True, False), (True, False), (False, True)
    ]


@pytest.mark.parametrize(("dialect", "sql", "data_type"), [
    ("postgresql", 'CREATE TABLE public.t ("Id" BIGSERIAL, PRIMARY KEY ("Id"));', "BIGSERIAL"),
    ("oracle", 'CREATE TABLE "BIZ"."T" ("ID" NUMBER(18) PRIMARY KEY);', "NUMBER"),
    ("sqlite", "CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT);", "INTEGER"),
])
def test_source_dialect_handles_local_types_and_quoting(tmp_path, dialect, sql, data_type):
    table, = _extract(tmp_path, sql, dialect).tables
    column, = table.columns
    assert column.data_type == data_type
    assert column.is_primary_key and not column.is_nullable


def test_hive_typed_partitions_and_spark_partition_references(tmp_path):
    hive, = _extract(tmp_path, """
        CREATE EXTERNAL TABLE ods.events (
            attrs MAP<STRING, STRING>
        ) PARTITIONED BY (dt STRING COMMENT '日期') STORED AS PARQUET;
    """, "hive").tables
    assert [c.name for c in hive.columns] == ["attrs", "dt"]
    assert hive.columns[0].data_type == "MAP<STRING, STRING>"
    assert hive.columns[1].is_partition and hive.columns[1].description == "日期"

    spark, = _extract(tmp_path, """
        CREATE TABLE events (id INT, dt STRING) USING parquet PARTITIONED BY (dt);
    """, "sparksql").tables
    assert [(c.name, c.is_partition) for c in spark.columns] == [("id", False), ("dt", True)]


@pytest.mark.parametrize("bad_sql", [
    "CREATE TABLE secret_table AS SELECT 1 AS id",
    "CREATE TABLE secret_table (id INT) AS SELECT * FROM ok",
    "CREATE TABLE secret_table LIKE ok",
    "CREATE TABLE secret_table (id INT, missing_type)",
    "CREATE TABLE secret_table (id INT,, amount DECIMAL(18, 2))",
    "CREATE TABLE secret_table (id INT,)",
    "CREATE TABLE secret_table (id INT, ID INT)",
    "CREATE TABLE secret_table (id INT, PRIMARY KEY (missing))",
    "CREATE TABLE secret_table (id INT PRIMARY KEY, code INT, PRIMARY KEY (code))",
    "CREATE TABLE secret_table (id INT, PRIMARY KEY (id, id))",
    "CREATE TABLE secret_table (id INT) UNSUPPORTED_SUFFIX",
    "CREATE TABLE secret_table (id INT, broken VARCHAR(",
    "CREATE TABLE catalog.db.secret_table (id INT)",
])
def test_unparsed_table_or_column_rejects_whole_batch_without_leaking_ddl(tmp_path, caplog, bad_sql):
    path = tmp_path / "ddl.sql"
    path.write_text(f"CREATE TABLE ok (id INT); {bad_sql};", encoding="utf-8")
    pipeline = GraphBuilderPipeline()
    graph = Mock()
    with pytest.raises(ValueError, match="第 2 条") as exc:
        pipeline.run_full_pipeline("offline", {"ddl_path": str(path)},
                                   enable_enrichment=False, neo4j_client=graph)
    assert "secret_table" not in str(exc.value) + caplog.text
    assert pipeline.result is None
    graph.execute_write_transaction.assert_not_called()
