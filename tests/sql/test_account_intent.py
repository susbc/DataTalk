"""使用独立的合成数据检查结果粒度、表达式方向、条件归属和缺失值。"""

from contextlib import closing
import sqlite3

import pytest

from core.chain.query_plan import QueryPlan
from core.sql import account_intent, account_steps
from core.sql.candidate_plan import Catalog
from core.sql.column_binding import validate_column_bindings
from core.sql.relation_proof import trace

RATE = "近三十天订单数为正，工单量不低于下单量的3倍。输出用户ID和每单平均工单量。按工单量降序，并列按用户ID降序。"
WEIGHT = "按流失状态分组，RFM评分以近30天下单次数为权重，分母等于0时返回NULL。返回加权均分、流失状态和普通平均分。"
ENDS = "以事件日期按月统计，同日用户ID降序。输出月份、末位用户ID、首位用户ID、首位减末位的近30天订单数。"
HISTORY = "按流失标志分组，按事件日期逐月，排除每组首月。输出月份、流失标志、本月人均工单数、之前最低月均值、本月减去低点的差值。"
RANGE = "未删黑名单在2024-02-28到2024-02-29到期，含首尾。按到期时间降序，时间相同按主键降序。输出对象ID、名单主键和到期时间。"
PEERS = "未删账户按同一币种账户统计风险等级更高且可用余额更高，两项均严格大于本户。返回币种、账号、可用余额合计和账户数量。无匹配时后两项均填零。"
COMMON = "黑名单和账户均未删，过期也算。"
RECORD = (
    COMMON
    + "每条类型7的对象ID关联持有人用户ID，输出主键、对象ID、最大风险等级和账户数。无匹配账户后两项分别填NULL和0。"
)
REVIEW = (
    COMMON
    + "用户类(类型7)按对象ID匹配户主用户ID，账号类(类型8)按对象ID匹配账号。按录入人和账号去重，每人每种币种取可用余额最低的账户，并列选账号最大。只列匹配账户。输出账号、录入人、币种、可用余额和账户数。"
)
MEMBER = (
    COMMON
    + "类型7的对象ID关联户主用户ID。上榜和未上榜两组，每组每种币种取冻结余额最大的一户，再比可用余额，仍并列就取账号小的。给出币种、是否命中名单(1命中、0未命中)、冻结余额、账号。"
)
EARLIEST = "每个限制场景抽最早三条未删黑名单，只有两条就取两条。按创建时间判断新旧，同时创建取主键小的。逐条附上场景、录入人、对象类型、对象ID、创建时间，还有场景抽样前总数。"


@pytest.fixture
def sample():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
        CREATE TABLE p(user_id INTEGER PRIMARY KEY,event_date TEXT,orders_30d INT,
                       support_tickets INT,rfm_score INT,is_churned INT);
        INSERT INTO p VALUES
          (21,'2023-01-08 17:00',2,7,4,0),(22,'2023-01-08 09:00',3,9,8,0),
          (23,'2023-02-08',0,10,3,0),(24,'2023-03-09',2,9,6,0),
          (25,'2023-01-04',0,0,1,1),(26,'2023-03-21',0,2,9,1);
        CREATE TABLE w(account_no TEXT PRIMARY KEY,user_id TEXT,currency_code TEXT,balance INT,
                       frozen_balance INT,risk_level INT,is_deleted INT);
        INSERT INTO w VALUES
          ('x1','p','USD',10,2,1,0),('x2','p','USD',20,5,3,0),('x3','q','USD',20,5,2,0),
          ('x4','q','USD',40,7,4,1),('x5','p','EUR',30,9,4,0),('x6','q','USD',20,6,1,0),
          ('x7','r','USD',10,6,3,0);
        CREATE TABLE f(id INTEGER PRIMARY KEY,target_id TEXT,target_type INT,create_operator TEXT,
                       expire_time TEXT,block_scene TEXT,create_time TEXT,is_deleted INT);
        INSERT INTO f VALUES
          (1,'p',7,'A','2024-02-29 23:59:59.999','S','2023-04-05',0),
          (2,'p',7,'A',NULL,'S','2023-04-04',0),
          (3,'x2',8,'A','2024-03-01','S','2023-04-04',0),
          (4,'none',7,'B','2024-02-28','S','2023-04-04',0),
          (5,'q',7,'A','2024-02-28','S','2023-04-01',1),
          (6,'x3',8,'A','2024-02-28','S','2023-04-04',0),
          (7,'x7',8,'B','2024-01-04','T','2023-04-02',0);
        """)
        schema = {
            "tables": [dict(table_name=t) for t in "pwf"],
            "columns": [
                dict(
                    table_name=t,
                    column_name=name,
                    column_type=kind,
                    is_primary_key=bool(pk),
                    is_nullable=name == "expire_time",
                )
                for t in "pwf"
                for _, name, kind, _, _, pk in db.execute(f"PRAGMA table_info({t})")
            ],
        }
        yield db, schema


def candidate(question, schema, dialect="sqlite"):
    plan = QueryPlan.from_question(question)
    return account_intent.build(plan, Catalog(schema, dialect)) or account_steps.build(
        plan, Catalog(schema, dialect)
    )


def rows(sample, question, ordered=False):
    db, schema = sample
    for dialect in ("sqlite", "mysql"):
        c = candidate(question, schema, dialect)
        assert c and c.stages and not validate_column_bindings(c.sql, schema, dialect)
        proof = trace(c.sql, schema, dialect)
        assert proof and not proof.unsafe and len(proof.columns) == c.columns
    result = db.execute(c.sql).fetchall()
    return result if ordered else sorted(result, key=lambda row: (row[0] is not None, row))


def test_positive_denominator_and_strict_multiple(sample):
    assert rows(sample, RATE, True) == [(24, 4.5), (22, 3), (21, 3.5)]
    assert rows(sample, RATE.replace("不低于", "超过"), True) == [(24, 4.5), (21, 3.5)]
    assert rows(sample, RATE.replace("3倍", "四倍")) == [(24, 4.5)]


def test_weighted_sum_includes_zero_order_users_in_ordinary_average(sample):
    assert rows(sample, WEIGHT) == [(None, 1, 5), (pytest.approx(44 / 7), 0, 5.25)]


def test_calendar_direction_and_prior_periods(sample):
    gap = ENDS.replace("末位用户ID、首位用户ID、", "")
    assert rows(sample, gap.replace("近30天订单数", "工单量")) == [
        ("2023-01", -7),
        ("2023-02", 0),
        ("2023-03", 7),
    ]
    assert rows(sample, gap.replace("近30天订单数", "RFM评分")) == [
        ("2023-01", -3),
        ("2023-02", 0),
        ("2023-03", -3),
    ]
    assert rows(sample, ENDS) == [
        ("2023-01", 21, 25, -2),
        ("2023-02", 23, 23, 0),
        ("2023-03", 26, 24, 2),
    ]
    assert rows(sample, ENDS.replace("降序", "升序").replace("首位减末位", "末位减首位"))[0] == (
        "2023-01",
        22,
        25,
        3,
    )
    assert rows(sample, HISTORY) == [
        ("2023-02", 0, 10, 8, 2),
        ("2023-03", 0, 9, 8, 1),
        ("2023-03", 1, 2, 0, 2),
    ]
    assert rows(sample, HISTORY.replace("低", "高"))[1] == ("2023-03", 0, 9, 10, -1)


def test_leap_day_cutoff_and_id_tie_break(sample):
    assert rows(sample, RANGE, True) == [
        ("p", 1, "2024-02-29 23:59:59.999"),
        ("x3", 6, "2024-02-28"),
        ("none", 4, "2024-02-28"),
    ]


def test_preaggregation_preserves_unmatched_and_repeated_entries(sample):
    assert rows(sample, RECORD.replace("最大风险", "最低风险"))[0] == (1, "p", 1, 3)
    lower = PEERS.replace("更高", "更低").replace("大于", "小于").replace("币种、", "")
    assert rows(sample, lower)[1:3] == [("x2", 10, 1), ("x3", 10, 1)]
    assert rows(sample, RECORD) == [(1, "p", 4, 3), (2, "p", 4, 3), (4, "none", None, 0)]
    assert rows(sample, RECORD.replace("类型7", "类型8")) == [
        (3, "x2", None, 0),
        (6, "x3", None, 0),
        (7, "x7", None, 0),
    ]
    assert rows(sample, PEERS) == [
        ("EUR", "x5", 0, 0),
        ("USD", "x1", 40, 2),
        *[("USD", k, 0, 0) for k in ("x2", "x3", "x6", "x7")],
    ]


def test_deduplicate_account_before_ranking_and_counting(sample):
    assert rows(sample, REVIEW) == [
        ("x1", "A", "USD", 10, 3),
        ("x5", "A", "EUR", 30, 1),
        ("x7", "B", "USD", 10, 1),
    ]
    assert rows(sample, REVIEW.replace("最低", "最高"))[0] == ("x3", "A", "USD", 20, 3)
    assert rows(sample, MEMBER) == [("EUR", 1, 9, "x5"), ("USD", 0, 6, "x6"), ("USD", 1, 5, "x2")]
    assert [(r[3], r[-1]) for r in rows(sample, EARLIEST)] == [
        ("p", 5),
        ("x2", 5),
        ("none", 5),
        ("x7", 1),
    ]


@pytest.mark.parametrize(
    "question", [RATE, WEIGHT, ENDS, HISTORY, RANGE, PEERS, RECORD, REVIEW, MEMBER, EARLIEST]
)
@pytest.mark.parametrize("extra", ["只算已删除的。", "还需按渠道分组。", "另外给出交易金额。"])
def test_unbound_constraint(sample, question, extra):
    assert candidate(question + extra, sample[1]) is None


@pytest.mark.parametrize(
    "query",
    [
        RATE.replace("三十", "七"),
        RATE.replace("不低于", "低于"),
        RATE.replace("为正", "非负"),
        WEIGHT.replace("次数", "金额"),
        WEIGHT.replace("NULL", "0"),
        WEIGHT.replace("普通", "非零"),
        ENDS.replace("同日", "同月"),
        ENDS.replace("首位减末位", "首位与末位"),
        HISTORY.replace("每组首月", "每组末月"),
        HISTORY.replace("低点", "高点"),
        RANGE.replace("2024-02-29", "2023-02-29"),
        RANGE.replace("含首尾", "不含首尾"),
        RANGE.replace("到期时间降序", "创建时间降序"),
        RANGE.replace("未删", "已删"),
        PEERS.replace("更高", "不低"),
        PEERS.replace("大于", "低于"),
        PEERS.replace("均严格", "不必严格"),
        PEERS.replace("可用余额合计", "冻结余额合计"),
        PEERS.replace("后两项", "前两项"),
        RECORD.replace("NULL和0", "0和NULL"),
        RECORD.replace("每条", "每人"),
        REVIEW.replace("类型7", "类型8"),
        REVIEW.replace("账号类", "用户类"),
        REVIEW.replace("录入人和账号去重", "录入人和用户ID去重"),
        MEMBER.replace("再比可用余额", "再比可用余额低的"),
        EARLIEST.replace("取两条", "取一条"),
        EARLIEST.replace("抽样前", "抽样后"),
    ],
)
def test_incompatible_scope_or_projection(sample, query):
    assert candidate(query, sample[1]) is None


@pytest.mark.parametrize(
    "query,column,updates",
    [
        (ENDS, "user_id", dict(is_primary_key=False)),
        (WEIGHT, "orders_30d", dict(is_nullable=True)),
        (RANGE, "expire_time", dict(column_type="INT")),
        (PEERS, "account_no", dict(is_primary_key=False)),
        (RECORD, "target_id", dict(column_type="INT")),
        (REVIEW, "balance", dict(column_type="TEXT")),
    ],
)
def test_must_have_compatible_keys_and_measure_types(sample, query, column, updates):
    for item in sample[1]["columns"]:
        if item["column_name"] == column:
            item.update(updates)
    assert candidate(query, sample[1]) is None


def test_explicit_kind_requires_consistent_enum_but_identifier_alone_is_not_a_kind(sample):
    field = next(c for c in sample[1]["columns"] if c["column_name"] == "target_type")
    field["column_comment"] = "类型：7-用户 8-账号 9-IP"
    assert candidate(REVIEW, sample[1])
    assert candidate(REVIEW.replace("类型7", "类型9"), sample[1]) is None
    assert candidate(REVIEW.replace("类型8", "类型9"), sample[1]) is None
    assert candidate(RECORD.replace("类型7", "类型9"), sample[1])
    assert (
        candidate(RECORD.replace("类型7", "类型9").replace("黑名单", "用户黑名单"), sample[1])
        is None
    )
