"""给模型分层计划换物理表名、枚举和数据，并检查不可信片段无法越过表达式边界。"""

from contextlib import closing
import json
import sqlite3

import pytest

from core.sql import candidate_feedback
from core.sql.structured_plan import compile_plan, valid_grain


TABLES = {
    "contracts": "code dept amount state stamp",
    "people": "code region",
    "events": "owner id",
    "private_log": "payload",
}
ALLOWED = ["contracts", "people", "events"]


def schema(fields=None):
    fields = TABLES if fields is None else fields
    return {
        "tables": [{"table_name": k} for k in fields],
        "columns": [
            {"table_name": k, "column_name": c} for k, v in fields.items() for c in v.split()
        ],
    }


def build(*steps, dialect="mysql", meta=None, allowed=ALLOWED):
    return compile_plan(
        json.dumps(dict(steps=steps)), dialect, schema() if meta is None else meta, allowed
    )


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as con:
        con.executescript("""
          CREATE TABLE contracts(code,dept,amount,state,stamp);
          CREATE TABLE people(code,region);
          INSERT INTO people VALUES (101,1),(102,1),(103,1),(104,2),(105,3);
          INSERT INTO contracts VALUES
            (101,1,13,8,'2026-03-21'),(101,1,7,8,'2026-03-21'),(101,1,900,7,'2026-03-22'),
            (102,1,20,8,'2026-03-23'),(103,1,5,8,'2026-03-24'),(104,2,8,8,'2026-03-25');
        """)
        yield con


@pytest.mark.parametrize("dialect", ["sqlite", "hive", "mysql"])
def test_composes_group_qualification_window_filter_and_sort(db, dialect):
    compiled = build(
        dict(
            source="contracts AS t",
            joins=[["inner", "people p", "p.code=t.code"]],
            grain="按区域和协议号汇总",
            group=["p.region", "t.code"],
            filter="t.state=8",
            select=["p.region", "t.code", "SUM(t.amount) AS volume"],
            having="COUNT(*) >= 1",
        ),
        dict(
            name="ranked",
            source="s1",
            select=[
                "region",
                "code",
                "volume",
                "DENSE_RANK() OVER (PARTITION BY region ORDER BY volume DESC) AS pos",
                "SUM(volume) OVER (PARTITION BY region) AS denom",
            ],
        ),
        dict(
            source="ranked AS r",
            select=["r.region", "r.code", "1.0*r.volume/NULLIF(r.denom,0) AS part"],
            filter="r.pos=1",
            order=["r.region", "r.code DESC"],
            limit=3,
        ),
        dialect=dialect,
    )
    assert compiled.columns == 3 and len(compiled.stages) == 3
    assert db.execute(compiled.sql).fetchall() == [
        (1, 102, 20 / 45),
        (1, 101, 20 / 45),
        (2, 104, 1),
    ]


def test_fenced_json_and_output_alias_filters(db):
    text = json.dumps(
        {
            "intent": "; DROP TABLE contracts",
            "steps": [
                {
                    "grain": "explain -- do not insert me",
                    "from": "contracts c",
                    "select": "c.dept, COUNT(*) AS n",
                    "where": ["c.state=8", "c.amount > 10 OR c.dept=2"],
                    "group_by": "c.dept",
                    "having": "n>=1",
                    "order_by": "n DESC, c.dept ASC",
                }
            ],
        }
    )
    candidate = compile_plan("```json\n" + text + "\n```", "mysql", schema(), ALLOWED)
    assert db.execute(candidate.sql).fetchall() == [(1, 2), (2, 1)]
    assert "DROP" not in str(candidate) and "explain" not in str(candidate)
    assert candidate.columns == 2


def test_left_join_preserves_owners_and_preaggregates(db):
    data = dict(
        source="people p",
        joins=[
            dict(type="LEFT OUTER JOIN", table="contracts c", on=["p.code=c.code", "c.state=8"])
        ],
        select=["p.code", "COALESCE(SUM(c.amount),0) AS value_total"],
        group="p.code",
        order="p.code",
    )
    assert db.execute(build(data).sql).fetchall() == [
        (101, 20),
        (102, 20),
        (103, 5),
        (104, 8),
        (105, 0),
    ]


def test_independent_branches_may_rejoin_an_earlier_layer(db):
    x = build(
        dict(
            name="active", source="contracts", select="code, dept", filter="state=8", distinct=True
        ),
        dict(source="active", select=["dept", "COUNT(*) AS units"], group="dept"),
        dict(
            source="active a",
            joins=[{"source": "s2 b", "on": "a.dept=b.dept"}],
            select=["a.code", "b.units"],
            order="a.code",
        ),
    )
    assert db.execute(x.sql).fetchall() == [(101, 3), (102, 3), (103, 3), (104, 1)]


def test_binding_uses_metadata_not_literal_table_patterns():
    step = {
        "source": "accounts a",
        "select": ["a.item", "SUM(a.measure) AS volume"],
        "group": "a.item",
    }
    assert build(step, meta=schema({"accounts": "item measure"}), allowed=["accounts"])
    assert not build(
        step, meta=schema({"accounts": "item measure company_id"}), allowed=["accounts"]
    )
    assert not build(step, meta=schema({"accounts": "item other"}), allowed=["accounts"])
    assert not build(step, meta=schema({"accounts": "item measure measure"}), allowed=["accounts"])
    assert not build(step, meta=schema({"accounts": "item measure"}))
    assert not build(step, meta=schema({"accounts": "item measure"}), allowed=[])
    assert not build(step, meta=schema({"accounts": "item measure"}), allowed=None)


def test_distinct_namespaces_are_rejected():
    data = dict(
        source="contracts r", joins=[["left", "people p", "p.code=r.code"]], select="r.code"
    )
    meta = schema()
    meta["tables"][0]["database_id"] = 11
    meta["tables"][1]["database_id"] = 12
    assert not build(data, meta=meta)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "[]",
        "null",
        "{'steps':[]}",
        '{"steps":[false]}',
        '{"steps":{}}',
        '{"steps":[{"source":"contracts","select":"amount"}],"steps":[]}',
        '{"steps":[{"source":"contracts","select":"code","select":"amount"}]}',
        '{"steps":[{"source":"contracts","select":"amount","from":"people"}]}',
        '{"steps":[{"source":"contracts","select":"amount"}],"sql":"SELECT 1"}',
        '{"steps":[{"source":"contracts","select":"amount"}]} SELECT 1',
        "1" * 10000,
        "[" * 1200 + "]" * 1200,
        None,
        1,
        False,
    ],
)
def test_invalid_wrappers(content):
    assert not compile_plan(content, "mysql", schema(), ALLOWED)


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "r AS (SELECT 1)"},
        {"source": "private_log"},
        {"source": "people; SELECT code"},
        {"source": "app.contracts"},
        {"source": "(SELECT amount FROM contracts) t"},
        {"source": "contracts c JOIN people p ON p.code=c.code"},
        {"source": "contracts AS SELECT"},
        {"source": "contracts/**/t"},
        {"select": []},
        {"select": None},
        {"select": "*"},
        {"select": "t.*"},
        {"select": "missing"},
        {"select": "tenant.contracts.amount"},
        {"select": "(SELECT MAX(amount) FROM contracts) AS volume"},
        {"select": "DISTINCT code"},
        {"select": "amount UNION SELECT amount"},
        {"select": "amount FROM contracts"},
        {"select": "amount AS bad; DROP TABLE people"},
        {"select": "amount AS `x; ex`"},
        {"select": "amount AS `bad name`"},
        {"select": "amount AS `x.y`"},
        {"select": "amount /*d*/"},
        {"select": "amount -- ignored"},
        {"select": "COUNT(*) AS cnt # comment"},
        {"select": "@secret"},
        {"select": "readfile(code)"},
        {"select": "LOAD_FILE('/tmp')"},
        {"select": "custom_fn(amount)"},
        {"select": "SUM(MAX(amount))"},
        {"select": "ROW_NUMBER() OVER (ORDER BY SUM(amount) OVER ()) AS r"},
        {"select": "1 INTO tmp"},
        {"select": "count(*) AS count FROM contracts WHERE 1=1"},
        {"select": "amount LIMIT 1"},
        {"select": ["amount, state"]},
        {"select": ["amount"] * 25},
        {"filter": "state=8; SELECT 1"},
        {"where": "state=8 OR EXISTS (SELECT 1 FROM people)"},
        {"filter": "state=8 GROUP BY code"},
        {"filter": "state=8 /* comment */"},
        {"filter": "COUNT(*)>1"},
        {"filter": "RANK() OVER (ORDER BY dept) < 3"},
        {"filter": ["state=8", ""]},
        {"filter": {"state": 8}},
        {"group": "dept HAVING 1=1"},
        {"group": "SUM(amount)"},
        {"having": "SUM(amount)>2 ORDER BY amount"},
        {"order": "state DESC LIMIT 1"},
        {"order": "amount OFFSET 1"},
        {"order": "code; DELETE FROM people"},
        {"limit": "2"},
        {"limit": True},
        {"limit": 0},
        {"limit": -1},
        {"limit": 10001},
        {"distinct": "false"},
        {"unknown": True},
        {"grain": {}},
        {"select": "?"},
    ],
)
def test_reject_bad_fragments(changes):
    assert not build({"source": "contracts t", "select": ["t.amount"], **changes})


@pytest.mark.parametrize(
    "joins",
    [
        [["cross", "people p", "p.code=t.code"]],
        [["inner", "people p", "t.code=t.code"]],
        [["left", "people p", "p.code=p.code AND t.amount > 4"]],
        [["left", "people p", "p.code=t.code OR p.code=p.code"]],
        [
            ["inner", "people p", "p.code=t.code AND x.owner=t.code"],
            ["left", "events x", "x.owner=p.code"],
        ],
        [["left", "people t", "t.code=t.code"]],
        [["left", "people p", "p.code=t.code GROUP BY 1"]],
        [["left", "private_log q", "q.payload=t.code"]],
        [["left", "people p", "p.unknown=t.code"]],
        [{"source": "people p", "on": "p.code=t.code", "note": "x"}],
        [["people p", "p.code=t.code"]],
    ],
)
def test_join_bindings_are_local_and_complete(joins):
    assert not build(dict(source="contracts t", select="t.amount", joins=joins))


def test_cte_visibility_and_no_unused_projection():
    base = dict(
        name="by_code", source="contracts", select=["code", "SUM(amount) AS volume"], group="code"
    )
    assert not build(base, dict(source="by_code", select="amount"))
    assert not build(base, dict(source="by_code", select="s1.volume"))
    assert not build(base, dict(source="people", select="region"))
    assert not build(base, dict(name="BY_CODE", source="by_code", select="volume"))
    assert not build({**base, "name": "people"}, dict(source="people", select="volume"))
    assert not build({**base, "source": "by_code"}, dict(source="by_code", select="volume"))
    assert not build({**base, "source": "s2"}, dict(source="by_code", select="volume"))
    assert not build(
        {**base, "select": ["code", "SUM(amount)"]}, dict(source="by_code", select="code")
    )
    assert not build(
        {**base, "select": ["code", "SUM(amount) AS code"]}, dict(source="by_code", select="code")
    )
    assert not build(
        *[dict(source="contracts" if i == 1 else f"s{i - 1}", select="code") for i in range(1, 8)]
    )


def test_unsupported_dialect_and_raw_pseudocolumns():
    assert not build(dict(source="people", select="code"), dialect="postgres")
    assert not build(dict(source="people", select="rowid"), dialect="sqlite")
    assert not build(
        dict(source="people", select="region AS assigned", filter="assigned=7"), dialect="sqlite"
    )
    assert not build(
        dict(source="contracts t", joins=[["inner", "people p", "p.code=t.code"]], select="code")
    )


@pytest.mark.parametrize("dialect", ["mysql", "hive", "sqlite"])
def test_outer_row_condition_is_conjoined_after_window(db, dialect):
    before = dict(
        source="contracts",
        select=["code", "amount", "LAG(amount) OVER (PARTITION BY code ORDER BY amount) AS prior"],
    )
    after = dict(
        source="s1",
        select=["code", "amount", "prior"],
        filter="prior IS NULL OR amount>10",
        having="amount<10 OR prior=7",
        order="code,amount",
    )
    result = build(before, after, dialect=dialect)
    assert "HAVING" not in result.sql
    assert "WHERE (prior IS NULL OR amount > 10) AND (amount < 10 OR prior = 7)" in result.sql
    assert db.execute(result.sql).fetchall() == [
        (101, 7, None),
        (101, 13, 7),
        (103, 5, None),
        (104, 8, None),
    ]


def test_source_only_having_has_no_projection_or_window_dependencies(db):
    row = dict(
        source="contracts c",
        select=["code", "amount AS price"],
        having="c.amount>=20",
        order="code",
    )
    compiled = build(row)
    assert "HAVING" not in compiled.sql
    assert db.execute(compiled.sql).fetchall() == [(101, 900), (102, 20)]
    for term in ["price>=20", "missing>1", "1=1"]:
        assert not build({**row, "having": term})
    assert not build({**row, "select": "code, AVG(amount) OVER () AS avg_amount"})
    assert not build({**row, "select": "code, amount*2 AS amount", "having": "amount>10"})
    assert not build({**row, "order": "ROW_NUMBER() OVER (ORDER BY amount)"})


def test_keep_true_having_before_order_and_limit(db, monkeypatch):
    base = dict(source="contracts", select="COUNT(*) AS n", having="COUNT(*)>=3")
    sql = build(base).sql
    assert "HAVING" in sql and "WHERE" not in sql
    if sqlite3.sqlite_version_info >= (3, 39, 0):
        assert db.execute(sql).fetchall() == [(6,)]
    # 交付的 MySQL 保留 HAVING。模拟库的语法与 CI 所用的 SQLite 版本有关。
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 38, 5))
    stmt, _, original = candidate_feedback._render(sql, "mysql", ALLOWED, schema())
    assert "HAVING" in original.sql() and "HAVING" not in stmt
    assert db.execute(stmt).fetchall() == [(6,)]
    sql = build(
        {
            **base,
            "select": "dept, COUNT(*) AS n",
            "group": "dept",
            "having": "n>=2",
            "order": "n DESC",
            "limit": 1,
        }
    ).sql
    assert "HAVING" in sql and db.execute(sql).fetchall() == [(1, 5)]
    assert "HAVING" in candidate_feedback._render(sql, "mysql", ALLOWED, schema())[0]


@pytest.mark.parametrize("predicate,expected", [("COUNT(*)=0", [(0,)]), ("COUNT(*)>0", [])])
def test_global_aggregate_on_empty_input_in_legacy_simulation(db, monkeypatch, predicate, expected):
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 38, 5))
    sql = build(dict(source="contracts", filter="amount<0", select="COUNT(*) AS n", having=predicate)).sql
    stmt, _, _ = candidate_feedback._render(sql, "mysql", ALLOWED, schema())
    assert db.execute(stmt).fetchall() == expected


@pytest.mark.parametrize("group", ["SUBSTR(stamp,1,7)", "SUBSTR(t.stamp,1,7)", "period_key"])
def test_computed_group_bound_as_a_whole(db, group):
    q = dict(
        source="contracts t",
        select="SUBSTR(t.stamp,1,7) AS period_key, SUM(amount) AS volume",
        group=group,
        order="period_key",
        having="volume>=100",
    )
    candidate = build(q)
    assert db.execute(candidate.sql).fetchall() == [("2026-03", 953)]
    assert not build({**q, "select": q["select"] + ", stamp"})
    assert not build({**q, "order": "t.stamp"})
    assert not build({**q, "having": "t.stamp IS NOT NULL"})
    assert not build({**q, "group": "SUBSTR(stamp,1,6)"})


def test_window_over_aggregations_does_not_mask_free_columns(db):
    q = dict(
        source="contracts t",
        select="t.dept, ABS(t.dept) AS label, SUM(amount) AS paid, "
        "SUM(SUM(amount)) OVER () AS denominator, "
        "DENSE_RANK() OVER(ORDER BY SUM(amount) DESC) AS position_no",
        group="dept",
        order="position_no",
    )
    assert db.execute(build(q).sql).fetchall() == [(1, 1, 945, 953, 1), (2, 2, 8, 953, 2)]
    assert not build({**q, "select": q["select"].replace("SUM(SUM(amount))", "SUM(amount)")})
    assert not build(
        {**q, "select": q["select"].replace("ORDER BY SUM(amount)", "ORDER BY amount")}
    )
    assert not build({**q, "select": q["select"].replace("OVER ()", "OVER (PARTITION BY code)")})
    assert not build({**q, "select": q["select"].replace("ABS(t.dept)", "ABS(t.amount)")})


@pytest.mark.parametrize(
    "overrides",
    [
        {"select": "code, SUM(amount)"},
        {"select": "amount+COUNT(*)"},
        {"select": "CASE WHEN code=1 THEN SUM(amount) ELSE 0 END"},
        {"select": "SUM(amount)", "order": "code DESC"},
        {"select": "SUM(amount)", "having": "code IS NOT NULL"},
        {"select": "dept, code", "group": "dept"},
        {"select": "stamp, amount", "group": "SUBSTR(stamp,1,7)"},
        {"select": "dept, MAX(code) AS last_code, amount", "group": "dept"},
        {"select": "SUM(amount) AS amount", "group": "amount"},
        {"select": "SUM(amount) AS paid", "group": "paid"},
        {"select": "ROW_NUMBER() OVER (ORDER BY code) AS rn", "group": "rn"},
        {"select": "code, SUM(amount) AS paid", "group": "1"},
        {"select": "dept, SUM(amount) AS n", "group": "dept", "having": "SUM(n)>0"},
        {"select": "dept, SUM(amount) AS n", "group": "dept", "order": "state"},
        {"select": "dept, code AS x, amount AS x"},
    ],
)
def test_rejects_sqlite_arbitrary_group_member(overrides):
    assert not build({"source": "contracts", **overrides}, dialect="sqlite")


def test_early_step_cannot_emit_non_key_detail():
    first = dict(source="contracts", select="dept, stamp, amount", group="dept, stamp")
    second = dict(source="s1", select="dept,stamp,amount", having="amount>1")
    assert not build(first, second)
    assert build({**first, "select": "dept, stamp, SUM(amount) AS amount"}, second)


@pytest.mark.parametrize("dialect", ["sqlite", "hive", "mysql"])
@pytest.mark.parametrize(
    "query,expected",
    [
        ("SELECT dept, SUM(amount) FROM contracts", False),
        ("SELECT dept, SUM(amount) FROM contracts GROUP BY code", False),
        ("SELECT SUM(amount) FROM contracts ORDER BY dept", False),
        ("SELECT SUM(amount) FROM contracts HAVING dept > 0", False),
        ("SELECT * FROM contracts GROUP BY dept", False),
        ("SELECT code FROM (SELECT code, SUM(amount) AS s FROM contracts) x", False),
        ("WITH x AS (SELECT code, SUM(amount) AS s FROM contracts) SELECT code FROM x", False),
        ("SELECT COUNT(*) FROM contracts", True),
        ("SELECT DISTINCT dept FROM contracts", True),
        ("SELECT code, SUM(amount) OVER (PARTITION BY dept) FROM contracts", True),
        ("SELECT dept, SUM(SUM(amount)) OVER () FROM contracts GROUP BY dept", True),
        ("SELECT dept, SUM(amount) OVER () FROM contracts GROUP BY dept", False),
        ("SELECT code, ROW_NUMBER() OVER (ORDER BY amount) FROM contracts", True),
        ("SELECT code, ROW_NUMBER() OVER (ORDER BY amount) FROM contracts GROUP BY code", False),
    ],
)
def test_independent_sql_checks_each_group_and_window(query, expected, dialect):
    assert valid_grain(query, dialect, schema()) is expected


@pytest.mark.parametrize(
    "original,proposed",
    [
        (
            "SELECT dept, SUM(typo) AS a, COUNT(1) FROM contracts GROUP BY dept ORDER BY a DESC",
            "SELECT c.dept, SUM(c.amount) AS b, COUNT(*) FROM contracts c GROUP BY c.dept ORDER BY b DESC",
        ),
        (
            "WITH x AS (SELECT code, SUM(typo) AS val FROM contracts GROUP BY code) SELECT code, val FROM x",
            "WITH y AS (SELECT c.code, SUM(amount) AS n FROM contracts c GROUP BY c.code) SELECT code, n FROM y",
        ),
        (
            "SELECT p.amount, p.region FROM contracts c JOIN people p ON c.code=p.code",
            "SELECT a.amount, b.region FROM contracts a INNER JOIN people b ON a.code=b.code",
        ),
    ],
)
def test_binding_repairs_can_requalify_and_rename_outputs(original, proposed):
    assert valid_grain(proposed, "mysql", schema(), original=original)


@pytest.mark.parametrize(
    "original,proposed",
    [
        (
            "SELECT SUM(typo), COUNT(amount) FROM contracts",
            "SELECT SUM(amount), COUNT(*) FROM contracts",
        ),
        (
            "SELECT COUNT(DISTINCT typo) FROM contracts",
            "SELECT COUNT(code) FROM contracts",
        ),
        (
            "SELECT dept, SUM(typo) FROM contracts WHERE state=8 GROUP BY dept",
            "SELECT dept, SUM(amount) FROM contracts WHERE state=7 GROUP BY dept",
        ),
        (
            "SELECT dept, SUM(typo) FROM contracts GROUP BY dept HAVING COUNT(*)>1",
            "SELECT dept, SUM(amount) FROM contracts GROUP BY dept",
        ),
        (
            "SELECT code, LAG(typo) OVER (PARTITION BY dept ORDER BY stamp) FROM contracts",
            "SELECT code, LAG(amount) OVER (PARTITION BY dept ORDER BY stamp DESC) FROM contracts",
        ),
        (
            "SELECT code, LAG(typo) OVER (PARTITION BY dept ORDER BY stamp) FROM contracts",
            "SELECT code, LAG(amount) OVER (PARTITION BY code ORDER BY stamp) FROM contracts",
        ),
        (
            "SELECT p.amount, p.region FROM contracts c JOIN people p ON c.code=p.code",
            "SELECT c.state, p.region FROM contracts c JOIN people p ON c.code=p.code",
        ),
        (
            "SELECT a.code, b.typo FROM contracts a LEFT JOIN contracts b ON a.code=b.code",
            "SELECT b.code, b.amount FROM contracts a LEFT JOIN contracts b ON a.code=b.code",
        ),
        (
            "SELECT a.code, b.typo FROM contracts a LEFT JOIN contracts b ON a.code=b.code",
            "SELECT a.code, a.amount FROM contracts a LEFT JOIN contracts b ON a.code=b.code",
        ),
        (
            "SELECT SUM(typo), AVG(typo) FROM contracts",
            "SELECT SUM(amount), AVG(state) FROM contracts",
        ),
        (
            "SELECT c.code FROM contracts c JOIN people p ON c.code=p.typo",
            "SELECT c.code FROM contracts c JOIN people p ON c.code=c.code",
        ),
        (
            "SELECT code FROM contracts WHERE typo=state",
            "SELECT code FROM contracts WHERE state=state",
        ),
        (
            "SELECT a.code, b.typo FROM contracts a LEFT JOIN contracts b ON a.code=b.code",
            "SELECT a.code, b.amount FROM contracts a JOIN contracts b ON a.code=b.code",
        ),
        (
            "WITH x AS (SELECT code, SUM(typo) AS val FROM contracts GROUP BY code) SELECT code FROM x",
            "WITH x AS (SELECT code, SUM(amount) AS val FROM contracts GROUP BY code) SELECT val FROM x",
        ),
    ],
)
def test_binding_failure_cannot_change_known_fields_roles_or_filters(original, proposed):
    assert not valid_grain(proposed, "mysql", schema(), original=original)


def keyed_meta(*columns):
    meta = schema()
    for field in meta["columns"]:
        field["is_primary_key"] = (
            field["table_name"] == "people" and field["column_name"] in columns
        )
        field["is_nullable"] = False
    return meta


@pytest.mark.parametrize("dialect", ["mysql", "sqlite", "hive"])
@pytest.mark.parametrize(
    "join",
    [
        ["inner", "totals t", "base.dept=totals.dept"],
        [["inner", "totals t", "base.dept=totals.dept"]],
        {"kind": "inner", "source": "totals t", "on": "base.dept=totals.dept"},
    ],
)
def test_final_projection_and_branch_name_resolution(db, dialect, join):
    plan = {
        "steps": [
            dict(name="base", source="contracts", select="dept, code, amount", filter="state=8"),
            dict(name="totals", source="base", select="dept, SUM(amount) AS volume", group="dept"),
            dict(
                source="base b",
                join=join,
                select=["base.dept", "b.code", "b.amount", "totals.volume"],
            ),
        ],
        "final_select": dict(
            source="s3",
            select=["dept", "code", "amount", "volume"],
            filter="amount*2>=volume",
            order="code",
        ),
    }
    result = compile_plan(json.dumps(plan), dialect, schema(), ALLOWED)
    assert len(result.stages) == 4
    assert "b.dept = t.dept" in result.sql
    assert db.execute(result.sql).fetchall() == [(2, 104, 8, 8)]


@pytest.mark.parametrize(
    "final",
    [
        "SELECT amount FROM s1",
        {"source": "s1", "select": "code FROM private_log"},
        {"source": "s1", "select": "stamp"},
        {"source": "s1", "select": "dept, SUM(amount)"},
        {"source": "private_log", "select": "payload"},
        {
            "source": "s1",
            "select": "amount",
            "join": ["left", "private_log q", "q.payload=s1.code"],
        },
        {"source": "s1", "select": "amount", "join": [], "joins": []},
        {"source": "s1", "select": "SUM(amount)", "sql": "SELECT 1"},
    ],
)
def test_final_projection_keeps_scope_and_expression_limits(final):
    step = dict(source="contracts", select="dept, code, amount")
    plan = dict(steps=[step], final_select=final)
    assert not compile_plan(json.dumps(plan), "mysql", schema(), ALLOWED)


def test_final_projection_counts_toward_layer_limit():
    plan = dict(
        steps=[dict(source="contracts", select="code")]
        + [dict(source=f"s{i}", select="code") for i in range(1, 6)],
        final_select=dict(source="s6", select="code"),
    )
    assert not compile_plan(json.dumps(plan), "mysql", schema(), ALLOWED)


def test_cte_name_fallback_requires_distinct_scoped_relations_and_complete_join(db):
    a = dict(name="base", source="contracts", select="dept, code, amount", filter="state=8")
    b = dict(name="totals", source="base", select="dept, SUM(amount) AS volume", group="dept")
    last = dict(
        source="base totals",
        joins=[["left", "totals totals", "base.dept=totals.dept"]],
        select="base.code, totals.volume",
        order="base.code",
    )
    result = build(a, b, last)
    assert db.execute(result.sql).fetchall() == [
        (101, 45),
        (101, 45),
        (102, 45),
        (103, 45),
        (104, 8),
    ]
    assert not build(
        a, b, {**last, "joins": [["left", "totals totals", "totals.dept=totals.dept"]]}
    )
    assert not build(a, b, {**last, "select": "totals.amount"})
    assert not build(a, b, {**last, "select": "contracts.amount"})
    assert not build(
        a, b, {**last, "source": "base x", "joins": [["left", "totals x", "base.dept=totals.dept"]]}
    )
    assert not build(
        a, {**last, "source": "base x", "joins": [["left", "base y", "base.code=y.code"]]}
    )
    assert not build(
        a,
        b,
        {
            **last,
            "source": "base y",
            "joins": [
                ["left", "totals z", "base.dept=totals.dept AND later.id=1"],
                ["inner", "events later", "later.id=base.code"],
            ],
        },
    )


@pytest.mark.parametrize("dialect", ["mysql", "sqlite"])
def test_primary_key_proof_follows_renamed_columns(db, dialect):
    first = dict(source="people p", select="p.code AS owner, p.region", group="p.code")
    second = dict(source="s1 t", select="t.owner, t.region", group="t.owner", order="t.owner")
    result = build(first, second, meta=keyed_meta("code"), dialect=dialect)
    assert "GROUP BY" not in result.sql
    assert (
        db.execute(result.sql).fetchall()
        == db.execute("SELECT code, region FROM people ORDER BY code").fetchall()
    )
    assert not build(first, second, meta=keyed_meta("code", "region"), dialect=dialect)
    assert not build(first, second, meta=keyed_meta("code"), dialect="hive")
    for bad_key in ({"is_primary_key": "true"}, {"is_nullable": True}, {"is_nullable": None}):
        meta = keyed_meta("code")
        next(c for c in meta["columns"] if c["is_primary_key"]).update(bad_key)
        assert not build(first, second, meta=meta, dialect=dialect)


@pytest.mark.parametrize(
    "changes",
    [
        {"group": "ABS(p.code)"},
        {"group": "p.region"},
        {"select": "p.region AS code, p.code", "group": "code"},
        {"joins": [["left", "contracts c", "p.code=c.code"]]},
        {"having": "COUNT(*)>1"},
        {"select": "p.code, p.region, SUM(p.code)"},
        {"select": "p.code, p.region, ROW_NUMBER() OVER (ORDER BY p.code) AS rn"},
    ],
)
def test_unique_source_proof_is_not_assumed_after_joins_or_aggregate(changes):
    detail = dict(source="people p", select="p.code, p.region", group="p.code")
    assert not build({**detail, **changes}, meta=keyed_meta("code"))


def test_grouped_output_carries_only_its_complete_key(db):
    first = dict(source="contracts", select="dept, code, SUM(amount) AS volume", group="dept, code")
    last = dict(source="s1", select="dept, code, volume", group="dept, code", order="code")
    result = build(first, last)
    assert result.sql.count("GROUP BY") == 1
    assert db.execute(result.sql).fetchall() == [
        (1, 101, 920),
        (1, 102, 20),
        (1, 103, 5),
        (2, 104, 8),
    ]
    assert not build(first, {**last, "group": "dept"})
    assert not build({**first, "select": "dept, ABS(code) AS code, SUM(amount) AS volume"}, last)
    assert not build({**first, "select": "dept, MAX(code) AS code, SUM(amount) AS volume"}, last)


def test_keep_legal_grouping_even_if_a_primary_key_is_available():
    result = build(
        dict(source="people", select="code", filter="region>0", group="code"),
        meta=keyed_meta("code"),
    )
    assert "GROUP BY code" in result.sql


def test_repeated_cte_alias_cannot_hide_an_unrelated_role_swap():
    a = dict(name="a", source="people", select="code")
    b = dict(name="b", source="contracts", select="code")
    c = dict(name="c", source="people", select="code")
    last = dict(
        source="a b",
        joins=[["inner", "b a", "a.code=b.code"], ["inner", "c a", "a.code=c.code"]],
        select="a.code",
    )
    assert not build(a, b, c, last)
