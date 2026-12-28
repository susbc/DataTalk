import sqlite3
from types import SimpleNamespace

import pytest

from core.sql.scope_recovery import lift_window_filter, scope_preserves

SCHEMA = {
    "tables": [{"table_name": "runs"}],
    "columns": [{"table_name": "runs", "column_name": k} for k in ("id", "part", "score", "flag")],
}
LAG = "lag(score, 1, 0) over (partition by part order by id)"
OLD = f"""select r.id, {LAG} as prior from runs r
where flag=1 and score>{LAG} and {LAG}!=0 order by prior desc limit 2"""
NEW = f"""with s as (select id, score, {LAG} as prev from runs where flag=1)
select id, prev from s where prev!=0 and score>prev order by prev desc limit 2"""


def check(old, new, outcome="window_scope"):
    report = SimpleNamespace(outcome=outcome, missing=(outcome,))
    return scope_preserves(old, new, "sqlite", SCHEMA, report)


def test_window_uses_filtered_input_before_comparing_to_previous():
    assert check(OLD, NEW)
    assert check(OLD.replace(LAG + "!=0", "prior!=0"), NEW)
    db = sqlite3.connect(":memory:")
    try:
        db.executescript("""
        create table runs(id, part, score, flag);
        insert into runs values(1,1,0,1),(2,1,3,1),(3,1,10,0),(4,1,4,1),(5,2,5,1);
        """)
        with pytest.raises(sqlite3.OperationalError, match="misuse of window"):
            db.execute(OLD)
        assert db.execute(NEW).fetchall() == [(4, 3)]
        candidate = lift_window_filter(OLD, "sqlite")
        assert check(OLD, candidate)
        assert candidate.count("LAG(") == 1
        assert db.execute(candidate).fetchall() == [(4, 3)]
        assert db.execute(NEW.replace("prev!=0", "prev is not null")).fetchall() != [(4, 3)]
    finally:
        db.close()


@pytest.mark.parametrize(
    "before,after",
    [
        ("lag(", "lead("),
        ("1, 0", "1, null"),
        ("by part", "by flag"),
        ("prev!=0", "prev is not null"),
        ("score>prev", "score>=prev"),
        ("id, prev from", "id, 0 from"),
        ("id, prev from", "prev, id from"),
        ("flag=1", "flag=0"),
        (" where flag=1", ""),
        ("order by id", "order by id desc"),
        ("order by prev desc", ""),
        ("limit 2", "limit 3"),
        ("flag=1)", "flag=1 limit 1)"),
        ("select id, prev", "select distinct id, prev"),
        ("prev!=0", "prev!=0 or 1=1"),
    ],
)
def test_window_constraints(before, after):
    assert not check(OLD, NEW.replace(before, after))


def test_joins_preserve_source_roles():
    win = "sum(a.score) over (partition by b.part)"
    source = "from runs a left join runs b on a.id=b.flag"
    old = f"select b.id {source} where {win}>2"
    new = f"select id from (select b.id, {win} as v {source}) t where v>2"
    assert check(old, new)
    for a, b in (("b.id", "a.id"), ("left join", "join"), ("a.id=b.flag", "b.id=a.flag")):
        assert not check(old, new.replace(a, b))


@pytest.mark.parametrize(
    "old,new",
    [
        (
            "select avg(sum(score)) from runs where flag=1 group by part",
            "select avg(q) from (select sum(score) as q from runs where flag=1 group by part) t",
        ),
        (
            "select part,sum(score) from runs where flag=1 and sum(score)>=8 group by part",
            "with totals as (select part,sum(score) as q from runs where flag=1 group by part) select part,q from totals where q>=8",
        ),
    ],
)
def test_aggregate_grain(old, new):
    assert check(old, new, "aggregate_scope")
    for a, b in (
        ("sum(score)", "count(score)"),
        ("group by part", "group by part,id"),
        ("flag=1", "flag=0"),
    ):
        assert not check(old, new.replace(a, b), "aggregate_scope")


def test_not_a_general_replacement_authorization():
    assert not check(OLD, NEW, "binding")
    assert not check(OLD, NEW + "; select 1")
    assert not check(OLD, NEW + " /* note */")
    assert not check(OLD, NEW.replace("from s", "from s join runs on 1=1"))
    assert not check(OLD, NEW.replace("from s", "from runs"))


def test_fraction_filter_cannot_start_using_rounded_projection():
    window = "sum(score) over (partition by part)"
    ratio = f"score*1.0/{window}"
    old = f"select id,round({ratio},2) from runs where {window}>0 and {ratio}>=0.1"
    new = f"""select id,round(score*1.0/q,2)
              from (select id,score,{window} as q from runs) totals
              where q>0 and score*1.0/q>=0.1"""
    assert check(old, new)
    assert not check(old, new.replace("and score*1.0/q", "and round(score*1.0/q,2)"))
    assert not check(old, new.replace("q>0 and ", ""))


@pytest.mark.parametrize("dialect", ["sqlite", "mysql", "hive"])
def test_lift_computed_window_with_join_and_cast(dialect):
    total = "sum(a.score) over(partition by b.part)"
    old = f"""select a.id as _v0, cast(a.score*1.0/{total} as decimal(9,4)) as q
              from runs a join runs b on a.id=b.flag where (a.flag=1 or a.flag=3)
              and {total}>0 and not (a.score*1.0/{total}<0.1)
              order by q desc, a.id limit 10 offset 1"""
    candidate = lift_window_filter(old, dialect)
    assert candidate and "DECIMAL" in candidate
    report = SimpleNamespace(outcome="window_scope", missing=())
    assert scope_preserves(old, candidate, dialect, SCHEMA, report)


@pytest.mark.parametrize(
    "sql",
    [
        "select id from runs where score>2",
        "select id from runs where row_number() over () =1",
        "select id from runs where lag(score) over(partition by part) >0",
        "select id from runs where score>sum(score) over() group by id",
        "select id from runs where score>sum(score) over() and id in (select id from runs)",
        "select * from runs where score>sum(score) over()",
        OLD + "; delete from runs",
        OLD + " /* hint */",
        OLD.replace("score>", "random()>"),
        OLD.replace("lag(score", "lag(sum(score)"),
    ],
)
def test_lift_rejects_unsupported_or_unsafe_input(sql):
    assert lift_window_filter(sql, "sqlite") is None
