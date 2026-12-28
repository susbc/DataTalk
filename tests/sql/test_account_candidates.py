"""在独立字段、枚举及业务数据上执行账户候选，并检查语义边界和失败回退。"""

from contextlib import closing
import sqlite3

import pytest
from sqlglot import parse_one

from core.chain.query_plan import QueryPlan
from core.sql.account_candidates import build
from core.sql.candidate_plan import Catalog
from core.sql.column_binding import validate_column_bindings

RATIO = "按开户渠道统计未删除、正常人民币账户，列出可用余额合计和高风险账户余额占比，用小数，分母为零时留空。"
BEST = "按开户渠道和每种币种从未删账户中选一个账户，风险等级最高，平手取可用余额最大的，还是相同取账号最小的。输出渠道、币种、资金账号、风险等级。"
PREFIX = "未删账户按币种分别看可用余额，只列总额为正的币种。从高到低逐户累计，同额按账号升序，覆盖至少八成，最后一户达标也要。给出币种、账号、余额、累计余额。"
TOP = "每个限制场景中找出未删除黑名单风险等级最高的记录，并列都保留，输出场景、对象类型、对象ID、风险等级。"
HITS = "黑名单和账户两表都未删除，对象类型7用对象ID关联用户ID，类型8用对象ID关联资金账号。每个录入人的不同账号数，其中可用余额大于0的不同账号数，未匹配的也保留。"
PASS = "按开户渠道计算账户总数、通过数和通过比例。账户和黑名单两边未删，不看到期时间，用户ID未命中对象类型为7的对象ID且资金账号也未命中对象类型为8的对象ID才通过。"
EXCLUDE = "黑名单中对象类型为7的、填了到期时间的及已删除的都筛掉，按录入人列记录数和最高风险等级。"
TICKETS = "用户画像按最近30天下单次数分组，给出工单总量和流失用户的工单占比，无工单不列。"
SCORES = "找提过工单的用户，RFM评分在45到75，含45、不含75。列出用户ID、评分、30天下单次数。下单次数降序，相同按用户ID升序。"
FEW = "找提过工单的用户，最近30天下过三次或更多的不用，列出用户ID、下单次数、工单数，工单数降序，相同按用户ID升序。"
CHURN = "用户画像按事件日期取年月，流失率高于整体的月份，给出月份、人数、流失人数和当月流失率减整体流失率的差值。"

FIELDS = {
    "wallets": {
        "wallet": "资金账号",
        "owner": "平台用户编号",
        "entry": "开户渠道",
        "unit": "账户币种",
        "cash": "可用余额",
        "level_n": "风控等级：2-低，6-中，8-高",
        "state": "账户状态：1-异常，71-正常",
        "removed": "删除标志",
    },
    "flags": {
        "author": "录入风控人员",
        "kind": "对象类型",
        "subject": "拉黑对象ID",
        "severity": "风险等级",
        "usage_code": "限制场景",
        "until_dt": "到期时间",
        "gone": "是否删除",
    },
    "profiles": {
        "person": "用户ID",
        "day_info": "事件日期",
        "orders_n": "最近30天下单次数",
        "requests": "客服工单总数",
        "churned": "流失标记",
        "rating": "RFM评分",
    },
}


@pytest.fixture
def schema():
    strings = {
        "wallet",
        "owner",
        "entry",
        "unit",
        "author",
        "subject",
        "usage_code",
        "until_dt",
        "person",
        "day_info",
    }
    return {
        "tables": [{"table_name": table} for table in FIELDS],
        "columns": [
            dict(
                table_name=table,
                column_name=key,
                column_type="TEXT" if key in strings else "INT",
                column_comment=label,
            )
            for table, cols in FIELDS.items()
            for key, label in cols.items()
        ],
    }


@pytest.fixture
def facts(schema):
    with closing(sqlite3.connect(":memory:")) as db:
        for table in FIELDS:
            cols = [
                c["column_name"] + " " + c["column_type"]
                for c in schema["columns"]
                if c["table_name"] == table
            ]
            db.execute(f"CREATE TABLE {table}({','.join(cols)})")
        db.executescript("""
            INSERT INTO wallets VALUES
              ('A2','iris','Web','CNY',40,2,71,0),
              ('A3','li','Web','CNY',40,8,1,0),
              ('A4','yun','Web','CNY',40,8,71,0),
              ('A5','li','Web','CNY',60,8,71,0),
              ('A1','iris','Web','CNY',60,8,71,0),
              ('A6','li','Store','CNY',0,2,71,0),
              ('A7','x','Store','CNY',0,2,71,0),
              ('A8','m','Store','EUR',100,6,71,0),
              ('A9','q','Web','EUR',100,2,71,0),
              ('B1','iris','Web','CNY',900,8,71,1),
              ('B2','x','App','CNY',100,2,71,0),
              ('B3','ben','App','HKD',0,2,71,0);
            INSERT INTO flags VALUES
              ('alpha',7,'iris',8,'signin',NULL,0),
              ('alpha',7,'iris',4,'transfer','2023-04-01',0),
              ('alpha',8,'A1',4,'signin',NULL,0),
              ('alpha',8,'A6',8,'signin',NULL,0),
              ('beta',7,'A8',8,'signin',NULL,0),
              ('beta',8,'iris',6,'signin',NULL,0),
              ('beta',8,'B1',4,'transfer',NULL,0),
              ('gamma',8,'A5',7,'transfer','2023-04-01',0),
              ('gamma',7,'yun',9,'transfer',NULL,1),
              ('delta',3,'A7',2,'freeze',NULL,0);
            INSERT INTO profiles VALUES
              ('p1','2023-01-21',0,3,1,45),
              ('p2','2023-02-15',1,4,0,75),
              ('p3','2023-02-15',1,2,1,60),
              ('p4','2023-02-16',0,5,0,44),
              ('p5','2023-02-19',2,0,0,59),
              ('p6','2023-03-03',1,0,1,70),
              ('p7','2023-03-13',3,3,0,60);
            PRAGMA query_only=ON;
        """)
        yield db, schema


def output(facts, question, dialect="sqlite", *, ordered=False):
    db, schema = facts
    candidate = build(QueryPlan.from_question(question), Catalog(schema, dialect))
    assert candidate and candidate.stages and candidate.reason
    assert len(parse_one(candidate.sql, read=dialect).selects) == candidate.columns
    assert not validate_column_bindings(candidate.sql, schema, dialect)
    # 数据源方言共用的 SQL 子集，直接执行，避免转译掩盖错误。
    rows = db.execute(candidate.sql).fetchall()
    return rows if ordered else sorted(rows)


@pytest.mark.parametrize("dialect", ["sqlite", "mysql"])
def test_risk_share_denominator_includes_other_levels_and_preserves_zero(facts, dialect):
    assert output(facts, RATIO, dialect) == [("App", 100, 0), ("Store", 0, None), ("Web", 200, 0.8)]
    alt = (
        RATIO.replace("开户渠道", "开户途径")
        .replace("高风险", "低风险")
        .replace("人民币", "CNY")
        .replace("分母为零时留空", "分母是零时留空值")
    )
    assert output(facts, alt, dialect) == [("App", 100, 1), ("Store", 0, None), ("Web", 200, 0.2)]


def test_per_partition_pick_uses_all_tiebreaks(facts):
    expected = [
        ("App", "CNY", "B2", 2),
        ("App", "HKD", "B3", 2),
        ("Store", "CNY", "A6", 2),
        ("Store", "EUR", "A8", 6),
        ("Web", "CNY", "A1", 8),
        ("Web", "EUR", "A9", 2),
    ]
    assert output(facts, BEST) == expected
    synonyms = (
        BEST.replace("风险等级", "风险档次").replace("币种", "币别").replace("未删", "未被删")
    )
    assert output(facts, synonyms) == expected


def test_balance_prefix_respects_group_ties_and_threshold_equality(facts):
    # 人民币总额 340，三户共 220。第四户后 260，八成需要第五户。
    assert output(facts, PREFIX) == [
        ("CNY", "A1", 60, 160),
        ("CNY", "A2", 40, 260),
        ("CNY", "A3", 40, 300),
        ("CNY", "A5", 60, 220),
        ("CNY", "B2", 100, 100),
        ("EUR", "A8", 100, 100),
        ("EUR", "A9", 100, 200),
    ]
    # 欧元合计 200，达到 50% 的首户后应立即停止。
    assert output(facts, PREFIX.replace("八成", "５０％")) == [
        ("CNY", "A1", 60, 160),
        ("CNY", "A5", 60, 220),
        ("CNY", "B2", 100, 100),
        ("EUR", "A8", 100, 100),
    ]


def test_scene_ranking_preserves_all_maxima_in_each_partition(facts):
    expected = [
        ("freeze", 3, "A7", 2),
        ("signin", 7, "A8", 8),
        ("signin", 7, "iris", 8),
        ("signin", 8, "A6", 8),
        ("transfer", 8, "A5", 7),
    ]
    assert output(facts, TOP) == expected
    assert output(facts, TOP.replace("并列都保留", "全部保留并列")) == expected


def test_hit_counts_resolve_role_and_keep_operators_without_hits(facts):
    # alpha 既命中持有人又命中本人账号。beta 的键值只在错误角色或已删除账户中匹配。
    expected = [("alpha", 3, 2), ("beta", 0, 0), ("gamma", 1, 1)]
    assert output(facts, HITS) == expected
    alt = (
        HITS.replace("未匹配", "匹配不成功")
        .replace("用户ID", "用户编号")
        .replace("资金账号", "资金账户号")
    )
    assert output(facts, alt) == expected
    # 切换两种编码的业务含义后，不能继续按固定角色关联。
    swapped = HITS.replace("类型7", "类型9").replace("类型8", "类型7").replace("类型9", "类型8")
    assert output(facts, swapped) == [("alpha", 0, 0), ("beta", 3, 3), ("gamma", 0, 0)]


def test_pass_requires_both_roles_clear_and_no_account_fanout(facts):
    assert output(facts, PASS, "mysql") == [
        ("App", 2, 2, 1),
        ("Store", 3, 2, pytest.approx(2 / 3)),
        ("Web", 6, 3, 0.5),
    ]


def test_exclusions_apply_independently(facts):
    assert output(facts, EXCLUDE) == [("alpha", 2, 8), ("beta", 2, 6), ("delta", 1, 2)]


def test_ticket_share_uses_ticket_counts_not_people(facts):
    assert output(facts, TICKETS) == [(0, 8, 0.375), (1, 6, pytest.approx(1 / 3)), (3, 3, 0)]


def test_profile_intervals_honor_endpoints_and_user_sort(facts):
    assert output(facts, SCORES, ordered=True) == [("p7", 60, 3), ("p3", 60, 1), ("p1", 45, 0)]
    changed = SCORES.replace("45", "44").replace("75", "76").replace("到", "至")
    assert output(facts, changed, ordered=True) == [
        ("p7", 60, 3),
        ("p2", 75, 1),
        ("p3", 60, 1),
        ("p1", 45, 0),
        ("p4", 44, 0),
    ]
    assert output(facts, FEW, ordered=True) == [
        ("p4", 0, 5),
        ("p2", 1, 4),
        ("p1", 0, 3),
        ("p3", 1, 2),
    ]
    assert output(facts, FEW.replace("三次", "1次"), ordered=True) == [("p4", 0, 5), ("p1", 0, 3)]


def test_monthly_churn_gap_uses_all_people_and_retains_sign(facts):
    # 三月流失率 1/2，高于总体 3/7，却低于三个单月率的算术均值。
    assert output(facts, CHURN) == [
        ("2023-01", 1, 1, pytest.approx(1 - 3 / 7)),
        ("2023-03", 2, 1, pytest.approx(0.5 - 3 / 7)),
    ]
    assert output(facts, CHURN.replace("高于", "低于")) == [
        ("2023-02", 4, 1, pytest.approx(0.25 - 3 / 7))
    ]


@pytest.mark.parametrize(
    "question",
    [
        RATIO.replace("高风险", "非高风险"),
        RATIO.replace("高风险", "中风险和高风险"),
        RATIO + "另列分子金额",
        RATIO + "小数保留2位",
        RATIO.replace("正常", "冻结"),
        RATIO.replace("开户渠道", "交易渠道"),
        BEST.replace("未删", "全部"),
        BEST + "保留并列",
        PREFIX.replace("至少", "不能超过"),
        PREFIX + "改为90%",
        PREFIX + "不含达标户",
        TOP + "只取一条",
        TOP.replace("并列都保留", ""),
        HITS.replace("类型8", "类型7"),
        HITS.replace("未匹配的也保留", "只统计匹配的"),
        PASS.replace("且资金账号", "或资金账号"),
        PASS.replace("不看到期时间", "只看仍生效"),
        EXCLUDE.replace("填了", "未填"),
        TICKETS.replace("流失用户", "未流失用户"),
        FEW.replace("用户ID升序", "用户ID降序"),
        FEW.replace("提过工单", "至少两张工单"),
        SCORES.replace("不含75", "含75"),
        SCORES + "至少10张工单。",
        CHURN.replace("高于", "不高于"),
        CHURN + "取差值绝对值",
        CHURN.replace("事件日期", "注册时间"),
    ],
)
def test_ambiguous_or_extra_constraints_are_not_silently_dropped(schema, question):
    assert build(QueryPlan.from_question(question), Catalog(schema, "sqlite")) is None


def test_unbound_dialect_and_ambiguous_field(schema):
    assert build(QueryPlan.from_question(BEST), Catalog(schema, "hive")) is None
    duplicate = next(c for c in schema["columns"] if c["column_name"] == "wallet")
    schema["columns"].append(dict(duplicate, column_name="second_wallet"))
    with pytest.raises(ValueError):
        Catalog(schema, "sqlite").table("account_no", "balance")


@pytest.mark.parametrize(
    "bad", ["风控等级：1-高，2-高", "风控等级：1-中，1-高", "风控等级：1-低，2-中"]
)
def test_incomplete_or_duplicate_enum_labels(schema, bad):
    field = next(c for c in schema["columns"] if c["column_name"] == "level_n")
    field["column_comment"] = bad
    with pytest.raises(ValueError):
        build(QueryPlan.from_question(RATIO), Catalog(schema, "mysql"))


@pytest.mark.parametrize("kind", ["database_id", "schema_name", "table_id"])
def test_catalog_rejects_cross_source_key_joins(schema, kind):
    for row in schema["tables"]:
        name = row["table_name"]
        row[kind] = f"table:{name}_db.{name}" if kind == "table_id" else name + "_db"
    with pytest.raises(ValueError):
        build(QueryPlan.from_question(HITS), Catalog(schema, "sqlite"))


@pytest.mark.parametrize(
    "field",
    [
        {"column_name": "workspace_id"},
        {"type_discriminator": True, "column_name": "kind_code"},
        {"column_name": "wallet.unknown", "column_comment": "资金账号"},
    ],
)
def test_catalog_refuses_unknown_scope_or_invalid_name(schema, field):
    if "column_comment" in field:
        schema["columns"] = [c for c in schema["columns"] if c["column_name"] != "wallet"]
    schema["columns"].append(dict(table_name="wallets", **field))
    with pytest.raises(ValueError):
        Catalog(schema, "sqlite").table("balance", "account_no")


def test_excluded_concepts_resolve_renamed_columns_like_required_keys(schema):
    # 两张表都含用户编号，按注释识别出带资金账号的账户表后仅剩画像表。
    with pytest.raises(ValueError):
        Catalog(schema, "sqlite").table("user_id")
    chosen = Catalog(schema, "sqlite").table("user_id", exclude=("account_no",))
    assert str(chosen) == "profiles" and chosen["user_id"] == "person"
    with pytest.raises(ValueError):
        Catalog(schema, "sqlite").table("balance", exclude=("account_no",))


def test_catalog_resolves_layer_before_declaring_ambiguity(schema):
    for table in schema["tables"]:
        layer = "ods" if table["table_name"] == "wallets" else "ads"
        table["table_id"] = f"table:{layer}.{table['table_name']}"
    chosen = Catalog(schema, "hive").table("user_id", layer="ods")
    assert str(chosen) == "wallets" and chosen["user_id"] == "owner"
    with pytest.raises(ValueError):
        Catalog(schema, "hive").table("balance", layer="ads")


def test_query_plan_separates_projection_qualification_and_row_scope():
    question = "排除已删除账户。按开户途径分组，总额为正才纳入，返回渠道、余额合计、占比。"
    plan = QueryPlan.from_question(question)
    assert plan.question == question
    assert "按开户渠道分组" in plan.dimensions
    assert "排除已删除账户" in plan.filters
    assert "总额为正才纳入" in plan.qualifications
    assert "总额为正才纳入" not in plan.filters
    assert plan.projections == ("渠道", "余额合计", "占比")
    assert plan.ratio and "合计" in plan.measures


def test_guidance_distinguishes_roles_and_left_join_scope():
    plan = QueryPlan.from_question("汇出方、入款方与本方账号、对端账号在转账收入和支出时如何对应？")
    assert {"付款", "收款", "本方", "对方"} <= set(plan.roles)
    assert any("收入" in note and "支出" in note for note in plan.guidance())
    hits = QueryPlan.from_question(HITS)
    assert hits.keep_empty and "录入人" in hits.roles
    assert any("ON" in note for note in hits.guidance())


def test_guidance_respects_calendar_semantics_and_uses_fixed_instructions():
    previous = "找账户可用余额比上次下降的日期。"
    assert any("LAG" in note for note in QueryPlan.from_question(previous).guidance())
    assert not QueryPlan.from_question(previous.replace("上次", "上一自然日")).guidance()
    assert not QueryPlan.from_question("已有SQL示例，" + PREFIX).guidance()
    notes = QueryPlan.from_question(PREFIX + "汇总编号ABC8274。").guidance()
    assert notes and all("ABC8274" not in note for note in notes)


def test_query_plan_records_ties_and_excludes_current_event():
    assert any(
        w.operation == "rank" and w.ties == "all" for w in QueryPlan.from_question(TOP).windows
    )
    dense = QueryPlan.from_question("按每个渠道排名，同分并列且不跳号。")
    assert any(w.ties == "dense" for w in dense.windows)
    run = QueryPlan.from_question("逐笔列出本笔之前的累计金额，不含本笔。")
    assert any(w.operation == "running" and w.previous_only for w in run.windows)
