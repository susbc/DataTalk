"""在替换枚举、边界和分组键后验证派生量和集合口径。"""

import sqlite3
from contextlib import closing

import pytest
from sqlglot import parse_one

from core.sql.candidate_feedback import compare_candidate, _channel_values
from core.sql.candidate_plan import Candidate
from core.sql.candidate_selection import prepare
from core.sql.generator import SQLGenerator
from core.chain.sql_chain import SQLGenerationChain

SCHEMA_FIELDS = {
    "roster": "target_type target_id block_scene create_operator create_time expire_time risk_level is_deleted",
    "balances": "user_id account_no currency_code open_channel balance account_status frozen_balance is_deleted",
    "clients": "user_id is_churned rfm_score support_tickets orders_30d event_date",
    "payments": "trans_no pay_channel trans_type",
}


def schema():
    return dict(
        tables=[dict(table_name=t) for t in SCHEMA_FIELDS],
        columns=[
            dict(
                table_name=t,
                column_name=k,
                column_type="DATETIME"
                if k.endswith("_time")
                else "VARCHAR(32)"
                if k == "pay_channel"
                else "INT",
                column_comment={
                    "target_type": "对象类型：5-用户 8-账号",
                    "account_status": "状态：6-正常 9-冻结",
                }.get(k, ""),
            )
            for t, fields in SCHEMA_FIELDS.items()
            for k in fields.split()
        ],
    )


def compile_query(q):
    return prepare(q, schema(), "mysql").candidate


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as con:
        for name, cols in SCHEMA_FIELDS.items():
            con.execute(f"CREATE TABLE {name}({','.join(cols.split())})")
        con.executescript("""
          INSERT INTO roster VALUES
          (5,1,8,1,'2023-03-01','2024-02-29 23:59:59',3,0),
          (5,1,8,2,'2023-02-01','2024-03-01 00:00:00',2,0),
          (5,3,9,3,'2023-02-01',NULL,1,0),
          (5,4,7,2,'2023-03-01',NULL,8,0),
          (5,2,1,2,'2023-03-01',NULL,8,1),
          (8,4,6,3,'2023-02-01',NULL,2,0);
          INSERT INTO balances VALUES
          (1,11,1,5,100,6,12,0),(2,21,1,5,75,6,10,0),(2,22,1,5,125,6,10,0),
          (3,31,2,6,20,9,7,0),(4,41,2,6,1000,6,100,1);
          INSERT INTO clients VALUES
          (1,0,30,2,1,'2023-03-01'),(2,0,30,4,2,'2023-03-02'),(3,0,40,6,3,'2024-03-01'),(4,1,21,9,0,'2024-03-01');
        """)
        yield con


def test_date_cutoff_includes_last_second_and_handles_leap_day(db):
    q = "黑名单按对象类型统计未删除记录，列出类型、截至2024年2月29日当天结束到期的条数、之后到期的条数和没有到期时间的条数。"
    c = compile_query(q)
    assert sorted(db.execute(c.sql)) == [(5, 1, 1, 2), (8, 0, 0, 1)]
    draft = c.sql.replace("<'2024-03-01'", "<='2024-02-29'").replace(
        ">='2024-03-01'", ">'2024-02-29'"
    )
    assert compare_candidate(schema(), "mysql", c, draft, allowed_tables=["roster"]).accept
    assert not compile_query(q.replace("2024", "2023"))
    assert not compile_query(q + "只统计高风险。")


def test_excess_and_truncated_score(db):
    q = "每户留足90，只能调出可用余额超过90的部分。未删除的账户按开户渠道列出开户渠道、可调出户数和可调金额合计。"
    assert sorted(db.execute(compile_query(q).sql)) == [(5, 2, 45), (6, 0, 0)]
    assert not compile_query(q.replace("超过90", "超过91"))
    assert not compile_query(q + "只看正常状态。")
    q = "每张工单从RFM评分扣4分，最低扣到3分。只看扣完不足20分的用户，列出用户ID、原评分、工单数和扣完的评分。按扣完的评分降序，同分按用户ID升序。"
    assert list(db.execute(compile_query(q).sql)) == [(3, 40, 6, 16), (2, 30, 4, 14), (4, 21, 9, 3)]
    assert not compile_query(q + "只算未流失用户。")


def test_group_window_is_physical_and_stable(db):
    q = "按流失状态分开，按评分降序，同分按用户ID升序。列出用户ID、流失标记、工单数，以及本人和前面一人的平均工单数。"
    assert list(db.execute(compile_query(q).sql)) == [
        (3, 0, 6, 6),
        (1, 0, 2, 4),
        (2, 0, 4, 3),
        (4, 1, 9, 9),
    ]
    assert not compile_query(q + "前面不足一人返回空值。")
    q = "用户画像按流失标记列出标记值、最早事件日期、最晚事件日期和有记录的自然月数。"
    assert sorted(db.execute(compile_query(q).sql))[0] == (0, "2023-03-01", "2024-03-01", 2)
    assert not compile_query(q + "只看今年。")


def test_nearest_and_ties(db):
    q = "每个开户渠道找可用余额最接近渠道均值的账户。考虑未删除账户，偏差相同全部保留。输出开户渠道、资金账号、可用余额和绝对偏差。"
    db.execute("DELETE FROM balances WHERE user_id=1")
    assert sorted(db.execute(compile_query(q).sql)) == [
        (5, 21, 75, 25),
        (5, 22, 125, 25),
        (6, 31, 20, 0),
    ]
    assert not compile_query(q + "只取最小的资金账号。")


def test_split_membership_scopes(db):
    prefix = "用户黑名单按对象类型为5的对象ID与持有人用户ID关联，名单和账户都未删除，不看到期。"
    q = (
        prefix
        + "找正常状态的账户，按场景和币种列出场景、币种、账户数和冻结余额总额，同场景重复出现只算一次。"
    )
    assert list(db.execute(compile_query(q).sql)) == [(8, 1, 1, 12)]
    assert not compile_query(q.replace("为5", "为8"))
    q = (
        prefix
        + "给每个在名单上的账户配对，对照户不能在用户黑名单上，币种相同，可用余额最接近。差距相同选资金账号较大的，列出原账号、对照账号和差额绝对值。找不到留空。"
    )
    assert sorted(db.execute(compile_query(q).sql)) == [(11, 22, 25), (31, None, None)]
    assert not compile_query(q + "对照户不可重复。")
    q = prefix + "找不到记4，账户正常记5，账户不正常记6。给出对象ID、风险等级、分类值。"
    assert sorted(db.execute(compile_query(q).sql)) == [(1, 2, 5), (1, 3, 5), (3, 1, 6), (4, 8, 4)]
    assert not compile_query(q.replace("记6", "记4"))


def test_channel_example_is_parameterized_and_proves_non_equivalence():
    c = Candidate("SELECT trans_no FROM payments WHERE pay_channel IN ('card','web')", "", 1)
    assert compare_candidate(
        schema(),
        "mysql",
        c,
        "SELECT trans_no FROM payments WHERE pay_channel='terminal'",
        allowed_tables=["payments"],
    ).accept
    assert _channel_values(
        parse_one("SELECT * FROM payments WHERE pay_channel IN ('a','b;','/c') AND trans_type='x'")
    ) == {"pay_channel": ["a"]}


def test_detail_churn_addition_keeps_date_and_no_scope_leak():
    q = "查询一批流失客户，按用户ID升序，列出用户ID和事件日期。"
    gen = SQLGenerator(None, None, SQLGenerationChain(None))
    draft = "SELECT user_id,event_date FROM clients WHERE event_date>='2021-12-31' ORDER BY user_id"
    r = gen._validate_generation_result(
        dict(status="success", sql=draft),
        "mysql",
        list(SCHEMA_FIELDS),
        [],
        schema_info=schema(),
        user_query=q,
    )
    assert "is_churned" in r["sql"] and "2021-12-31" in r["sql"]
    r = gen._validate_generation_result(
        dict(status="success", sql=draft),
        "mysql",
        list(SCHEMA_FIELDS),
        [],
        schema_info=schema(),
        user_query="不要" + q,
    )
    assert r["sql"] == draft


def test_field_time_equivalence_and_ambiguous_endpoints():
    from core.sql.field_candidates import field_evidence, reconcile_fields

    q = "截至2025年6月30日当天结束，列出未删除黑名单的对象ID、对象类型编码和到期时间。"
    p = prepare(q, schema(), "mysql").intent
    base = "SELECT target_id,target_type,expire_time FROM roster WHERE is_deleted=0 AND "

    def repair(expr, plan=p):
        return reconcile_fields(base + expr, plan, schema(), "mysql")

    def check(expr):
        return dict(field_evidence(parse_one(base + expr, read="mysql"), p, schema(), "mysql"))

    for partial in [
        "expire_time <= '2025-06-30'",
        "expire_time BETWEEN '2025-01-01' AND '2025-06-30'",
    ]:
        assert check(partial)["day_limit"] is False
        candidate = repair(partial)
        assert candidate and "2025-07-01" in candidate.sql and "is_deleted = 0" in candidate.sql
    for whole in ["DATE(expire_time) <= '2025-06-30'", "expire_time < '2025-07-01'"]:
        assert check(whole)["day_limit"] is True and repair(whole) is None
    for extra in ["不含当天。", "不含6月30日。", "同时考虑创建时间。"]:
        assert not repair(
            "expire_time <= '2025-06-30'", prepare(q + extra, schema(), "mysql").intent
        )


def test_explicit_codes_are_not_labels():
    from core.sql.field_candidates import reconcile_fields

    q = "列出账户的资金账号、账户状态编码和冻结余额。"
    sql = "SELECT account_no, CASE WHEN account_status=6 THEN 'active' ELSE 'inactive' END AS state_code, frozen_balance FROM balances WHERE is_deleted=0"

    def fix(q, sql):
        return reconcile_fields(sql, prepare(q, schema(), "mysql").intent, schema(), "mysql")

    c = fix(q, sql)
    assert "account_status AS state_code" in c.sql and "CASE" not in c.sql
    assert not fix(q + "改成中文。", sql)
    assert not fix(q, sql + " ORDER BY state_code")
    assert not fix(q, sql.replace("account_status", "balance"))


def test_measure_joiner_does_not_create_an_extra_output():
    from core.chain.query_plan import QueryPlan

    p = QueryPlan.from_question(
        "按开户渠道给出开户渠道、账户数、冻结金额占可用余额和冻结余额之和的比例。"
    )
    assert not p.ir.outputs or len(p.ir.outputs) == 3


def test_conditional_denominator_keeps_the_two_populations(db):
    from core.sql.contract_repair import _fraction
    from core.sql.join_repair import _catalog

    _, fields = _catalog(schema())
    fields["clients"]["event_date"]["column_type"] = "DATE"
    q = "SELECT SUM(CASE WHEN user_id=1 THEN support_tickets ELSE 0 END)/NULLIF(SUM({}),0) FROM clients"
    good = parse_one(
        q.format("CASE WHEN is_churned=0 THEN support_tickets ELSE 0 END"), read="mysql"
    )
    assert _fraction(good, fields, "mysql")
    assert db.execute(good.sql()).fetchone()[0] == pytest.approx(2 / 12)
    for expr in (
        "support_tickets+1",
        "CASE WHEN user_id=1 THEN support_tickets ELSE orders_30d END",
        "CASE WHEN is_churned=0 THEN support_tickets END",
        "CASE WHEN user_id=1 THEN event_date ELSE 0 END",
        "CASE WHEN user_id=1 THEN support_tickets WHEN user_id=3 THEN orders_30d ELSE 0 END",
    ):
        query = parse_one(q.format(expr), read="mysql")
        before = query.sql()
        assert not _fraction(query, fields, "mysql") and query.sql() == before


def test_day_offsets_do_not_drop_the_clock_or_mutate_the_original(db):
    from core.sql.candidate_feedback import _render

    def render(expression):
        return _render(
            "SELECT " + expression + " FROM roster WHERE risk_level=3",
            "mysql",
            ["roster"],
            schema(),
        )

    stmt, _, ast = render("expire_time+INTERVAL 1 DAY, DATE(expire_time)-INTERVAL 3 DAY")
    assert "INTERVAL" in ast.sql("mysql")
    assert db.execute(stmt).fetchone() == ("2024-03-01 23:59:59", "2024-02-26")
    for expr in (
        "target_id + INTERVAL 1 DAY",
        "expire_time-INTERVAL 1 MONTH",
        "expire_time+INTERVAL 1.5 DAY",
    ):
        assert not render(expr)


def test_share_threshold_preserves_equalities_and_rejects_exclusions(db):
    from core.chain.semantic_ir import SemanticIR

    q = "按是否流失分组,本人工单占比至少五成。工单总数为零的组跳过。列出用户ID、流失标记、个人工单量、全组工单总量和占比。"
    for threshold in ["不低于50%", "至少五成", "达到0.5"]:
        query = q.replace("至少五成", threshold)
        assert SemanticIR.parse(query).share_threshold().value == 5000
        assert sorted(db.execute(compile_query(query).sql)) == [(3, 0, 6, 12, 0.5), (4, 1, 9, 9, 1)]
    assert list(db.execute(compile_query(q.replace("至少", "超过")).sql)) == [(4, 1, 9, 9, 1)]
    for text in (
        "排除超过两成",
        "不满两成",
        "至少三成半",
        "超过0.123456",
        "至少两成且低于三成",
        "低于20%的用户不算",
        "大于101%",
        "不超过七成的人除外",
    ):
        assert SemanticIR.parse(text).share_threshold() is None
        assert not compile_query(q.replace("至少五成", text))


def test_exclusive_membership_counts_roster_rows_not_joined_accounts(db):
    meta = schema()
    meta["columns"].append(
        dict(table_name="roster", column_name="id", column_type="INT", is_primary_key=True)
    )
    db.executescript("""
        ALTER TABLE roster ADD COLUMN id INTEGER;
        UPDATE roster SET id=rowid;
        INSERT INTO balances VALUES (1,12,1,5,100,6,12,1);
        UPDATE balances SET is_deleted=1 WHERE account_no=31;
        UPDATE roster SET target_id=77 WHERE target_type=5 AND target_id=4;
        INSERT INTO roster(target_type,target_id,is_deleted,id) VALUES (8,12,0,11),(8,99,0,12);
    """)
    q = "只查未删名单,黑名单类型5通过用户ID找账户,类型8用资金账号,不看到期。每条只归一类,其他类型不统计。按对象类型列出类型编码、未删账户匹配数、只匹配已删账户数和完全没有匹配数。"

    def get(question):
        return prepare(question, meta, "mysql").candidate

    assert sorted(db.execute(get(q).sql)) == [(5, 2, 1, 1), (8, 0, 1, 2)]
    assert not get(q.replace("类型8", "类型5"))
    assert not get(q + "只计算本月创建的名单。")
    meta["columns"][-1]["is_primary_key"] = False
    assert not get(q)


def test_share_does_not_discard_other_group_constraints():
    from core.chain.semantic_ir import SemanticIR

    q = "按流失标记分组，工单总数为0时跳过，个人工单占比小于等于0.2的用户，输出流失标记、用户ID、个人工单数、全组工单总数、占比。"
    assert SemanticIR.parse(q).share_threshold().op == "<="
    assert compile_query(q)
    for condition in (
        "超过20%的用户一律排除",
        "不超过20%且组内人数至少7人",
        "超过30%的全部不要",
        "不足三成的用户，排除三人小组",
        "至少三成且工单超过五张",
    ):
        assert not compile_query(q.replace("小于等于0.2的用户", condition))


def test_date_arithmetic_has_no_artificial_counterexample():
    from core.sql.candidate_feedback import _render

    def compare(a, b):
        return compare_candidate(
            schema(),
            "mysql",
            Candidate("SELECT " + a + " FROM roster", "", 1),
            "SELECT " + b + " FROM roster",
            allowed_tables=["roster"],
        )

    for sign, fn in [("+", "DATE_ADD"), ("-", "DATE_SUB")]:
        decision = compare(
            "create_time" + sign + "INTERVAL 1 DAY", fn + "(create_time,INTERVAL 1 DAY)"
        )
        assert (decision.original, decision.alternative, decision.accept) == ("ok", "ok", False)
    assert not compare("create_time < create_time+INTERVAL 0 DAY", "0").accept
    for stmt in (
        "SELECT DATE_ADD(expire_time,INTERVAL 1 MONTH) FROM roster",
        "SELECT expire_time+INTERVAL 1 DAY FROM (SELECT DATE(expire_time) AS expire_time FROM roster) d",
    ):
        assert _render(stmt, "mysql", ["roster"], schema()) is None


def test_preceding_rows_alone_do_not_include_the_current_row():
    q = "按流失标记分组，按RFM评分降序、用户ID升序，{}，输出用户ID、流失标记、本人工单数、平均工单数。"
    for note in (
        "不包括本人，只计算前3人的平均工单数",
        "只计算前3人的平均工单数",
        "前3人和自己，本人不算",
        "前3人和本人一起，不计自己",
    ):
        assert not compile_query(q.format(note))


def test_score_delta_is_not_adjusted_score_and_month_span_is_not_distinct_months():
    score = "用户画像的RFM评分，每张工单扣2分，最低0分，保留调整后低于50分的用户。按调整后评分升序、用户ID升序。输出用户ID、原始评分、工单数、调整后得分。"
    assert compile_query(score)
    for name in ("扣分前后分差", "本次扣减额", "工单占比", "原始工单量"):
        assert not compile_query(score.replace("调整后得分", name))
    months = "按流失状态返回流失标记、最早事件日期、最晚事件日期、首尾相隔月份数，中间没有事件的月份也算。"
    assert not compile_query(months)
