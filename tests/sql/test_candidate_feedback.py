"""用与业务题库无关的表测试校验、候选选择与回退。"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from core.chain.prompts import IncrementalSQLQuery
from core.chain.query_plan import QueryPlan
from core.chain.sql_chain import SQLGenerationChain
from core.sql.candidate_feedback import compare_candidate
from core.sql.candidate_plan import Candidate
from core.sql.candidate_selection import Planning, prepare, authorized_draft
from core.sql.generator import SQLGenerator
from core.sql.plan_constraints import plan_conflicts


def schema_for(name, columns):
    return dict(
        tables=[dict(table_name=name)],
        columns=[dict(table_name=name, column_name=c, column_type="INT") for c in columns.split()],
    )


SCHEMA = schema_for("games", "id team points")
PROFILE = schema_for("profiles", "user_id support_tickets orders_30d is_churned")
Q = "用户画像按近30天下单次数分组，列出订单数、工单总量、流失客户的工单占比，无工单不列。"
ALT = Candidate("SELECT id FROM games", "保留全部行", 1, ("列出每一行",))
PLAN = Planning(ALT)
WINDOW = "SELECT id, ROW_NUMBER() OVER(PARTITION BY team ORDER BY points DESC,id) AS n FROM games WHERE n=1"
DEFAULT = "SELECT DISTINCT team FROM games"


def inspect(alt, sql, **kw):
    return compare_candidate(SCHEMA, "sqlite", alt, sql, allowed_tables=["games"], **kw)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM games",
        "SELECT id AS uid FROM games",
        "SELECT id FROM games ORDER BY id DESC",
        "WITH x AS (SELECT id FROM games) SELECT id FROM x",
    ],
)
def test_equivalent_keeps_model_sql(sql):
    r = inspect(ALT, sql)
    assert not r.accept and r.original == r.alternative == "ok"


def test_order_and_bag_multiplicity_are_separate_constraints():
    assert inspect(ALT, "SELECT id FROM games ORDER BY id DESC", ordered=True).accept
    c = Candidate("SELECT team FROM games", "全部记录", 1)
    assert inspect(c, DEFAULT).accept
    assert not inspect(c, DEFAULT, require_failure=True).accept


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE games",
        "SELECT 1; SELECT id FROM games",
        "SELECT * FROM unknown",
        "SELECT * FROM temp.games",
        "SELECT ? FROM games",
        "SELECT RANDOMBLOB(100) FROM games",
        "SELECT load_extension('fake') FROM games",
        "WITH RECURSIVE x AS (SELECT 1 UNION ALL SELECT 1 FROM x) SELECT * FROM x",
        "SELECT a.id FROM games a CROSS JOIN games b",
        "SELECT id FROM games WHERE 1=1 " + " " * 4096,
    ],
)
def test_never_use_unsupported_predictions_as_evidence(sql):
    assert not inspect(ALT, sql).accept
    assert not inspect(Candidate(sql, "", 1), DEFAULT).accept


def test_wrong_width_or_missing_column_never_selected():
    for candidate in (Candidate(ALT.sql, "", 2), Candidate("SELECT missing FROM games", "", 1)):
        assert not inspect(candidate, None).accept
    assert inspect(ALT, "SELECT missing FROM games").original == "binding"
    assert inspect(ALT, WINDOW).original == "window_scope"
    assert inspect(ALT, "SELECT AVG(SUM(points)) FROM games").original == "aggregate_scope"


def check(sql=DEFAULT, plan=PLAN, question="列出每条记录的编号", config=None, **opts):
    gen = SQLGenerator(None, None, SQLGenerationChain(None), config=config)
    raw = dict(status="success", sql=sql)
    gen._validate_generation_result(
        raw, "mysql", ["games"], [], schema_info=SCHEMA, user_query=question, planning=plan, **opts
    )
    return raw


def test_selected_candidate_has_its_own_validation_and_no_result_data():
    v = check()
    assert v["sql"] == ALT.sql and v["status"] == "success"
    assert v["validation"]["valid"] and len(v["validation"]["business_adjustments"]) == 2
    assert v["validation"]["candidate_feedback"] == dict(
        original="ok", alternative="ok", columns=1, stages=["列出每一行"]
    )


@pytest.mark.parametrize(
    "options",
    [
        {"allow_adjustment": False},
        {"require_scope_validation": True},
        {"single_turn": False},
        {"question": IncrementalSQLQuery("调整排序")},
        {"question": ""},
        {"config": {"sql_validation_enabled": False}},
        {"config": {"sql_scope_enforcement": False}},
        {"config": {"sql_blocked_tables": ["games"]}},
        {"visible_table_names": []},
        {"live_revision": "r1"},
    ],
)
def test_never_reenter_disabled_governed_contexts(options):
    r = check(**options)
    assert r["sql"] == DEFAULT and "candidate_feedback" not in r.get("validation", {})


@pytest.mark.parametrize(
    "stmt",
    [
        "SELECT id FROM unlisted",
        "UPDATE games SET points=0",
        "SELECT missing FROM unlisted",
        "SELECT id FROM other.games",
        "SELECT id FROM games;DROP TABLE games",
    ],
)
def test_cannot_replace_out_of_scope_or_unsafe_draft_or_candidate(stmt):
    assert check(stmt)["sql"] == stmt
    assert check(plan=Planning(Candidate(stmt, "", 1)))["sql"] == DEFAULT


def test_sql_limit_rechecked_on_independent_candidate():
    length = len(DEFAULT)
    assert (
        check(
            plan=Planning(Candidate(ALT.sql + " " * length, "", 1)),
            config={"sql_max_length": length},
        )["sql"]
        == DEFAULT
    )


def test_missing_output_is_only_recovered_with_a_complete_plan():
    gen = SQLGenerator(None, None, SQLGenerationChain(None))
    for question, valid in [(Q, True), (Q + "只看上月。", False), (Q + "已有SQL。", False)]:
        result = gen._validate_generation_result(
            dict(status="insufficient_info", sql=None, error="信息不足"),
            "mysql",
            ["profiles"],
            [],
            schema_info=PROFILE,
            user_query=question,
        )
        assert (result["status"] == "success") == valid
        assert bool(result["sql"]) == valid
        assert bool(result.get("error")) != valid
    r = gen._validate_generation_result(
        dict(status="error", sql=None, error="超时"),
        "mysql",
        ["profiles"],
        [],
        schema_info=PROFILE,
        user_query=Q,
    )
    assert r["error"] == "超时" and not r["sql"]


def test_reverse_metadata_cannot_assume_one_means_churn():
    schema = schema_for("profiles", "user_id support_tickets orders_30d is_churned")
    schema["columns"][-1]["column_comment"] = "流失标记：0-流失 1-未流失"
    assert not prepare(Q, schema, "mysql").candidate


def test_truncated_sql_only_checks_authorized_references():
    def allowed(sql, independent=True):
        return authorized_draft(sql, "sqlite", ["games"], [], [], 2000, independent=independent)

    sql = "WITH t AS (SELECT id FROM games"
    assert allowed(sql)
    assert not allowed(sql, False)
    assert not allowed(sql.replace("games", "unknown"))
    assert not allowed("WITH t AS (DELETE FROM games")
    assert not allowed("SELECT id FROM games WHERE team > 0 AND 1; SELECT id FROM games AND")


def test_generic_window_and_projection_repairs_require_verification():
    r = check(WINDOW, plan=None, question="每组第一名，返回编号与排名")
    assert r["validation"]["valid"] and "_ranked" in r["sql"]
    q = "各组前两名，只输出team、id。"
    sql = "WITH x AS (SELECT team,id,DENSE_RANK() OVER(PARTITION BY team ORDER BY points DESC) AS pos FROM games) SELECT pos, team, id FROM x WHERE pos <= 2"
    assert "SELECT pos," not in check(sql, plan=None, question=q)["sql"]
    assert check(sql, plan=None, question=q.replace("team、", "pos、team、"))["sql"] == sql


@pytest.mark.parametrize("async_mode", [False, True])
def test_plan_compiled_before_first_and_only_call(monkeypatch, async_mode):
    events = []

    def compile_first(*args):
        events.append("plan")
        return prepare(*args)

    def answer(**kwargs):
        events.append("model")
        return dict(status="insufficient_info", sql=None, error="信息不足")

    monkeypatch.setattr("core.sql.generator.prepare", compile_first)
    gen = SQLGenerator(None, None, SQLGenerationChain(None))
    ctx = dict(
        final_query=Q,
        detected_dialect="mysql",
        detected_database_id="demo",
        schema_info=PROFILE,
        knowledge_results=[],
        few_shot_examples=[],
    )
    if async_mode:
        gen._prepare_pipeline_async = AsyncMock(return_value=ctx)
        gen.sql_chain.generate_async = AsyncMock(side_effect=answer)
        result = asyncio.run(gen.generate_sql_async(Q, auto_save_history=False))
    else:
        gen._prepare_pipeline = Mock(return_value=ctx)
        gen.sql_chain.generate = Mock(side_effect=answer)
        result = gen.generate_sql(Q, auto_save_history=False)
    assert events == ["plan", "model"]
    assert result["status"] == "success" and result["validation"]["valid"]


def test_decision_checks_select_scope_and_output_contract():
    def warnings(sql, question="按组求和后算均值"):
        return plan_conflicts(question, sql, "mysql")

    assert warnings("SELECT AVG(SUM(points)) FROM games")
    assert not warnings("SELECT AVG(SUM(points)) OVER() FROM games GROUP BY team")
    assert not warnings("SELECT AVG(s) FROM (SELECT SUM(points) AS s FROM games GROUP BY team) t")
    assert warnings("SELECT id FROM games WHERE RANK() OVER(ORDER BY points)=1")
    assert warnings("SELECT id, team FROM games", "只返回一个字段")
    assert not warnings("SELECT id, team FROM games", "共两列")
    assert not warnings("SELECT * FROM games", "共两列")
    assert warnings("SELECT RANK() OVER(ORDER BY points) FROM games", "并列排名不跳号")
    assert not warnings("SELECT DENSE_RANK() OVER(ORDER BY points) FROM games", "并列排名不跳号")
    q = "双向转账支出和收入的本方与对方要按汇款人和受款方映射"
    assert {"付款", "收款"} <= set(QueryPlan.from_question(q).roles)
    assert warnings("SELECT account_no,opposite_account_no,trans_type FROM records", q)
    assert not warnings(
        "SELECT CASE WHEN trans_type=3 THEN account_no ELSE opposite_account_no END FROM records", q
    )


def test_decimal_cast_in_denominator_preserves_fraction():
    from core.sql.contract_repair import repair_contract

    sql = "SELECT SUM(points)/CAST(COUNT(DISTINCT team) AS DECIMAL(16,4)) AS avg_value FROM games"
    result = repair_contract(sql, "mysql", SCHEMA, "平均每队得分")
    assert result and "1.0 * SUM" in result[0] and "CAST(COUNT" in result[0]
    assert not repair_contract(sql, "mysql", SCHEMA, "平均值只取整数")


def test_no_generic_fallback_for_unproved_joined_ranking():
    from core.sql.candidate_selection import window_fallback

    sql = "SELECT t.id FROM games t JOIN points p ON t.id=p.id QUALIFY ROW_NUMBER() OVER(PARTITION BY t.team ORDER BY p.value)=1"
    assert not window_fallback(sql, "mysql", SCHEMA)


def test_probe_distinguishes_membership_from_repeated_matches():
    fields = {
        "wallets": "account_no user_id is_deleted",
        "flags": "id target_id target_type is_deleted",
    }
    schema = {
        "tables": [{"table_name": t} for t in fields],
        "columns": [
            dict(table_name=t, column_name=c, column_type="TEXT" if c.endswith("_id") else "INT")
            for t, keys in fields.items()
            for c in keys.split()
        ],
    }
    eligible = "target_type=1 AND is_deleted=0"
    alt = Candidate(
        "SELECT COUNT(*) FROM wallets WHERE is_deleted=0 AND user_id IN "
        f"(SELECT target_id FROM flags WHERE {eligible})",
        "同一账户只计算一次", 1,
    )
    duplicated = (
        "SELECT COUNT(*) FROM wallets w JOIN flags f ON w.user_id=f.target_id "
        "WHERE f.target_type=1 AND f.is_deleted=0 AND w.is_deleted=0"
    )
    assert compare_candidate(schema, "sqlite", alt, duplicated, allowed_tables=list(fields)).accept
