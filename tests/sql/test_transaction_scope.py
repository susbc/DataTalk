"""组合不同指标来源、相反的减数与不同主体，比较执行结果并验证拒绝边界。"""

from contextlib import closing
import sqlite3

import pytest

from core.chain.query_plan import QueryPlan
from core.sql.candidate_plan import Catalog
from core.sql.transaction_candidates import build
from tests.sql import test_transaction_rollups as rollups
from tests.sql.test_transaction_layers import execute

ledger = rollups.ledger

FUNDS = (
    "查询使用过现金（cash）的资金账户在该渠道的成功交易。按本方账号关联账户，按交易币种和开户渠道分组，"
    "只保留有成功流水的组。给出交易币种、开户渠道、这些成功交易的实际收付金额总额和不同本方账号数。"
    "流水与账户均未删除。"
)
SHARES = (
    "按交易币种与本方账号给出上述两个维度、所有成功流水的手续费总额和充值手续费占该总额的比例。"
    "没有充值的也统计，比例填0。仅保留手续费总额高于0的组合。排除已删除的流水。"
)
STATE = "所有未删交易按交易币种，返回币种、手续费合计、成功手续费合计和失败手续费占比。"
ENDS = (
    "同一本方账号的成功流水按交易币种分开，按创建时间升序，同刻按交易单号升序。"
    "至少成功过三次的组，列出币种、本方账号、末笔交易后余额、首笔交易后余额和首笔余额减末笔余额的结果。"
    "删除的流水不计。"
)
ACTOR = (
    "按收款账号和交易币种，哪位付款人转出的本金合计最高？转账支出成功的交易，"
    "本方找付款账户，对方找收款账户，双方都能查到。按付款人合并多个账号，"
    "并列都保留。输出收款账号、交易币种、付款人用户ID、本金合计和转入笔数。账户和流水都未删除。"
)
CHANGES = (
    "统计本方账号的相邻两笔成功交易使用不同支付渠道的次数。币种合在一起，"
    "按创建时间先后，时间相同按交易单号升序。列出本方账号、渠道更换次数和成功笔数。"
    "已删除流水除外。"
)
CONTACTS = (
    "成功的转账支出，双方都能关联到资金账户，双方互为联系人，转给自己不算。"
    "不论次数和币种，重复联系人只计一次。每个账号都列资金账号、用户ID和联系人数量，"
    "无联系人写0。流水和账户都未删除。"
)


@pytest.mark.parametrize(
    "question,expected",
    [
        (FUNDS, [("C", "A", 10, 1), ("D", "A", 110, 1), ("D", "B", 1, 1)]),
        (
            SHARES,
            [
                ("C", 1, 14, 2 / 14),
                ("C", 2, 5, 0),
                ("C", 3, 5, 0),
                ("D", 1, 8, 0),
                ("D", 4, 5, 0),
                ("D", 5, 1, 0),
            ],
        ),
        (STATE, [("C", 34, 24, 10 / 34), ("D", 14, 14, 0), ("Z", 0, 0, None)]),
        (ENDS, [("C", 1, 65, 80, 15), ("C", 3, 120, 105, -15)]),
        (
            ENDS.replace("交易后余额", "本金").replace("余额", "本金").replace("三次", "2次"),
            [
                ("C", 1, 100, 100, 0),
                ("C", 2, 10, 50, 40),
                ("C", 3, 20, 8, -12),
                ("D", 1, 4, 200, 196),
            ],
        ),
        (CHANGES, [(1, 3, 6), (2, 0, 2), (3, 1, 3), (4, 0, 1), (5, 0, 1), (6, 0, 1), (7, 0, 1)]),
        (CONTACTS, [(1, 101, 2), (2, 101, 1), (3, 201, 1), (4, 202, 0), (6, 204, 0), (7, 205, 0)]),
        (
            "按交易币种统计未删成功流水，输出币种、手续费合计、充值手续费占比和提现本金占比。",
            [("C", 24, 2 / 24, 20 / 663), ("D", 14, 0, 0), ("Z", 0, None, 0)],
        ),
        (
            "成功交易按交易币种，列出交易币种、实际金额总和和充值实际金额占这个总和的比重。只列实际金额总和超过0的组，排除已删流水。",
            [("C", 130, 10 / 130), ("D", 141, 1 / 141)],
        ),
        (
            rollups.KINDS.replace("转入本金减转出本金", "支出本金减收入本金的结果"),
            [("C", 335, 208, 127), ("D", 274, 0, 274)],
        ),
    ],
)
def test_composed_results(ledger, question, expected):
    assert sorted(execute(ledger, question)) == sorted(expected)


def test_partition_by_account_but_rank_by_owner(ledger):
    schema, db = ledger
    with closing(sqlite3.connect(":memory:")) as expanded:
        expanded.executescript("\n".join(db.iterdump()))
        # 同一付款人分属两个资金账号。与另一付款人同额，且二人转账笔数不同。
        expanded.executescript("""
            INSERT INTO movements VALUES
              (18,2,3,8,7,'C','bank',0,60,60,95,'2025-03-01',6),
              (19,3,3,8,7,'C','bank',0,80,60,95,'2025-03-02',6),
              (20,3,3,8,7,'C','bank',0,5,60,95,'2025-03-03',6);
            PRAGMA query_only=ON;
        """)
        rows = execute((schema, expanded), ACTOR)
        assert sorted(rows) == [
            (1, "C", 101, 50, 1),
            (2, "C", 101, 100, 1),
            (2, "D", 101, 200, 1),
            (3, "C", 101, 160, 2),
            (3, "C", 201, 160, 3),
            (3, "D", 101, 4, 1),
        ]


def test_switch_actor_and_partition(ledger):
    question = (
        ACTOR.replace("收款账号", "付款账号")
        .replace("付款人", "收款人")
        .replace("转入笔数", "成功转账笔数")
        .replace("转出的", "收到的")
    )
    rows = execute(ledger, question)
    assert (1, "C", 101, 100, 1) in rows and (1, "C", 201, 100, 1) in rows


_UNSUPPORTED = [
    FUNDS.replace("在该渠道", "在所有渠道"),
    FUNDS.replace("现金（cash）", "柜台（desk）和现金"),
    FUNDS.replace("该渠道", "其他渠道"),
    FUNDS.replace("交易币种", "账户币种"),
    FUNDS.replace("本方账号", "对方账号"),
    FUNDS.replace("只保留有成功流水的组", "没有成功流水的账户也计入"),
    FUNDS.replace("不同本方账号数", "不同持有人数"),
    FUNDS + "忽略现金的交易。",
    FUNDS + "开户渠道等于线下柜台。",
    FUNDS + "仅看手续费为正的交易。",
    SHARES.replace("两个维度", "三个维度"),
    SHARES.replace("手续费总额和充值", "本金总额和充值"),
    SHARES.replace("该总额", "总本金"),
    SHARES.replace("没有充值的也统计", "只保留充值过的"),
    SHARES.replace("手续费总额高于0", "充值手续费总额高于0"),
    SHARES.replace("手续费总额高于0", "手续费总额高于一百"),
    SHARES.replace("充值手续费", "提现手续费"),
    SHARES + "分母改为仅含提现。",
    SHARES + "统计期为上个月。",
    SHARES + "同时列出首笔手续费。",
    SHARES + "不要求成功。",
    STATE + "只对从没成功过的账号进行统计。",
    STATE + "失败手续费的分母是不成功的手续费。",
    ENDS.replace("同刻按交易单号升序", "同刻任意"),
    ENDS.replace("创建时间升序", "更新时间升序"),
    ENDS.replace("按交易币种分开", "交易币种合并"),
    ENDS.replace("三次", "三次且不超过五次"),
    ENDS.replace("至少成功过三次", "有过成功和失败"),
    ENDS.replace("首笔余额减末笔余额", "余额变化绝对值"),
    ENDS + "先排除手续费为零的记录。",
    ENDS + "只看最高余额超过100的账号。",
    ENDS + "按月分开比较。",
    ENDS + "交易后余额为负的流水不计。",
    ACTOR.replace("转账支出成功", "转账收入成功"),
    ACTOR.replace("本方找付款账户", "本方找收款账户"),
    ACTOR.replace("双方都能查到", "只用匹配到收款人"),
    ACTOR.replace("并列都保留", "并列取最小账号"),
    ACTOR.replace("本金合计最高", "成功笔数最高"),
    ACTOR + "只看本方和对方币种相同的记录。",
    ACTOR + "排除同一持有人之间的转账。",
    ACTOR + "还要包含转账收入。",
    ACTOR + "每个付款账号各算一份。",
    ACTOR + "遇到并列仅取一名。",
    CHANGES.replace("相邻两笔", "间隔三笔"),
    CHANGES + "不同币种之间不算切换。",
    CHANGES + "每月重新计数。",
    CHANGES + "将第一笔计为一次。",
    CONTACTS.replace("转给自己不算", "转给自己也要计数"),
    CONTACTS + "只计不同用户之间的往来。",
    CONTACTS + "同时返回累计次数。",
    CONTACTS + "只看同币种。",
    CONTACTS + "账户之间至少成功转账三次才算联系人。",
]


@pytest.mark.parametrize("question", _UNSUPPORTED)
def test_unbound_filter_or_ambiguous_source(ledger, question):
    schema, _ = ledger
    assert build(QueryPlan.from_question(question), Catalog(schema, "mysql")) is None


@pytest.mark.parametrize(
    "question,key,change",
    [
        (SHARES, "action", dict(column_comment="交易类型")),
        (FUNDS, "entry", dict(column_comment="来源")),
        (FUNDS, "actual", dict(column_comment="交易原价")),
        (FUNDS, "acct", dict(column_type="TEXT")),
        (ENDS, "ticket", dict(column_comment="交易单号")),
        (ENDS, "stamp", dict(is_nullable=True)),
        (ACTOR, "dst", dict(column_type="TEXT")),
        (ACTOR, "owner", dict(column_comment="客户姓名")),
    ],
)
def test_missing_metric_or_unsafe_relation(ledger, question, key, change):
    schema, _ = ledger
    next(c for c in schema["columns"] if c["column_name"] == key).update(change)
    assert build(QueryPlan.from_question(question), Catalog(schema, "mysql")) is None


def test_sequence_qualification_is_not_a_transition_filter(ledger):
    rows = execute(ledger, CHANGES + "只看至少成功过三次的账号。")
    assert sorted(rows) == [(1, 3, 6), (3, 1, 3)]


def test_successful_subset_keeps_successful_non_transfers(ledger):
    question = (
        "按交易币种统计未删的成功流水，列出币种、手续费总额和转账支出手续费占比。"
        "只列手续费总额大于0的组。"
    )
    assert sorted(execute(ledger, question)) == [("C", 24, 8 / 24), ("D", 14, 1)]


@pytest.mark.parametrize(
    "rule,last", [("填0", [("Z", 0, 0)]), ("留空", [("Z", 0, None)]), ("跳过", [])]
)
def test_explicit_zero_denominator(ledger, rule, last):
    text = (
        "按交易币种统计成功的未删流水，输出币种、实际金额合计和充值实际金额占比。分母为0时"
        + rule
        + "。"
    )
    assert sorted(execute(ledger, text)) == [("C", 130, 10 / 130), ("D", 141, 1 / 141), *last]


def test_mixed_denominator_requires_explicit_target(ledger):
    text = "未删成功交易按交易币种统计，输出币种、提现本金占比和充值手续费占比。分母为0时填0。"
    assert build(QueryPlan.from_question(text), Catalog(ledger[0], "mysql")) is None
