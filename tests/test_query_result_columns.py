"""本地和活体查询的同名列应按投影顺序保留到 CSV。"""
import csv
import io
import sqlite3

import pytest

from app.pages.chat import _to_csv
from core.history.sqlite_client import SQLiteClient
from core.live_db import LiveDbManager


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize(("projection", "headers"), [
    ("s.id, c.id", ["id", "id_2"]),
    ("s.id AS order_id, c.id AS buyer_id", ["order_id", "buyer_id"]),
    ("s.id, c.id, s.amount AS id_2, c.id", ["id", "id_3", "id_2", "id_4"]),
])
def test_join_columns_preserved_in_results_and_csv(tmp_path, live, projection, headers):
    path = tmp_path / "join.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE sales (id INTEGER, client_id INTEGER, amount INTEGER);
            CREATE TABLE clients (id INTEGER);
            INSERT INTO sales VALUES (101, 9, 45), (102, 9, 89);
            INSERT INTO clients VALUES (9);
        """)
    sql = f"SELECT {projection} FROM sales s JOIN clients c ON s.client_id = c.id ORDER BY s.id"
    if live:
        manager = LiveDbManager(configs={"mysql": {"url": f"sqlite:///{path}"}}, environ={})
        try:
            rows, truncated = manager.execute("mysql", sql, max_rows=1)
        finally:
            manager.dispose()
    else:
        client = SQLiteClient(str(path))
        assert client.connect()
        try:
            rows, truncated = client.execute_query_limited(sql, max_rows=1)
        finally:
            client.close()

    values = [101, 9, 45, 9][:len(headers)]
    assert truncated
    assert rows == [dict(zip(headers, values))]
    assert list(csv.reader(io.StringIO(_to_csv(rows)))) == [headers, list(map(str, values))]
