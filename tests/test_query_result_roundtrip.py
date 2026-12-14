"""查询执行、页面与下载应保留原查询的投影、值及分页语义。"""
import csv
import io
import json
import sqlite3
from decimal import Decimal
from unittest.mock import Mock

import pytest

from app.pages.chat import _display_rows, _to_csv
from core.history.sqlite_client import SQLiteClient
from core.live_db import LiveDbManager
from core.live_db.manager import _jsonable
from core.sql.generator import SQLGenerator


@pytest.fixture
def local(tmp_path):
    path = tmp_path / "sales.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY)")
        conn.executemany("INSERT INTO sales VALUES (?)", [(i,) for i in range(1, 7)])
    client = SQLiteClient(str(path))
    assert client.connect()
    try:
        yield client
    finally:
        client.close()


@pytest.mark.parametrize(("tail", "values", "truncated"), [
    ("", [1, 2], True), ("; ", [1, 2], True), (" -- tail", [1, 2], True),
    (" LIMIT 0", [], False), (" LIMIT 2", [1, 2], False),
    (" LIMIT 1 OFFSET 2", [3], False), (" LIMIT 2, 4", [3, 4], True),
    (" LIMIT /* size */ 50 OFFSET 4", [5, 6], False),
    (" LIMIT 5 OFFSET 2 -- tail", [3, 4], True),
])
def test_sqlite_limits_preserve_native_expression_and_csv(local, tail, values, truncated):
    generator = SQLGenerator(None, None, Mock(), db_client=local, config={"sql_query_max_rows": 2})
    expression = "CAST('9007199254740993' AS NUMERIC)"
    sql = (
        "WITH page AS (SELECT id FROM sales ORDER BY id LIMIT 6) "
        f"SELECT id, {expression}, id + 10 AS id FROM page ORDER BY id{tail}"
    )
    result = generator.execute_sql(sql, allowed_tables=["sales"])
    assert result["status"] == "success"
    assert result["truncated"] is truncated and result["row_count"] == len(values)
    assert result["data"] == [
        {"id": i, expression: 9007199254740993, "id_2": i + 10} for i in values
    ]
    if values:
        assert all(row[expression] == "9007199254740993" for row in _display_rows(result["data"]))
        assert list(csv.reader(io.StringIO(_to_csv(result["data"])))) == [
            ["id", expression, "id_2"],
            *[[str(i), "9007199254740993", str(i + 10)] for i in values],
        ]


def test_sqlite_preserves_nested_limits_and_only_tightens_the_outer_count(local):
    from core.sql.validator import constrain_read_query

    original = "SELECT * FROM (SELECT id FROM sales LIMIT 5) LIMIT 1, /* size */ 100;"
    result = constrain_read_query(original, max_rows=2, dialect="sqlite")
    assert result == original.replace("100;", "3;")
    assert local.execute_query_limited(result, 2) == ([{"id": 2}, {"id": 3}], True)


def test_sqlite_history_does_not_bind_a_different_cast(local):
    generator = SQLGenerator(None, None, Mock(), db_client=local)
    sql = "SELECT CAST('9007199254740993' AS NUMERIC) AS amount"
    history_id = local.save_sql_history("金额", sql, session_id="s", validation_status="success")
    assert history_id is not None
    changed = generator.execute_sql(
        sql.replace("NUMERIC", "REAL"), history_id=history_id, session_id="s"
    )
    assert changed["status"] == "error" and "不匹配" in changed["error"]
    assert local.get_history_detail(history_id)["execution_status"] == "pending"

    result = generator.execute_sql(f"  {sql};\n", history_id=history_id, session_id="s")
    assert result["data"] == [{"amount": 9007199254740993}]
    assert local.get_history_detail(history_id)["execution_status"] == "success"


@pytest.mark.parametrize("live", [False, True])
def test_text_literals_are_not_parameter_markers(local, live):
    sql = """SELECT '{"n":1}' AS payload, ':id' AS tag, '100%' AS label, 9 % 4 AS modulo"""
    manager = LiveDbManager(configs={"mysql": {"url": f"sqlite:///{local.path}"}}, environ={})
    try:
        generator = SQLGenerator(None, None, Mock(), db_client=local, live_manager=manager)
        result = generator.execute_sql(sql, execution_target="live:mysql" if live else None)
        assert result["status"] == "success"
        assert result["data"] == [{"payload": '{"n":1}', "tag": ":id", "label": "100%", "modulo": 1}]
    finally:
        manager.dispose()


def test_real_sqlite_bindings_and_backslash_text_can_coexist(local):
    sql = r"SELECT :value AS x, '\:id' AS y, ':value' AS z"
    params = {"value": "O'Reilly"}
    rows = [{"x": "O'Reilly", "y": r"\:id", "z": ":value"}]
    assert local.execute_query(sql, params, raise_on_error=True) == rows
    assert local.execute_query_limited(sql, 1, params) == (rows, False)
    assert local.explain_query("SELECT ':id'", timeout_ms=2000)


def test_custom_query_timeout_reaches_the_sqlite_watchdog(local):
    resolve = Mock(wraps=local._resolve_query_timeout_ms)
    local._resolve_query_timeout_ms = resolve
    generator = SQLGenerator(None, None, Mock(), db_client=local, config={"sql_query_timeout_ms": 250})
    assert generator.execute_sql("SELECT 1")["status"] == "success"
    resolve.assert_called_once_with(250)


def test_live_numeric_and_binary_values_survive_json_and_csv():
    raw = {
        "large": Decimal("9007199254740993.00001"), "price": Decimal("5.00"),
        "rate": 1.25, "integer": 5, "missing": None,
        "raw": b"\xff\x00", "text": "商品".encode(), "pg": memoryview(b"\xfe\x00"),
    }
    data = [{key: _jsonable(value) for key, value in raw.items()}]
    assert json.loads(json.dumps(data, allow_nan=False)) == [{
        "large": "9007199254740993.00001", "price": "5.00",
        "rate": 1.25, "integer": 5, "missing": None,
        "raw": "ff00", "text": "商品", "pg": "fe00",
    }]
    assert _display_rows(data) == data
    assert list(csv.reader(io.StringIO(_to_csv(data)))) == [
        list(raw), ["9007199254740993.00001", "5.00", "1.25", "5", "", "ff00", "商品", "fe00"],
    ]
