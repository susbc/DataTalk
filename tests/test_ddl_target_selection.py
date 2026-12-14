from unittest.mock import Mock

import pytest
from loguru import logger

from core.graph_builder.extractors.offline_extractor import OfflineExtractor
from core.graph_builder.extractors.live_db_extractor import LiveDBExtractor


def test_unqualified_table_in_multi_database_ddl_needs_explicit_target(tmp_path):
    path = tmp_path / "mixed.sql"
    path.write_text(
        "CREATE DATABASE a; CREATE DATABASE b; CREATE TABLE orders (id INT);", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="USE"):
        OfflineExtractor(ddl_path=str(path)).extract()


def test_comments_strings_and_whitespace_cannot_switch_ddl_target(tmp_path):
    path = tmp_path / "test.sql"
    path.write_text(
        """
        /* CREATE DATABASE deleted; */
        CREATE DATABASE a;
        CREATE DATABASE b;
        USE
         b;
        CREATE
        TABLE orders (id INT) COMMENT='x--y; CREATE DATABASE extraneous;';
        -- USE a;
        CREATE TABLE users (id INT);
    """,
        encoding="utf-8",
    )
    result = OfflineExtractor(ddl_path=str(path)).extract()
    assert [db.name for db in result.databases] == ["a", "b"]
    assert [(t.name, t.database) for t in result.tables] == [("orders", "b"), ("users", "b")]
    assert result.tables[0].description == "x--y; CREATE DATABASE extraneous;"


def test_reused_extractor_does_not_keep_previous_use(tmp_path):
    path = tmp_path / "test.sql"
    path.write_text("USE old; CREATE TABLE orders (id INT);", encoding="utf-8")
    extractor = OfflineExtractor(ddl_path=str(path))
    assert extractor.extract().tables[0].database == "old"
    path.write_text("CREATE DATABASE fresh; CREATE TABLE foo (id INT);", encoding="utf-8")
    assert extractor.extract().tables[0].database == "fresh"


def test_extraction_logs_omit_schema_names_file_paths_and_driver_details(tmp_path, monkeypatch):
    path = tmp_path / "private_path.sql"
    messages = []
    sink = logger.add(messages.append, format="{message}")
    try:
        OfflineExtractor(ddl_path=str(path)).extract()
        path.write_text(
            "CREATE DATABASE private_database; USE private_database; CREATE TABLE private_table (id INT);",
            encoding="utf-8",
        )
        OfflineExtractor(ddl_path=str(path)).extract()
        monkeypatch.setattr(
            "core.graph_builder.extractors.live_db_extractor.create_engine",
            Mock(side_effect=RuntimeError("private_driver_message")),
        )
        assert not LiveDBExtractor("sqlite:///private_db").connect()
    finally:
        logger.remove(sink)
    assert messages and "private_" not in "".join(messages)
