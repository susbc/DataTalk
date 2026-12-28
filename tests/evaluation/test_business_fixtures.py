"""Offline regression checks for the frozen business acceptance set."""

from collections import Counter

import pytest
from sqlalchemy.exc import OperationalError

from core.sql.validator import validate_query_scope
from eval.business_v1 import dialect, load_cases
from eval.business_v1.fixtures import fixture


def test_business_cases_are_distinct_and_balanced():
    cases = load_cases()
    assert Counter(c["id"][0] for c in cases) == {"A": 40, "T": 40, "D": 40}
    for key in ("id", "question", "reference"):
        values = {"".join(c[key].split()).casefold() for c in cases}
        assert "" not in values and len(values) == 120, key


@pytest.mark.parametrize("variant", [0, 1])
def test_business_fixtures_are_read_only_and_scoped(variant):
    with fixture("mysql", variant) as accounts, fixture("hive", variant) as warehouse:
        assert len(accounts[1]) == 8 and len(warehouse[1]) == 16
        assert set(accounts[1]).isdisjoint(warehouse[1])
        for (db, tables), foreign in ((accounts, "user_order"), (warehouse, "user_account")):
            with db.get_connection() as conn, pytest.raises(OperationalError, match="readonly"):
                conn.exec_driver_sql("CREATE TABLE write_probe (id INTEGER)")
            for forbidden in (foreign, "sql_generation_history"):
                scope = validate_query_scope(
                    f"SELECT * FROM {forbidden}", allowed_tables=tables, dialect="sqlite"
                )
                assert not scope["valid"]


@pytest.mark.parametrize(
    ("source", "expected_widths"),
    [("mysql", {1: 41, 2: 39}), ("hive", {1: 10, 2: 10, 3: 15, 4: 5})],
)
def test_reference_answers_distinguish_both_fixtures(source, expected_widths):
    widths = Counter()
    with fixture(source, 0) as (first, tables), fixture(source, 1) as (second, other_tables):
        assert set(tables) == set(other_tables)
        for case in load_cases():
            if dialect(case["id"]) != source:
                continue
            sql = case["reference"]
            scope = validate_query_scope(
                sql, allowed_tables=tables, allowed_schemas=[], dialect=source
            )
            assert scope["valid"], case["id"]
            widths[len(set(scope["tables"]))] += 1
            # A change in incidental row order alone must not count as a different answer.
            a, b = (
                Counter(tuple(row.values()) for row in db.execute_query(sql, raise_on_error=True))
                for db in (first, second)
            )
            assert a and b and a != b, case["id"]
    assert widths == expected_widths
