"""在合成竞赛记录上验证分层聚合、排名和指标去重。"""

from contextlib import closing
import sqlite3

import pytest

from core.sql.layer_repair import repair_layer


@pytest.fixture
def catalog():
    definitions = {
        "members": {"person_id": "会员编号", "zone": "赛区", "score": "积分"},
        "entries": {
            "event_id": "参赛编号",
            "person_id": "会员编号",
            "zone": "赛区ID",
            "squad": "战队",
            "prize": "奖金",
            "valid": "有效",
        },
        "summary": {"day": "统计日期", "zone": "赛区ID", "total": "奖金总额", "overall": "总额"},
    }
    return {
        "tables": [dict(table_name=t) for t in definitions],
        "columns": [
            dict(
                table_name=t,
                column_name=k,
                column_comment=title,
                column_type="INT",
                is_nullable=False,
                is_primary_key=i == 0 and t != "summary",
            )
            for t, fields in definitions.items()
            for i, (k, title) in enumerate(fields.items())
        ],
    }


GAP = """SELECT zone,person_id, (MAX(score) OVER (PARTITION BY zone))-score AS gap FROM members
 WHERE (MAX(score) OVER (PARTITION BY zone))-score<=8 GROUP BY zone,person_id,gap"""
GAP_Q = "分赛区选出与所在组最高分差距不超过8分的会员。"
RANK = """SELECT zone,squad,SUM(prize) AS team_total FROM entries WHERE valid=1
 GROUP BY zone,squad ORDER BY zone,team_total DESC"""
RANK_Q = "每个赛区哪个战队的奖金合计最高？并列都要。"
TOTAL = """WITH passed AS (
 SELECT e.zone,e.person_id,e.prize FROM entries e GROUP BY e.zone,e.person_id HAVING COUNT(e.event_id)>=2)
 SELECT p.zone,COUNT(DISTINCT p.person_id) AS n,SUM(p.prize) AS earnings FROM passed p
 GROUP BY p.zone ORDER BY p.zone"""
TOTAL_Q = "同一赛区中至少两次参赛的会员数和他们所有奖金的合计。"
REPEAT = "SELECT day,zone,total,overall FROM summary WHERE total>overall*0.5 AND overall>0"
REPEAT_Q = "统计日期、赛区ID、奖金总额和总额指标重复展示时只输出一行。"


@pytest.mark.parametrize(
    "sql,question,expected",
    [
        (GAP, GAP_Q, [(1, 1, 0), (1, 2, 8), (2, 4, 0)]),
        (RANK, RANK_Q, [(1, 1, 30), (1, 2, 30), (2, 2, 12)]),
        (TOTAL, TOTAL_Q, [(1, 1, 30)]),
        (REPEAT, REPEAT_Q, [(1, 1, 30, 50), (2, 1, 12, 20)]),
    ],
    ids=["gap", "peak", "subtotal", "distinct"],
)
def test_single_safe_repair_returns_requested_results(catalog, sql, question, expected):
    adjusted, notes = repair_layer(sql, "sqlite", catalog, question)
    assert notes and repair_layer(adjusted, "sqlite", catalog, question) is None
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE members(person_id,zone,score);
            INSERT INTO members VALUES(1,1,30),(2,1,22),(3,1,21),(4,2,14);
            CREATE TABLE entries(event_id,person_id,zone,squad,prize,valid);
            INSERT INTO entries VALUES (1,1,1,1,10,1),(2,1,1,1,20,1),(3,2,1,2,30,1),
                (4,3,1,3,50,0),(5,2,2,1,10,1),(6,4,2,2,12,1);
            CREATE TABLE summary(day,zone,total,overall);
            INSERT INTO summary VALUES(1,1,30,50),(1,1,30,50),(2,1,12,20),(2,2,8,20);
        """)
        assert sorted(db.execute(adjusted)) == expected


@pytest.mark.parametrize(
    "sql,question",
    [
        (GAP.replace("<=8", "<8"), GAP_Q),
        (GAP.replace("<=8", "<=9"), GAP_Q),
        (GAP.replace("BY zone)", "BY zone ORDER BY person_id)"), GAP_Q),
        (GAP.replace("GROUP BY", "AND score>10 GROUP BY"), GAP_Q),
        (RANK.replace(" DESC", " ASC"), RANK_Q),
        (RANK.replace("prize", "valid"), RANK_Q),
        (RANK + " LIMIT 1", RANK_Q),
        (RANK, RANK_Q.replace("并列都要", "只取一支")),
        (TOTAL.replace(">=2", ">=5"), TOTAL_Q),
        (TOTAL.replace("e.event_id", "e.zone"), TOTAL_Q),
        (TOTAL.replace("SUM(p.prize)", "AVG(p.prize)"), TOTAL_Q),
        (TOTAL.replace("e.zone,e.person_id HAVING", "e.zone HAVING"), TOTAL_Q),
        (REPEAT.replace("overall FROM", "overall+1 AS overall FROM"), REPEAT_Q),
        (REPEAT + "; SELECT 1", REPEAT_Q),
        (REPEAT, REPEAT_Q.replace("统计日期", "时间")),
    ],
)
def test_refuse_ambiguous_or_nonmatching_layers(sql, question, catalog):
    assert repair_layer(sql, "sqlite", catalog, question) is None
