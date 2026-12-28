"""在独立的用户、钱包及名单明细上核对分区、关联粒度与输出顺序。"""

from contextlib import closing
import sqlite3

import pytest
from sqlglot import parse_one

from core.chain.query_plan import QueryPlan
from core.sql.account_steps import build
from core.sql.candidate_plan import Catalog
from core.sql.column_binding import validate_column_bindings


MONTH = (
    "按画像事件日期的月份，每个用户RFM评分比当月最高分低多少？返回用户ID、事件日期、评分、分差。"
)
GAP = "按流失标记分组，RFM评分与组内最高分相差至多两分的用户。列出流失标记、用户ID、评分和组内最高分。"
DAILY = "用户画像按事件日期每天统计工单合计，再按月汇总。列出月份、有记录的天数、最大值、最小值和平均值。"
ADJUST = "每张工单扣2分，RFM评分下限为0，调整后不超过6分。输出用户ID、原始评分、工单数和新分数。按新分数升序，同分按用户ID降序。"
OPENED = "未删资金账户按开户时间逐年按开户渠道统计，列出年份、渠道、去重用户数和币种去重数。"
SPREAD = "未删账户按币种找出可用余额差额最大的两个账户，排除差额为零的币种，并列时全部组合列出。给出币种、高余额账号、低余额账号、差额。"
RECENT = "各限制场景取未删黑名单前两条，创建时间降序，时间相同时取记录ID更大。输出场景、对象类型、对象ID、创建时间、创建人、场景总条数。"
MEMBER = "账户和黑名单均未删，不考虑有效期，类型7的对象ID关联持有人用户ID。"
PAIRS = (
    MEMBER
    + "按开户渠道和名单风险等级统计，输出渠道、名单风险等级、匹配对数、账户风险等级比名单低的对数。"
)
SCENE = (
    MEMBER + "按限制场景、币种汇总，每户只算一次。列出限制场景、币种、正常账户数和冻结余额合计。"
)
BEST = (
    MEMBER
    + "分为上榜和未上榜两组，每组每种币种取冻结余额最高的一户，并列先取可用余额高的，再取账号小的。输出命中标记(命中为1、未命中为0)、币种、账号和冻结余额。"
)
BUCKETS = "黑名单和账户均未删，过期的也算。持有人用户ID命中类型7的对象ID归第一类，剩下的账号命中类型8的对象ID归第二类，其余归第三类。按账号去重，输出币种和三类账户数。"
MATCHES = "未删黑名单记录，过期的也保留，类型7的对象ID关联持有人用户ID，类型8的对象ID关联账号，其余忽略。每种对象类型先写类型码，再写三类记录数量，依次是至少有一个未删除账户、匹配的账户都已删、未匹配。按名单主键去重。"


@pytest.fixture
def facts():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE people(user_id TEXT PRIMARY KEY, event_date TEXT, rfm_score INT,
                                support_tickets INT, is_churned INT);
            INSERT INTO people VALUES
              ('p','2024-04-02 14:00',8,1,0), ('q','2024-04-02 17:30',10,2,1),
              ('r','2024-04-07 08:00',10,0,0), ('s','2024-05-02 15:35',2,5,1);
            CREATE TABLE wallets(account_no TEXT PRIMARY KEY, user_id TEXT, currency_code TEXT,
                                open_channel TEXT, create_time TEXT, balance INT, frozen_balance INT,
                                risk_level INT, account_status INT, is_deleted INT);
            INSERT INTO wallets VALUES
              ('a1','p','USD','Shop','2024-01-05',90,6,2,7,0),
              ('a2','p','USD','Shop','2024-01-06',90,6,6,9,0),
              ('a3','q','USD','Shop','2024-02-04',20,6,5,7,0),
              ('a4','r','USD','Web','2024-02-04',20,2,4,7,0),
              ('a5','d','USD','Shop','2023-01-02',160,12,3,7,1),
              ('a6','p','EUR','Shop','2024-02-09',30,3,3,7,0),
              ('a7','p','EUR','Web','2024-01-10',30,3,4,7,1),
              ('a8','s','EUR','Shop','2025-01-01',30,5,5,7,0);
            CREATE TABLE flags(id INTEGER PRIMARY KEY, target_id TEXT, target_type INT,
                                block_scene TEXT, create_time TEXT, risk_level INT,
                                create_operator TEXT, is_deleted INT);
            INSERT INTO flags VALUES
              (1,'p',7,'X','2024-01-03',4,'King',0),
              (2,'p',7,'X','2024-01-03',4,'Kim',0),
              (3,'p',7,'Y','2024-01-01',6,'Kim',0),
              (4,'a3',8,'X','2024-01-02',5,'Kim',0),
              (5,'a1',8,'X','2024-01-01',2,'King',0),
              (6,'a5',8,'X','2024-01-02',1,'Kim',0),
              (7,'d',7,'X','2024-01-04',3,'Kim',0),
              (8,'missing',7,'X','2024-01-04',3,'King',0),
              (9,'absent',8,'X','2024-01-04',3,'Kim',0),
              (10,'q',7,'X','2024-01-05',7,'King',1),
              (11,'q',6,'X','2024-01-02',2,'King',0);
        """)
        tables = ("people", "wallets", "flags")
        schema = {
            "tables": [dict(table_name=t) for t in tables],
            "columns": [
                dict(
                    table_name=t,
                    column_name=name,
                    column_type=kind,
                    is_primary_key=bool(pk),
                    column_comment="账户状态：7-正常，9-异常" if name == "account_status" else "",
                )
                for t in tables
                for _, name, kind, _, _, pk in db.execute(f"PRAGMA table_info({t})")
            ],
        }
        yield db, schema


def output(facts, question, dialect="sqlite", ordered=False):
    db, schema = facts
    candidate = build(QueryPlan.from_question(question), Catalog(schema, dialect))
    assert candidate and candidate.stages and candidate.reason
    assert len(parse_one(candidate.sql, read=dialect).selects) == candidate.columns
    assert not validate_column_bindings(candidate.sql, schema, dialect)
    rows = db.execute(candidate.sql).fetchall()
    return rows if ordered else sorted(rows)


def test_group_scores_keep_all_ties_and_compare_the_gap(facts):
    assert output(facts, MONTH) == [
        ("p", "2024-04-02 14:00", 8, 2),
        ("q", "2024-04-02 17:30", 10, 0),
        ("r", "2024-04-07 08:00", 10, 0),
        ("s", "2024-05-02 15:35", 2, 0),
    ]
    assert output(facts, GAP) == [(0, "p", 8, 10), (0, "r", 10, 10), (1, "q", 10, 10)]
    alt = GAP.replace("至多两", "少于2").replace(
        "流失标记、用户ID、评分和组内最高分", "用户ID、评分、流失标记、差距"
    )
    assert output(facts, alt) == [("q", 10, 1, 0), ("r", 10, 0, 0)]


def test_recorded_days_include_zero_and_collapse_timestamp_values(facts):
    assert output(facts, DAILY) == [("2024-04", 2, 3, 0, 1.5), ("2024-05", 1, 5, 5, 5)]
    annual = (
        DAILY.replace("按月", "按年")
        .replace("月份", "年份")
        .replace("最大值、最小值", "最小值、最大值")
    )
    assert output(facts, annual) == [("2024", 3, 0, 5, pytest.approx(8 / 3))]


def test_adjustment_floor_threshold_and_multi_column_order(facts):
    assert output(facts, ADJUST, ordered=True) == [("s", 2, 5, 0), ("q", 10, 2, 6), ("p", 8, 1, 6)]
    assert output(facts, ADJUST.replace("不超过", "低于")) == [("s", 2, 5, 0)]
    assert output(facts, ADJUST.replace("降序", "从小到大"), ordered=True) == [
        ("s", 2, 5, 0),
        ("p", 8, 1, 6),
        ("q", 10, 2, 6),
    ]


@pytest.mark.parametrize("dialect", ["mysql", "sqlite"])
def test_period_and_channel_count_independent_distinct_sets(facts, dialect):
    assert output(facts, OPENED, dialect) == [
        ("2024", "Shop", 2, 2),
        ("2024", "Web", 1, 1),
        ("2025", "Shop", 1, 1),
    ]
    monthly = (
        OPENED.replace("逐年", "逐月").replace("年份", "年月").replace("去重用户数", "不同用户人数")
    )
    assert output(facts, monthly) == [
        ("2024-01", "Shop", 1, 1),
        ("2024-02", "Shop", 2, 2),
        ("2024-02", "Web", 1, 1),
        ("2025-01", "Shop", 1, 1),
    ]


def test_extremes_cartesian_ties_exclude_flat_currency(facts):
    assert output(facts, SPREAD) == [
        ("USD", hi, lo, 70) for hi in ("a1", "a2") for lo in ("a3", "a4")
    ]
    assert output(facts, SPREAD.replace("可用余额", "冻结余额")) == [
        ("EUR", "a8", "a6", 2),
        ("USD", "a1", "a4", 4),
        ("USD", "a2", "a4", 4),
        ("USD", "a3", "a4", 4),
    ]


def test_per_scene_top_rows_count_before_cutoff(facts):
    expected = [
        ("X", 7, "missing", "2024-01-04", "King", 9),
        ("X", 8, "absent", "2024-01-04", "Kim", 9),
        ("Y", 7, "p", "2024-01-01", "Kim", 1),
    ]
    assert output(facts, RECENT) == expected
    alt = RECENT.replace("前两条", "最早一条").replace("降序", "升序").replace("更大", "较小")
    assert output(facts, alt) == [("X", 8, "a1", "2024-01-01", "King", 9), expected[-1]]


def test_pairs_keep_duplicates_while_scene_balances_do_not(facts):
    assert output(facts, PAIRS) == [("Shop", 4, 6, 4), ("Shop", 6, 3, 2)]
    assert output(facts, PAIRS.replace("比名单低", "比名单高")) == [
        ("Shop", 4, 6, 2),
        ("Shop", 6, 3, 0),
    ]
    assert output(facts, SCENE) == [
        ("X", "EUR", 1, 3),
        ("X", "USD", 1, 6),
        ("Y", "EUR", 1, 3),
        ("Y", "USD", 1, 6),
    ]


def test_membership_grain_and_priority(facts):
    assert output(facts, BEST) == [
        (0, "EUR", "a8", 5),
        (0, "USD", "a3", 6),
        (1, "EUR", "a6", 3),
        (1, "USD", "a1", 6),
    ]
    assert output(facts, BUCKETS) == [("EUR", 1, 0, 1), ("USD", 2, 1, 1)]
    swapped = BUCKETS.replace("类型7", "类型6")
    assert output(facts, swapped) == [("EUR", 0, 0, 2), ("USD", 1, 1, 2)]
    assert output(facts, MATCHES) == [(7, 3, 1, 1), (8, 2, 1, 1)]


@pytest.mark.parametrize(
    "query",
    [MONTH, GAP, DAILY, ADJUST, OPENED, SPREAD, RECENT, PAIRS, SCENE, BEST, BUCKETS, MATCHES],
)
@pytest.mark.parametrize(
    "extra", ["只统计上季度。", "另列每组去重人数。", "排除状态异常的记录。", "按城市分组。"]
)
def test_unbound_constraints_are_rejected(facts, query, extra):
    assert build(QueryPlan.from_question(query + extra), Catalog(facts[1], "sqlite")) is None


@pytest.mark.parametrize(
    "query",
    [
        MONTH.replace("事件日期的月份", "注册日期的月份"),
        MONTH.replace("分差", "最低分"),
        MONTH.replace("分差", "分差、工单数"),
        MONTH.replace("当月最高分", "全站最高分"),
        GAP.replace("至多两分", "不低于两分"),
        GAP.replace("至多两分", "至少一分且至多两分"),
        GAP.replace("按流失标记分组", "只看流失"),
        GAP.replace("评分和组内最高分", "评分、评分和组内最高分"),
        DAILY.replace("工单合计", "非零工单合计"),
        DAILY + "没记录的日子补0。",
        DAILY.replace("按月", "按年"),
        DAILY.replace("最小值", "中位数"),
        ADJUST.replace("每张", "每两张"),
        ADJUST.replace("扣2分", "不扣2分"),
        ADJUST.replace("调整后", "调整前"),
        ADJUST.replace("下限为0", "下限为10"),
        ADJUST.replace("不超过6分", "不超过6分且超过3分"),
        OPENED.replace("未删", "仅已删除"),
        OPENED.replace("去重用户数", "不去重用户数"),
        OPENED.replace("币种去重数", "币种数"),
        OPENED.replace("渠道、", "渠道、账户数、"),
        SPREAD.replace("全部组合", "只取一个组合"),
        SPREAD.replace("排除", "不排除"),
        SPREAD.replace("差额。", "差额(低减高)。"),
        SPREAD.replace("未删", "不看未删"),
        RECENT.replace("前两条", "最近两天的前两条"),
        RECENT.replace("更大", "更大或更小"),
        RECENT.replace("未删黑名单", "对象类型为7的未删黑名单"),
        RECENT.replace("场景总条数", "场景去重对象数"),
        PAIRS.replace("均未删", "只有账户未删"),
        PAIRS.replace("均未删", "不排除已删"),
        PAIRS.replace("不考虑有效期", "排除过期的名单"),
        PAIRS.replace("不考虑有效期", "只算已过期"),
        PAIRS.replace("比名单低", "不比名单低"),
        PAIRS.replace("匹配对数", "去重匹配对数"),
        PAIRS.replace("账户风险等级比名单低", "名单风险等级比账户低"),
        SCENE.replace("每户", "每人"),
        SCENE.replace("正常账户", "非正常账户"),
        SCENE.replace("冻结余额合计", "可用余额合计"),
        SCENE.replace("持有人用户ID", "资金账号"),
        BEST.replace("命中为1、未命中为0", "命中为0、未命中为1"),
        BEST.replace("账号小", "账号大"),
        BEST.replace("一户", "两户"),
        BUCKETS.replace("类型7", "类型8"),
        BUCKETS.replace("命中类型8", "未命中类型8"),
        BUCKETS.replace("第一类", "第二类").replace("归第二类，其余", "归第一类，其余"),
        BUCKETS.replace("按账号去重", "按用户去重"),
        MATCHES.replace("至少有一个", "仅有一个"),
        MATCHES.replace("按名单主键", "按对象ID"),
        MATCHES.replace("未删黑名单", "未删账户和名单"),
        MATCHES.replace("未匹配", "未匹配、总数"),
    ],
)
def test_reject_uncompiled_scope_or_projection(facts, query):
    assert build(QueryPlan.from_question(query), Catalog(facts[1], "sqlite")) is None


def test_require_known_unique_keys_and_flag_directions(facts):
    schema = facts[1]
    assert build(QueryPlan.from_question(OPENED), Catalog(schema, "hive")) is None
    for c in schema["columns"]:
        if c["column_name"] == "is_deleted":
            c["column_comment"] = "删除标志：0-已删，1-未删"
        if c["column_name"] == "user_id":
            c["is_primary_key"] = False
    for query in (PAIRS, MONTH, OPENED):
        assert build(QueryPlan.from_question(query), Catalog(schema, "sqlite")) is None


@pytest.mark.parametrize(
    "question,table,key,attributes",
    [
        (PAIRS, "flags", "target_id", dict(column_type="INTEGER")),
        (PAIRS, "flags", "target_type", dict(column_type="VARCHAR(3)")),
        (PAIRS, "wallets", "risk_level", dict(column_type="TEXT")),
        (BUCKETS, "wallets", "account_no", dict(column_type="INT")),
        (BEST, "wallets", "account_no", dict(is_primary_key=False)),
        (MATCHES, "flags", "id", dict(is_primary_key=False)),
        (MATCHES, "wallets", "is_deleted", dict(is_nullable=True)),
        (OPENED, "wallets", "create_time", dict(column_type="INT")),
        (DAILY, "people", "event_date", dict(is_nullable=True)),
        (GAP, "people", "rfm_score", dict(column_type="TEXT")),
    ],
)
def test_incompatible_column_metadata(facts, question, table, key, attributes):
    schema = facts[1]
    field = next(
        c for c in schema["columns"] if (c["table_name"], c["column_name"]) == (table, key)
    )
    field.update(attributes)
    assert build(QueryPlan.from_question(question), Catalog(schema, "sqlite")) is None


def test_membership_cannot_drop_additional_join_conditions(facts):
    schema = facts[1]
    edge = dict(
        from_table="flags", to_table="wallets", from_column="target_id", to_column="user_id"
    )
    schema["relationships"] = [edge]
    assert output(facts, PAIRS) == [("Shop", 4, 6, 4), ("Shop", 6, 3, 2)]
    edge["additional_conditions"] = ["flags.region=wallets.region"]
    assert build(QueryPlan.from_question(PAIRS), Catalog(schema, "sqlite")) is None


def test_alternate_scope_and_projected_record_order(facts):
    alt = MATCHES.replace(
        "至少有一个未删除账户、匹配的账户都已删、未匹配",
        "未匹配、至少有一个未删除账户、匹配的账户都已删",
    )
    assert output(facts, alt) == [(7, 1, 3, 1), (8, 1, 2, 1)]
    split = PAIRS.replace("账户和黑名单均未删", "未删黑名单和未删账户")
    assert output(facts, split) == output(facts, PAIRS)
    for expiry in ("不看过期的名单", "未到期的才算", "过期的也不算"):
        question = PAIRS.replace("不考虑有效期", expiry)
        assert build(QueryPlan.from_question(question), Catalog(facts[1], "sqlite")) is None


@pytest.mark.parametrize("async_mode", [True, False])
@pytest.mark.parametrize(
    "mode", ["normal", "hidden", "blocked", "session", "disabled", "trial_failed"]
)
def test_real_generation_and_fallback(facts, async_mode, mode, monkeypatch):
    import asyncio
    from unittest.mock import Mock, AsyncMock
    from types import SimpleNamespace
    from core.chain.sql_chain import SQLGenerationChain
    from core.sql.generator import SQLGenerator

    _, schema = facts
    llm = Mock()
    llm.invoke.return_value = SimpleNamespace(content="INSUFFICIENT_INFO")
    llm.ainvoke = AsyncMock(return_value=llm.invoke.return_value)
    options = {"sql_compile_steps": mode != "disabled", "sql_feedback_retry": False}
    if mode == "blocked":
        options["sql_blocked_tables"] = [t["table_name"] for t in schema["tables"]]
    if mode == "trial_failed":
        monkeypatch.setattr(
            "core.sql.generator.compare_candidate",
            lambda *a, **kwargs: SimpleNamespace(accept=False),
        )
    gen = SQLGenerator(llm, None, SQLGenerationChain(llm), config=options)
    ctx = dict(
        schema_info=schema,
        knowledge_results=[],
        detected_dialect="mysql",
        detected_database_id="demo",
        final_query=DAILY,
    )
    if mode == "hidden":
        ctx["visible_table_names"] = []
    kw = dict(auto_save_history=False, conversation_context="上一问" if mode == "session" else "")
    if async_mode:
        gen._prepare_pipeline_async = AsyncMock(return_value=ctx)
        result = asyncio.run(gen.generate_sql_async(DAILY, **kw))
    else:
        gen._prepare_pipeline = Mock(return_value=ctx)
        result = gen.generate_sql(DAILY, **kw)
    assert llm.ainvoke.call_count + llm.invoke.call_count == int(mode != "normal")
    if mode == "normal":
        assert result["status"] == "success" and result["validation"]["valid"]
        assert result["validation"]["selection"]["selected"] == "compiled"
        assert result["allowed_tables"] and not result["validation"]["lineage"]["fanout"]
    elif mode in ("hidden", "blocked", "session", "trial_failed"):
        assert result.get("status") != "success"


TICKET_GROUPS = "只看提过工单的人，按是否流失分组，输出是否流失、工单合计、人数和人均近30天下单次数。按标记降序。"
TARGET_GROUPS = (
    "两表均未删除，按限制场景和黑名单对象类型统计去重资金账号数。"
    "用户类按用户ID匹配，账户类用资金账号关联，其余类型忽略。"
)


@pytest.fixture
def grouped(facts):
    db, schema = facts
    db.executescript("""
        ALTER TABLE people ADD COLUMN orders_30d INTEGER;
        UPDATE people SET orders_30d=CASE user_id WHEN 'p' THEN 8 WHEN 'q' THEN 3
                                     WHEN 'r' THEN 99 ELSE 2 END;
        INSERT INTO flags VALUES (12,'a1',7,'X','2024-01-01',2,'Kim',0);
    """)
    schema["columns"].append(
        dict(table_name="people", column_name="orders_30d", column_type="INTEGER")
    )
    for c in schema["columns"]:
        if c["column_name"] == "target_type":
            c["column_comment"] = "类型 6-IP 7-用户 8-账户"
        if c["column_name"] == "account_no":
            c["column_comment"] = "资金账号（唯一）"
    return db, schema


@pytest.mark.parametrize("dialect", ["mysql", "sqlite"])
def test_group_ticket_holders_excludes_zero_and_preserves_precision(grouped, dialect):
    assert output(grouped, TICKET_GROUPS, dialect, ordered=True) == [(1, 7, 2, 2.5), (0, 1, 1, 8)]
    alt = (
        "把有客服工单的用户按照流失标记分开，分别算出人数、近30天平均订单数、客服工单总量。"
        "列出流失标记和上述三项，按标记升序，均值不取整。"
    )
    assert output(grouped, alt, dialect, ordered=True) == [(0, 1, 8, 1), (1, 2, 2.5, 7)]


def test_distinct_accounts_counted_within_scene_and_target_role(grouped):
    # 一人多户、同场景重复命中、不同类型下的同值、两端已删记录。
    assert output(grouped, TARGET_GROUPS) == [("X", 7, 3), ("X", 8, 2), ("Y", 7, 3)]
    for c in grouped[1]["columns"]:
        if c["column_name"] == "target_type":
            c["column_comment"] = "类型 6-IP 7-用户 8-银行卡"
    assert output(grouped, TARGET_GROUPS, "mysql") == [("X", 7, 3), ("X", 8, 2), ("Y", 7, 3)]


@pytest.mark.parametrize(
    "question",
    [
        TICKET_GROUPS.replace("提过", "没提过"),
        TICKET_GROUPS.replace("30天", "7天"),
        TICKET_GROUPS.replace("人数", "已流失人数"),
        TICKET_GROUPS + "剔除未下单用户。",
        TICKET_GROUPS + "只要工单不少于两张的用户。",
        TARGET_GROUPS.replace("两表", "账户"),
        TARGET_GROUPS.replace("去重", ""),
        TARGET_GROUPS.replace("用资金账号", "用用户ID"),
        TARGET_GROUPS + "只看未过期记录。",
    ],
)
def test_group_scope_must_be_fully_bound(grouped, question):
    assert not build(QueryPlan.from_question(question), Catalog(grouped[1], "mysql"))


@pytest.mark.parametrize("values", ["", "7-用户 8-IP", "7-用户 8-账户 9-资金账号", "7-用户 7-账户"])
def test_ambiguous_or_unknown_target_roles_are_not_guessed(grouped, values):
    for c in grouped[1]["columns"]:
        if c["column_name"] == "target_type":
            c["column_comment"] = values
    assert not build(QueryPlan.from_question(TARGET_GROUPS), Catalog(grouped[1], "mysql"))
