from contextlib import closing
import sqlite3

import pytest

from core.sql.group_scope_repair import repair_group_scope


@pytest.fixture
def schema():
    model = {
        "runs": {
            "run_id": "流水编号",
            "team_id": "队伍编号",
            "stage": "阶段：4-等待 7-拒收 9-签收",
            "cost": "运费金额",
            "margin": "收益",
            "expire": "到期时间，NULL永久",
            "active": "启用",
            "grade": "评级：1-甲 2-乙",
            "tool": "器材",
        },
        "teams": {"team_id": "队伍编号", "active": "启用"},
    }
    return {
        "tables": [{"table_name": n} for n in model],
        "columns": [
            dict(
                table_name=t,
                column_name=k,
                column_comment=v,
                column_type="INT",
                is_nullable=k == "expire",
                is_primary_key=i == 0,
            )
            for t, cols in model.items()
            for i, (k, v) in enumerate(cols.items())
        ],
    }


SINGLE = """
    SELECT team_id, COUNT(*), SUM(CASE WHEN stage=7 THEN 1 ELSE 0 END)
    FROM runs WHERE active=1 AND stage<>4 GROUP BY team_id
"""
SQ = "只看出现过拒收的队伍，统计全部运单笔数和拒收笔数，等待不算拒收。"
MANY = """
    SELECT team_id, SUM(margin), COUNT(CASE WHEN cost=0 THEN 1 END)
    FROM runs WHERE active=1 AND cost>0 GROUP BY team_id
    HAVING SUM(CASE WHEN cost>0 THEN 1 END)>=1 AND COUNT(CASE WHEN cost=0 THEN 1 END)>0
"""
MQ = "筛选至少一次正金额运费、也至少有一次运费金额为零的队伍，返回全部收益合计和免运费笔数。"
EXTREME = """
    SELECT team_id,COUNT(run_id),MIN(CASE WHEN expire IS NULL THEN 0 ELSE grade END)
    FROM runs WHERE active=1 AND (expire IS NULL OR grade=2) GROUP BY team_id
    HAVING SUM(CASE WHEN expire IS NULL THEN 1 ELSE 0 END)>0
    AND SUM(CASE WHEN grade=2 THEN 1 ELSE 0 END)>0
"""
EQ = "找出开过永久运单也开过评级为2的运单的队伍，列出全部运单的最低评级和总条数。"
CONSTANT = """
    SELECT t.team_id,r.tool, COUNT(*) FROM teams t JOIN runs r ON t.team_id=r.team_id
    WHERE t.active=1 AND r.active=1 GROUP BY t.team_id,r.tool HAVING COUNT(DISTINCT r.tool)=1
"""
CQ = "所有运单都使用同一种器材的队伍，显示唯一器材与运单笔数。"


@pytest.mark.parametrize(
    "sql,question,expected",
    [
        (SINGLE, SQ, [(1, 3, 1)]),
        (MANY, MQ, [(1, 90, 1)]),
        (EXTREME, EQ, [(1, 3, 1)]),
        (CONSTANT, CQ, [(1, 5, 3)]),
    ],
    ids=["subset", "independent", "overlap", "constant"],
)
def test_group_level_qualification_keeps_all_active_records(schema, sql, question, expected):
    result, notes = repair_group_scope(sql, "sqlite", schema, question)
    assert notes and repair_group_scope(result, "sqlite", schema, question) is None
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE runs(run_id,team_id,stage,cost,margin,expire,active,grade,tool);
            INSERT INTO runs VALUES (1,1,4,0,20,5,1,1,5),(2,1,7,10,30,NULL,1,2,5),
              (3,1,9,10,40,5,1,2,5),(4,1,7,100,500,NULL,0,2,7),
              (5,2,4,6,2,5,1,1,7),(6,2,9,8,4,5,1,2,5);
            CREATE TABLE teams(team_id,active);
            INSERT INTO teams VALUES(1,1),(2,1);
        """)
        assert sorted(db.execute(result)) == expected


@pytest.mark.parametrize(
    "sql,question",
    [
        (SINGLE, SQ.replace("等待", "签收")),
        (SINGLE.replace("stage=7", "stage=9"), SQ),
        (SINGLE.replace("stage<>4", "stage<>9"), SQ),
        (SINGLE + " LIMIT 10", SQ),
        (MANY.replace("cost=0", "cost=2"), MQ),
        (MANY.replace(">=1", ">=2"), MQ),
        (MANY.replace("active=1 AND cost>0", "active=1 OR cost>0"), MQ),
        (EXTREME, EQ.replace("评级为2", "评级为1")),
        (EXTREME.replace("THEN 0", "THEN 9"), EQ),
        (CONSTANT.replace("JOIN", "LEFT JOIN"), CQ),
        (CONSTANT.replace(")=1", ")=2"), CQ),
    ],
)
def test_do_not_change_thresholds_codes_or_nonmatching_conditions(schema, sql, question):
    assert repair_group_scope(sql, "sqlite", schema, question) is None


def test_qualification_can_repeat_just_one_of_the_two_conditions(schema):
    sql = EXTREME.replace("MIN(CASE WHEN expire IS NULL THEN 0 ELSE grade END)", "MIN(grade)")
    sql = sql.replace("(expire IS NULL OR grade=2)", "expire IS NULL")
    fixed, _ = repair_group_scope(sql, "sqlite", schema, EQ)
    assert "WHERE active = 1 GROUP BY" in fixed and "MIN(grade)" in fixed
    assert "HAVING SUM(CASE WHEN expire IS NULL" in fixed
    assert repair_group_scope(sql, "sqlite", schema, EQ + "，必须是不同的记录。") is None


def test_only_scope_neutral_order_is_preserved(schema):
    fixed, _ = repair_group_scope(CONSTANT + " ORDER BY t.team_id DESC", "sqlite", schema, CQ)
    assert "GROUP BY t.team_id HAVING" in fixed
    assert fixed.endswith("ORDER BY t.team_id DESC")
    assert repair_group_scope(CONSTANT + " ORDER BY r.tool", "sqlite", schema, CQ) is None


def test_correct_questions_and_existing_having_conditions_are_not_rewritten(schema):
    sql = SINGLE.replace(" AND stage<>4", "") + " HAVING SUM(CASE WHEN stage=7 THEN 1 ELSE 0 END)>0"
    assert repair_group_scope(sql, "sqlite", schema, SQ) is None
    assert repair_group_scope(SINGLE, "sqlite", schema, SQ + "等待不计入总数。") is None
    assert repair_group_scope(MANY.replace(" AND cost>0", ""), "sqlite", schema, MQ) is None


def test_scope_or_nullable_key_prevents_unproven_repair(schema):
    tool = next(c for c in schema["columns"] if c["column_name"] == "tool")
    tool["is_nullable"] = True
    assert repair_group_scope(CONSTANT, "sqlite", schema, CQ) is None
    schema["columns"].append(dict(table_name="runs", column_name="tenant_id"))
    assert repair_group_scope(SINGLE, "sqlite", schema, SQ) is None


BOTH = EXTREME.replace("CASE WHEN expire IS NULL THEN 0 ELSE grade END", "grade").replace(
    "active=1 AND (expire IS NULL OR grade=2)", "expire IS NULL AND grade=2"
)
BOTH_Q = (
    "哪些队伍既开过没有到期时间的运单，又开过评级为2的运单？"
    "一条记录同时满足也算。忽略已删除记录，返回全部记录数和最小的评级。"
)
BAD_COUNT = """
    SELECT t.active,t.team_id,r.tool,COUNT(t.run_id)
    FROM teams t JOIN runs r ON t.team_id=r.team_id
    WHERE t.active=1 AND r.active=1 GROUP BY t.team_id,r.tool
    HAVING COUNT(DISTINCT r.tool)=1 AND COUNT(r.run_id)>0 ORDER BY t.team_id
"""
BAD_COUNT_Q = "找出始终只用一个器材的队伍，列出器材和训练笔数。"


@pytest.fixture
def deleted_schema(schema):
    for table, label in (("runs", ""), ("teams", "0-未删 1-已删")):
        schema["columns"].append(
            dict(
                table_name=table,
                column_name="is_deleted",
                column_comment=label,
                is_nullable=False,
                column_type="INT",
            )
        )
    return schema


def test_overlap_qualifies_group_without_erasing_logical_delete_filter(deleted_schema):
    fixed, notes = repair_group_scope(BOTH, "sqlite", deleted_schema, BOTH_Q)
    assert len(notes) == 2 and "is_deleted" in notes[-1]
    assert repair_group_scope(fixed, "sqlite", deleted_schema, BOTH_Q) is None
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE runs(run_id,team_id,expire,grade,is_deleted);
            INSERT INTO runs VALUES (1,1,NULL,2,0), (2,1,5,1,0), (3,1,NULL,2,1),
                (4,2,4,2,0), (5,2,NULL,1,0), (6,3,NULL,1,0), (7,3,NULL,2,1);
        """)
        assert sorted(db.execute(fixed)) == [(1, 2, 1), (2, 2, 1)]


@pytest.mark.parametrize(
    "change",
    [
        dict(column_comment="1-未删 0-已删"),
        dict(column_comment=""),
        dict(column_type="TEXT"),
        dict(is_nullable=True),
    ],
)
def test_missing_or_conflicting_delete_code_blocks_inference(deleted_schema, change):
    deleted_schema["columns"][-1].update(change)
    assert repair_group_scope(BOTH, "sqlite", deleted_schema, BOTH_Q) is None


def test_misbound_detail_key_and_constant_attribute_corrected_together(schema):
    fixed, notes = repair_group_scope(BAD_COUNT, "sqlite", schema, BAD_COUNT_Q)
    assert len(notes) == 2 and "COUNT(r.run_id)" in fixed and "MIN(r.tool)" in fixed
    assert repair_group_scope(fixed, "sqlite", schema, BAD_COUNT_Q) is None
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE teams(team_id,active);
            INSERT INTO teams VALUES(1,1),(2,1);
            CREATE TABLE runs(run_id,team_id,tool,active);
            INSERT INTO runs VALUES (1,1,5,1),(2,1,5,1),(3,1,1,0),(4,2,2,1),(5,2,3,1);
        """)
        assert list(db.execute(fixed)) == [(1, 1, 5, 2)]


@pytest.mark.parametrize(
    "sql",
    [
        BAD_COUNT.replace("run_id", "grade"),
        BAD_COUNT.replace("t.active,t.team_id", "t.run_id,t.team_id"),
        BAD_COUNT.replace("r.active=1", "r.active=1 AND t.run_id>0"),
        BAD_COUNT.replace("r.active=1", "r.active=1 AND r.tool=5"),
        BAD_COUNT.replace("COUNT(r.run_id)>0", "COUNT(r.run_id)>1"),
        BAD_COUNT.replace("ORDER BY t.team_id", "ORDER BY r.tool"),
    ],
)
def test_only_unambiguous_detail_key_in_count_can_be_rebound(schema, sql):
    assert repair_group_scope(sql, "sqlite", schema, BAD_COUNT_Q) is None
