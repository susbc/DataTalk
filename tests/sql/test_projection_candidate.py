"""合成赛果上验证只去掉明确的分子或排名列。"""

from contextlib import closing
import sqlite3

import pytest

from core.chain.query_plan import QueryPlan
from core.sql.projection_candidate import trim_intermediate


RATIO = """SELECT team AS 组别, SUM(CASE WHEN points > 8 THEN 1 ELSE 0 END) AS hits,
 1.0 * SUM(CASE WHEN points > 8 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS 达标占比
 FROM games GROUP BY team HAVING COUNT(*) > 1 ORDER BY 达标占比 DESC LIMIT 2"""
QUESTION = "各组得分超过8的占比，只输出组别、达标占比。"
RANK = """WITH ranked AS (
 SELECT team, id, DENSE_RANK() OVER (PARTITION BY team ORDER BY points DESC) AS pos FROM games
) SELECT pos, team, id FROM ranked WHERE pos <= 2 ORDER BY team, id LIMIT 3 OFFSET 1"""
TOP = "各组前两名，返回team、id。"


@pytest.mark.parametrize(
    "sql,question,keep",
    [
        (RATIO, QUESTION, (0, 2)),
        (RANK, TOP, (1, 2)),
        (
            "SELECT id, r FROM (SELECT id, ROW_NUMBER() OVER (ORDER BY points DESC,id) AS r "
            "FROM games) sub WHERE r = 1",
            "取最高的一条，只给id",
            (0,),
        ),
        (
            "SELECT team, points, points * 1.0 / 10 AS rate FROM games ORDER BY id",
            "只输出：team、rate。",
            (0, 2),
        ),
    ],
)
def test_original_rows_and_column_order_survive(sql, question, keep):
    plan = QueryPlan.from_question(question)
    fixed = trim_intermediate(sql, "sqlite", plan)
    assert fixed and fixed.columns == len(keep) and fixed.stages and fixed.reason
    assert trim_intermediate(fixed.sql, "sqlite", plan) is None
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE games(team,id,points);
            INSERT INTO games VALUES ('A',1,12), ('A',2,8), ('A',3,12),
                ('B',4,9), ('B',5,6), ('B',6,7);
        """)
        rows = db.execute(sql)
        result = db.execute(fixed.sql)
        assert result.description == tuple(rows.description[i] for i in keep)
        assert result.fetchall() == [tuple(row[i] for i in keep) for row in rows]


@pytest.mark.parametrize("dialect", ["sqlite", "mysql", "hive"])
def test_remove_only_final_select_item(dialect):
    fixed = trim_intermediate(RANK, dialect, QueryPlan.from_question(TOP))
    assert fixed and fixed.sql == RANK.replace("SELECT pos, team", "SELECT team")


@pytest.mark.parametrize(
    "question",
    [
        "",
        "按组统计达标占比",
        "输出组别、达标占比等",
        "不输出组别、达标占比",
        "不列出组别、达标占比",
        "请别显示组别、达标占比",
        "不能返回组别、达标占比",
        "返回组别、达标占比，另加人数",
        "输出组别、达标占比、hits",
        "输出达标占比、组别",
        "输出组别、占比",
        "先列出组别，再输出组别、达标占比",
        "输出组别、组别",
        "请给我组别、达标占比，hits",
    ],
)
def test_ambiguous_or_incomplete_list(question):
    assert trim_intermediate(RATIO, "sqlite", QueryPlan.from_question(question)) is None


@pytest.mark.parametrize(
    "sql",
    [
        RATIO.replace("SELECT team", "SELECT DISTINCT team"),
        RATIO.replace("SELECT team", "SELECT *, team"),
        RATIO.replace("SELECT team", "SELECT COUNT(*) AS n, team"),
        RATIO.replace("GROUP BY team", "GROUP BY 1"),
        RATIO.replace("ORDER BY 达标占比", "ORDER BY 3"),
        RATIO.replace("ORDER BY 达标占比", "ORDER BY hits"),
        RATIO.replace("HAVING COUNT(*)", "HAVING hits"),
        RATIO.replace("points > 8", "points > 9", 1),
        RATIO.replace("AS hits", "AS 组别"),
        RATIO.replace("AS hits", "AS 达标占比"),
        RATIO + "; DELETE FROM games",
        RATIO + "; SELECT 1",
        "INSERT INTO revised " + RATIO,
        "SELECT team AS 组别, id, points/id AS 达标占比 FROM games",
        "SELECT team AS 组别, points AS hits, hits/id AS 达标占比 FROM games",
    ],
)
def test_avoid_changing_group_order_and_other_outputs(sql):
    assert trim_intermediate(sql, "sqlite", QueryPlan.from_question(QUESTION)) is None


@pytest.mark.parametrize(
    "sql",
    [
        RANK.replace("pos <= 2", "id <= 2"),
        RANK.replace("pos <= 2", "pos <= 2 OR id = 3"),
        RANK.replace("DENSE_RANK()", "SUM(points)"),
        RANK.replace("SELECT pos, team", "SELECT pos, pos, team"),
        "SELECT pos,team,id FROM games WHERE pos=1",
        "SELECT pos,team,id FROM games WHERE pos=1 UNION SELECT pos,team,id FROM games",
    ],
)
def test_rank_column_requires_window_provenance_and_filter(sql):
    assert trim_intermediate(sql, "sqlite", QueryPlan.from_question(TOP)) is None


DAY = "同日重复展示的全站指标，按统计日期每天只给一行，列出日期、全站净销售额，日期升序。"
DAILY = "SELECT stat_date,global_net_sales FROM dashboard WHERE global_order_cnt>global_buyer_cnt ORDER BY stat_date"


def test_deduplicate_projected_day_only():
    plan = QueryPlan.from_question(DAY)
    result = trim_intermediate(DAILY, "hive", plan)
    assert result and "DISTINCT" in result.sql
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE TABLE dashboard (stat_date,global_net_sales,global_order_cnt,global_buyer_cnt)"
        )
        db.executemany(
            "INSERT INTO dashboard VALUES (?,?,?,?)",
            [(1, 5, 3, 2), (1, 5, 3, 2), (2, 5, 4, 3), (3, 6, 3, 3)],
        )
        assert list(db.execute(result.sql)) == [(1, 5), (2, 5)]
    assert not trim_intermediate(result.sql, "hive", plan)


@pytest.mark.parametrize(
    "sql",
    [
        DAILY.replace("stat_date,", ""),
        DAILY.replace("global_net_sales", "category_id"),
        DAILY + " LIMIT 1",
        DAILY.replace("global_net_sales", "SUM(global_net_sales)"),
        DAILY.replace("global_net_sales", "RANDOM()"),
    ],
)
def test_reject_daily_projection_with_unproved_grain(sql):
    assert trim_intermediate(sql, "hive", QueryPlan.from_question(DAY)) is None
