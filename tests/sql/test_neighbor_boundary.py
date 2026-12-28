import sqlite3

import pytest
from sqlglot import exp, parse_one

from core.sql.neighbor_boundary import neighbor_boundary
from core.sql.scope_recovery import lift_window_filter

PREV = "lag(score,1,0) over(partition by team order by tick)"
NEXT = PREV.replace("lag", "lead")
DRAFT = f"""select team, tick, {PREV} as before_score, score, {NEXT} as after_score
from events where active=1 and score>{PREV} and score>{NEXT}
and ({PREV}!=0 and 0<>{NEXT}) order by team,tick desc limit 10"""
REQUEST = "比较左右相邻的记录，每组第一条和最后一条不选。"


def test_real_zero_and_missing_rows_are_different():
    tree = parse_one(DRAFT, read="sqlite")
    assert neighbor_boundary(tree, REQUEST)
    assert not neighbor_boundary(tree, REQUEST)
    repaired = lift_window_filter(tree.sql(dialect="sqlite"), "sqlite")
    raw = lift_window_filter(DRAFT, "sqlite")
    assert repaired and raw
    db = sqlite3.connect(":memory:")
    try:
        db.executescript("""
            create table events(team, tick,score,active);
            insert into events values
            (1,1,0,1),(1,2,9,0),(1,3,6,1),(1,4,1,1),
            (2,1,2,1),(2,2,4,1),(2,3,0,1),
            (3,1,1,1),(3,2,3,1),(3,3,2,1),
            (4,1,8,1),(4,2,1,1),
            (5,1,8,1),(6,1,null,1),(6,2,9,1),(6,3,5,1);
        """)
        assert db.execute(raw).fetchall() == [(3, 2, 1, 3, 2)]
        assert db.execute(repaired).fetchall() == [
            (1, 3, 0, 6, 1),
            (2, 2, 2, 4, 0),
            (3, 2, 1, 3, 2),
        ]
    finally:
        db.close()


@pytest.mark.parametrize(
    "text",
    [
        "排除首尾，零值也计入",
        "最前或最后的那一项不选",
        "前后记录缺一不可",
        "前后都必须有相邻记录",
        "排除缺少任意一侧的行",
        "前后只要缺一边就跳过",
        "没有前后记录的不列",
        "不要首尾，0也算",
    ],
)
def test_changes_only_matching_windows_and_guard(text):
    other = PREV.replace("score", "weight")
    sql = DRAFT.replace("from events", f",{other} as backup from events")
    old = parse_one(sql)
    q = old.copy()
    assert neighbor_boundary(q, text)
    assert q.selects[-1] == old.selects[-1]
    assert q.args["order"] == old.args["order"]
    assert q.args["limit"] == old.args["limit"]
    assert len(list(q.find_all(exp.Is))) == 2
    assert all(
        isinstance(w.this.args["default"], exp.Null) for w in q.args["where"].find_all(exp.Window)
    )
    assert all(isinstance(q.selects[k].this.this.args["default"], exp.Null) for k in (2, 4))


@pytest.mark.parametrize(
    "text",
    [
        "列出比前后都大的数",
        "要保留首尾，缺少前一条也算",
        "包括首尾，不要排除边界",
        "排除异常但包含首尾",
        "不要排除首尾记录",
        "不需要排除首尾记录",
        "去掉首尾，只看前后都非零的情况",
        "首尾不选，前后不得为０",
        "首尾不要，前后只接受正数",
        "去掉首尾，上一笔为0时也排除",
        "首尾保留但不参与排名",
        "前后任一侧缺少时仍要保留",
        "首尾不选，缺失时补零",
        "没有上一条的跳过",
        "",
    ],
)
def test_no_change_when_evidence_is_absent_ambiguous_or_zero_excluded(text):
    tree = parse_one(DRAFT)
    old = tree.copy()
    assert not neighbor_boundary(tree, text)
    assert tree == old


@pytest.mark.parametrize(
    "sql",
    [
        DRAFT.replace("1,0", "2,0"),
        DRAFT.replace("1,0", "1,null"),
        DRAFT.replace("1,0", "1,'0'"),
        DRAFT.replace("1,0", "1,1"),
        DRAFT.replace("order by tick", ""),
        DRAFT.replace(NEXT, NEXT.replace("score", "other_score")),
        DRAFT.replace(NEXT, NEXT.replace("team", "company")),
        DRAFT.replace(NEXT, NEXT.replace("tick", "tick desc")),
        DRAFT.replace("!=0 and", "!=0 or"),
        DRAFT.replace("!=0 and", "=0 and"),
        DRAFT.replace(f"{PREV}!=0", f"not ({PREV}!=0)"),
        DRAFT.replace("from events", "from (select * from events) t"),
        DRAFT.replace("active=1", "active in (select 1)"),
        DRAFT.replace("order by team,tick", "group by team order by team,tick"),
    ],
)
def test_never_partially_rewrites_an_unsupported_pair(sql):
    tree = parse_one(sql)
    old = tree.copy()
    assert not neighbor_boundary(tree, REQUEST)
    assert tree == old


@pytest.mark.parametrize("role,text", [(PREV, "没有上一笔的不参与"), (NEXT, "必须有下一条记录")])
def test_one_sided_evidence_must_match_role(role, text):
    tree = parse_one(f"select {role} from events where {role}!=0")
    assert not neighbor_boundary(tree, "必须有下一条记录" if role == PREV else "缺少前一条的不要")
    assert neighbor_boundary(tree, text)
    assert isinstance(tree.selects[0].this.args["default"], exp.Null)


def test_decimal_zero_guard_and_join_roles():
    sql = DRAFT.replace("1,0", "1,0.00").replace("!=0", "!=0.0")
    assert neighbor_boundary(parse_one(sql), REQUEST)
    mixed = DRAFT.replace(PREV, PREV.replace("score", "a.score")).replace(
        NEXT, NEXT.replace("score", "b.score")
    )
    mixed = mixed.replace("from events", "from events a join events b on a.team=b.team")
    query = parse_one(mixed)
    assert not neighbor_boundary(query, REQUEST)
