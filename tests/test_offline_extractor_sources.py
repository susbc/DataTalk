"""离线构建只能写入已解析的目标，文件内容不能切换构建入口。"""
import json
from unittest.mock import Mock

import pytest

from core.graph_builder import GraphBuilderPipeline
from core.graph_builder.extractors.offline_extractor import OfflineExtractor
from core.knowledge.backup import FORMAT as BACKUP_FORMAT
from core.lineage.template import LINEAGE_TEMPLATE


@pytest.mark.parametrize("sql", [
    "USE sales; CREATE TABLE orders (id INT);",
    "CREATE TABLE sales.orders (id INT);",
])
def test_ddl_omits_unreferenced_fallback_database(tmp_path, sql):
    path = tmp_path / "source.sql"
    path.write_text(sql, encoding="utf-8")
    result = OfflineExtractor(str(path), database_name="default_db").extract()
    db, = result.databases
    assert db.name == "sales"
    assert db.database_id == result.tables[0].database_id
    assert "default_database" not in result.metadata


def test_ddl_preserves_explicit_empty_database_and_used_fallback(tmp_path):
    path = tmp_path / "source.sql"
    path.write_text("CREATE DATABASE default_db; CREATE TABLE sales.orders (id INT);", encoding="utf-8")
    result = OfflineExtractor(str(path), database_name="default_db").extract()
    assert [d.name for d in result.databases] == ["default_db", "sales"]
    assert "default_database" not in result.metadata

    path.write_text("CREATE TABLE local_tbl (id INT); USE sales; CREATE TABLE orders (id INT);", encoding="utf-8")
    result = OfflineExtractor(str(path), database_name="default_db").extract()
    assert [d.name for d in result.databases] == ["default_db", "sales"]
    assert [t.database_id for t in result.tables] == [d.database_id for d in result.databases]
    assert result.metadata["default_database"] is True


def test_json_cannot_override_source_type(tmp_path):
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({
        "metadata": {"source_type": "offline", "owner": "demo"},
        "databases": [{"name": "warehouse", "database_id": 0}],
        "tables": [{"name": "items", "columns": [{"name": "id", "type": "INT"}]}],
    }), encoding="utf-8-sig")
    result = GraphBuilderPipeline().extract_from_json(str(path))
    assert result.metadata == {"source_type": "offline_json", "owner": "demo"}
    assert result.tables[0].database_id == 0


@pytest.mark.parametrize(("payload", "message"), [
    ({"nodes": [], "edges": []}, "V2"),
    ({"edges": []}, "V2"),
    ({"format": "text2sql_knowledge_graph", "version": "2.0"}, "V2"),
    ({"format": BACKUP_FORMAT, "nodes": [], "edges": []}, "完整图谱备份"),
    (LINEAGE_TEMPLATE, "血缘"),
    ({"table_lineage": []}, "血缘"),
    ({"metadata": {"schema_version": "1.0.0"}}, "血缘"),
])
def test_legacy_json_cannot_consume_other_formats_even_with_mirrored_tables(tmp_path, payload, message):
    path = tmp_path / "export.json"
    path.write_text(json.dumps({"tables": [{"name": "orders"}], **payload}), encoding="utf-8")
    graph = Mock()
    pipeline = GraphBuilderPipeline(neo4j_client=graph)
    with pytest.raises(ValueError, match=message):
        pipeline.extract_from_json(str(path))
    assert pipeline.result is None
    graph.execute_query.assert_not_called()
    graph.execute_write_transaction.assert_not_called()
