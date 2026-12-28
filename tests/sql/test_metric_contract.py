from contextlib import closing
import sqlite3

from sqlglot import parse_one
import pytest

from core.sql.candidate_feedback import compare_candidate
from core.sql.candidate_plan import Candidate
from core.sql.candidate_selection import disposable_drafts, prepare, proposals_for
from core.sql.semantic_coverage import audit, _daily
from core.sql.generator import SQLGenerator
from core.chain.sql_chain import SQLGenerationChain


FIELDS = {
    "profiles": "user_id event_date support_tickets orders_30d rfm_score is_churned",
    "flags": "target_type target_id create_operator create_time is_deleted block_scene risk_level",
    "wallets": "user_id account_no currency_code account_type risk_level balance frozen_balance is_deleted open_channel",
    "events": "trans_no trans_type fee_amount trans_status account_no trans_amount actual_amount balance_after is_deleted create_time",
    "changes": "account_no freeze_amount",
}


def dataset(fields):
    return dict(
        tables=[dict(table_name=t) for t in fields],
        columns=[
            dict(table_name=t, column_name=c, column_type="INT")
            for t, columns in fields.items()
            for c in columns.split()
        ],
    )


SCHEMA = dataset(FIELDS)


def compile_one(question):
    return prepare(question, SCHEMA, "mysql").candidate


def review(question, sql):
    plan = prepare(question, SCHEMA, "mysql")
    return audit(
        plan.intent,
        dict(sql=sql, validation=dict(valid=True)),
        SCHEMA,
        "mysql",
        list(FIELDS),
        [],
        [],
        2000,
        plan.contract,
    )


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as c:
        for k, fields in FIELDS.items():
            c.execute(f"CREATE TABLE {k} ({','.join(fields.split())})")
        c.executescript("""
        INSERT INTO profiles VALUES (1,'2025-01-01',1,0,50,1),(2,'2025-01-02',8,1,50,1),(3,'2025-01-01',1,0,60,0),(4,'2025-02-03',0,1,20,0);
        INSERT INTO flags VALUES(1,'aa',11,'2025-01-02',0,7,1),(1,'bb',21,'2025-01-02',0,8,3),(2,'cc',6,'2025-01-04',0,1,1),(1,'gg',7,'2025-01-06',1,7,2);
        INSERT INTO wallets VALUES (1,11,1,1,2,5,2,0,1),(2,12,1,1,3,5,1,0,1),(3,13,2,2,2,0,0,0,1),(1,14,1,1,2,50,100,1,1);
        """)
        yield c


def test_activity_amount_population_and_empty_month(db):
    q = "用户画像按事件日每月统计工单，返回年月、用户总数、近30天订单为0的用户数、零单用户的工单占该月总工单的比例。分母为0用NULL。"
    assert list(db.execute(compile_one(q).sql)) == [("2025-01", 3, 2, 0.2), ("2025-02", 1, 0, None)]
    assert compile_one(q + "只看已流失的用户。") is None


def test_last_in_each_partition_with_tie_key(db):
    q = "黑名单按对象类型取创建时间最晚一条，时间相同用对象ID最大的。未删除，输出对象类型、对象ID、录入人和创建时间。"
    assert sorted(db.execute(compile_one(q).sql)) == [
        (1, "bb", 21, "2025-01-02"),
        (2, "cc", 6, "2025-01-04"),
    ]
    assert not compile_one(q + "只看未过期。")


def test_excluding_exactly_one_and_preserving_singletons(db):
    q = "未删除账户每个币种去掉余额最低的一个账户，并列去掉账号最大的。列出币种、去掉的资金账号、剩余户数和剩余可用余额合计。"
    assert sorted(db.execute(compile_one(q).sql)) == [(1, 12, 1, 5), (2, 13, 0, 0)]
    assert not compile_one(q + "只算正余额。")


def test_complementary_subsets_do_not_filter_entire_group(db):
    q = "未删账户按币种分组，列出币种、风险等级不为2的户数、风险等级为2的户数和所有账户的可用余额总额。"
    assert sorted(db.execute(compile_one(q).sql)) == [(1, 1, 1, 10), (2, 0, 1, 0)]
    assert not compile_one(q.replace("不为2", "不为3"))


def test_profile_aggregates_select_metric_and_dimension(db):
    q = "用户画像按流失标记统计，列出流失标记、用户数、工单合计、最高RFM评分。"
    assert sorted(db.execute(compile_one(q).sql)) == [(0, 2, 1, 60), (1, 2, 9, 50)]
    assert not compile_one(q + "另外按用户ID汇总。")


@pytest.mark.parametrize(
    "q,sql,key",
    [
        ("每笔交易的交易本金", "SELECT actual_amount FROM events", "source_trans_amount"),
        ("逐笔交易的实际收付额", "SELECT trans_amount FROM events", "source_actual_amount"),
        ("要账户的冻结余额", "SELECT SUM(freeze_amount) FROM changes", "source_frozen_balance"),
        (
            "按流失标记看工单总数",
            "SELECT is_churned,COUNT(support_tickets) FROM profiles GROUP BY is_churned",
            "sum_existing",
        ),
        (
            "根据每笔交易的交易后余额算历史最高余额",
            "SELECT MAX(balance_after) FROM events",
            "ordered_history",
        ),
        (
            "各类黑名单最新的记录",
            "SELECT target_type,target_id FROM flags ORDER BY create_time DESC LIMIT 1",
            "per_group",
        ),
    ],
)
def test_contract_conflicts(q, sql, key):
    assert key in review(q, sql).missing


def test_ambiguous_metrics_stay_unbound():
    p = prepare("按账号统计交易本金", dataset(dict(FIELDS, archive=FIELDS["events"])), "mysql")
    assert "trans_amount" in p.contract.unresolved and not p.contract.measures
    assert not tuple(
        proposals_for(p, "SELECT SUM(actual_amount) FROM events", None, "mysql", SCHEMA)
    )


def test_candidate_selection_checks_source_at_execution():
    gen = SQLGenerator(None, None, SQLGenerationChain(None))
    old = "SELECT account_no, SUM(actual_amount) AS total FROM events GROUP BY account_no"
    q = "按本方账号统计交易本金合计"
    out = gen._validate_generation_result(
        dict(status="success", sql=old), "mysql", list(FIELDS), [], schema_info=SCHEMA, user_query=q
    )
    assert "trans_amount" in out["sql"] and out["validation"]["selection"]["probes"] == 2
    assert review(q, out["sql"]).outcome == "ok"
    assert not review(q, out["sql"]).missing
    for q in ("统计交易本金和实际收付额的差额", "不用本金，只按实际收付额统计"):
        assert not list(proposals_for(prepare(q, SCHEMA, "mysql"), old, None, "mysql", SCHEMA))


def test_second_probe_breaks_correlated_measures():
    candidate = Candidate("SELECT SUM(trans_amount) FROM events", "", 1)
    assert compare_candidate(
        SCHEMA,
        "mysql",
        candidate,
        "SELECT SUM(actual_amount) FROM events WHERE trans_amount>=0",
        allowed_tables=["events"],
    ).accept
    assert compare_candidate(
        SCHEMA,
        "mysql",
        Candidate("SELECT trans_no,trans_amount FROM events", "", 2),
        "SELECT trans_no,actual_amount FROM events",
        allowed_tables=["events"],
    ).accept


def test_daily_equivalence_for_group_distinct_and_ranked():
    forms = [
        "SELECT DISTINCT stat_date,city_code,city_net_sales FROM board",
        "SELECT stat_date,city_code,MAX(city_net_sales) AS city_net_sales FROM board GROUP BY stat_date,city_code",
        "SELECT stat_date,city_code,city_net_sales FROM (SELECT stat_date,city_code,city_net_sales,ROW_NUMBER() OVER(PARTITION BY stat_date,city_code ORDER BY city_net_sales) AS pos FROM board) q WHERE pos=1",
    ]
    for sql in forms:
        assert _daily(
            parse_one(f"SELECT city_code,SUM(city_net_sales) FROM ({sql}) d GROUP BY city_code")
        )
    for bad in (
        "PARTITION BY stat_date",
        "PARTITION BY city_code",
        "PARTITION BY city_code,stat_date,sku",
    ):
        q = forms[2].replace("PARTITION BY stat_date,city_code", bad)
        assert not _daily(
            parse_one(f"SELECT city_code,SUM(city_net_sales) FROM ({q}) d GROUP BY city_code")
        )


def test_discarded_drafts_cannot_smuggle_other_sources():
    def allowed(text):
        return disposable_drafts(text, "mysql", ["events"], [], [], 2000)

    sql = "SELECT trans_no FROM events\n/* 两种解释 */\nSELECT account_no FROM events"
    assert allowed(sql)
    for bad in (
        ";DROP TABLE events",
        " UNION SELECT id FROM hidden",
        " FOR UPDATE",
        " /* other */",
    ):
        assert not allowed(sql + bad)
    assert not allowed(sql.replace("/* ", "/*! "))
    assert not allowed(sql.replace("FROM events", "FROM unknown", 1))


def test_account_people_are_distinct_owners(db):
    q = "按币种统计未删除账户，输出币种、用户数、可用余额合计"
    db.execute("INSERT INTO wallets VALUES (1,15,1,1,2,3,0,0,1)")
    assert sorted(db.execute(compile_one(q).sql)) == [(1, 2, 13), (2, 1, 0)]


@pytest.mark.parametrize(
    "q",
    [
        "按事件日期统计有工单的用户画像，输出事件日期、用户数、工单总数",
        "按事件日期统计上月的用户画像，输出事件日期、用户数、工单总数",
        "按币种统计未删除账户，去掉可用余额最高的一户，平手去掉账号最小的一个账户，输出币种、剩余户数、剩余可用余额合计",
        "按币种统计未删除账户，输出币种、全部账户可用余额合计、风险等级为2的账户数、风险等级不为2的账户数",
        "未删黑名单按对象类型和限制场景选取最早创建的记录，创建时间相同选对象ID最小的，给出对象类型、对象ID、录入人和创建时间",
    ],
)
def test_no_partial_composition(q):
    assert not compile_one(q)


def test_no_duplicate_sum_and_dont_drop_filters():
    from core.sql.semantic_coverage import summary_preserves

    q = "按流失标记统计工单总数和工单有记录的人数"
    old = "SELECT is_churned,SUM(support_tickets),COUNT(support_tickets) FROM profiles GROUP BY is_churned"
    assert not proposals_for(prepare(q, SCHEMA, "mysql"), old, None, "mysql", SCHEMA)
    for protected in [
        old.replace("GROUP", "WHERE support_tickets>0 GROUP"),
        old.replace("COUNT(", "COUNT(DISTINCT "),
        old + " LIMIT 1",
        old + ",event_date",
    ]:
        assert not summary_preserves(protected, old, "mysql")
    assert not review(
        "按账号统计实际交易金额合计",
        "SELECT account_no,SUM(actual_amount) FROM events GROUP BY account_no",
    ).missing


def test_metric_roles_in_filters_and_projection():
    q = "统计实际收付额大于100的交易本金合计"
    bad = "SELECT SUM(actual_amount) FROM events WHERE trans_amount>100"
    good = "SELECT SUM(trans_amount) FROM events WHERE actual_amount>100"
    assert "source_trans_amount" in review(q, bad).missing
    assert not review(q, good).missing


def test_fraction_accepts_complete_indicators_and_preserves_denominator():
    from core.sql.semantic_coverage import preserves, Coverage

    q = "按事件日期统计流失用户占比"
    stmt = "SELECT event_date,{} FROM profiles GROUP BY event_date"
    for expression in (
        "AVG(CASE WHEN is_churned=1 THEN 1.0 ELSE 0 END)",
        "AVG(IF(is_churned=1,1,0))",
        "SUM(is_churned)/COUNT(*)",
    ):
        assert "fraction" in review(q, stmt.format(expression)).covered
    for expression in (
        "AVG(CASE WHEN is_churned=1 THEN 1 END)",
        "AVG(support_tickets)",
        "AVG(CASE WHEN is_churned=1 THEN 1 ELSE 2 END)",
    ):
        assert "fraction" not in review(q, stmt.format(expression)).covered
    initial = stmt.format("SUM(is_churned)")
    fixed = stmt.format("1.0*SUM(is_churned)/COUNT(*)")
    issue = Coverage((), ("fraction",), (), "ok", 2)
    assert preserves(initial, fixed, "mysql", issue)
    assert not preserves(
        initial, fixed.replace("GROUP", "WHERE is_churned=1 GROUP"), "mysql", issue
    )


def test_source_correction_cannot_lose_a_scalar_subquery():
    from core.sql.semantic_coverage import preserves, Coverage

    initial = "SELECT account_no,SUM(actual_amount) FROM events WHERE create_time=(SELECT MAX(create_time) FROM events) GROUP BY account_no"
    fixed = initial.replace("actual_amount", "trans_amount")
    issue = Coverage((), ("source_trans_amount",), (), "ok", 2)
    assert preserves(initial, fixed, "mysql", issue)
    assert not preserves(initial, fixed.replace("MAX(", "MIN("), "mysql", issue)
    assert not preserves(
        initial,
        "SELECT account_no,SUM(trans_amount) FROM events GROUP BY account_no",
        "mysql",
        issue,
    )
