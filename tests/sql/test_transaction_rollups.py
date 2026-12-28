"""流水分层算子用不同的列名、枚举、输出次序和金额来源验证。"""

from contextlib import closing
import sqlite3

import pytest

from core.chain.query_plan import QueryPlan
from core.sql.candidate_plan import Catalog
from core.sql.transaction_candidates import build
from tests.sql.test_transaction_layers import execute


@pytest.fixture
def ledger():
    active = "逻辑删除：1-已删 6-未删"
    fields = {
        "wallets": {
            "acct": "资金账号（唯一）",
            "owner": "用户ID",
            "entry": "开户渠道",
            "unit": "账户币种",
            "risk": "风险等级",
            "available": "可用余额",
            "removed": active,
        },
        "movements": {
            "ticket": "交易单号（全局唯一）",
            "src": "本方账号",
            "dst": "对方账号",
            "action": "交易类型：8-转账支出 9-转账收入 1-充值 3-提现",
            "state": "交易状态：7-成功 4-失败",
            "ccy": "交易币种",
            "carrier": "支付渠道：网银/现金/柜台",
            "cost": "手续费",
            "principal": "本金",
            "actual": "实际收付金额",
            "ending": "交易后余额",
            "stamp": "创建时间",
            "deleted": active,
        },
    }
    rows = {
        "wallets": [
            (1, 101, "A", "C", 1, 100, 6),
            (2, 101, "A", "C", 2, 50, 6),
            (3, 201, "B", "C", 2, 120, 6),
            (4, 202, "B", "D", 3, 200, 6),
            (5, 203, "B", "C", 3, 110, 1),
            (6, 204, "B", "C", 3, 110, 6),
            (7, 205, "C", "Z", 1, 100, 6),
        ],
        "movements": [
            (2, 1, 3, 8, 7, "C", "cash", 0, 100, 10, 120, "2025-04-01", 6),
            (1, 1, 2, 8, 7, "C", "bank", 2, 100, 10, 80, "2025-04-01", 6),
            (3, 2, 1, 8, 7, "C", "bank", 2, 50, 20, 45, "2025-04-02", 6),
            (4, 1, 3, 8, 7, "D", "cash", 3, 4, 10, 95, "2025-04-03", 6),
            (5, 3, 1, 9, 7, "C", "bank", 4, 8, 40, 105, "2025-04-05", 6),
            (6, 3, 3, 8, 7, "C", "bank", 1, 75, 5, 80, "2025-04-06", 6),
            (7, 2, 5, 8, 7, "C", "bank", 3, 10, 10, 45, "2025-04-07", 6),
            (8, 4, 9, 8, 7, "D", "desk", 5, 30, 30, 10, "2025-04-08", 6),
            (9, 5, 4, 8, 7, "D", "cash", 1, 40, 0, 20, "2025-04-09", 6),
            (10, 1, None, 1, 7, "C", "bank", 2, 100, 10, 65, "2025-05-01", 6),
            (11, 3, None, 3, 7, "C", "desk", 0, 20, 10, 120, "2025-05-02", 6),
            (12, 6, None, 1, 7, "D", "cash", 0, 10, 1, 0, "2025-04-01", 6),
            (13, 7, None, 1, 7, "Z", "desk", 0, 10, 0, 120, "2025-04-01", 6),
            (14, 1, 2, 8, 7, "D", "cash", 5, 200, 100, 90, "2025-03-01", 6),
            (15, 1, 4, 8, 4, "C", "cash", 10, 100, 90, 50, "2025-03-01", 6),
            (16, 1, 4, 8, 7, "C", "cash", 10, 100, 90, 50, "2025-03-02", 1),
            (17, 1, 2, 9, 7, "C", "bank", 10, 200, 15, 100, "2025-04-06", 6),
        ],
    }
    schema = {
        "tables": [dict(table_name=table) for table in fields],
        "columns": [
            dict(
                table_name=table,
                column_name=key,
                column_comment=word,
                column_type="TEXT"
                if key in {"entry", "unit", "ccy", "carrier", "stamp"}
                else "INT",
                is_nullable=key == "dst",
            )
            for table, cols in fields.items()
            for key, word in cols.items()
        ],
    }
    with closing(sqlite3.connect(":memory:")) as db:
        for table, cols in fields.items():
            db.execute(f"CREATE TABLE {table} ({', '.join(cols)})")
            db.executemany(
                f"INSERT INTO {table} VALUES ({','.join('?' for _ in cols)})", rows[table]
            )
        db.execute("PRAGMA query_only=ON")
        yield schema, db


CHANNELS = "查询未删成功流水，只看支付渠道为网银（bank）和柜台（desk）的交易。输出交易单号、实际收付金额和支付渠道。按交易单号降序。"
CAP = "未删成功流水按交易币种分组。每笔手续费封顶2，列出币种、减免费用金额、调整后手续费总额和受影响的交易笔数。"
FLOOR = "未删成功交易，每笔手续费下限为2。按交易币种给出币种、调整后的手续费合计、补收金额和受影响笔数。"
KINDS = (
    "未删成功流水，按交易币种比较转账支出和转账收入。返回币种、转出本金总额、转入本金总额和转入本金减转出本金。"
    "缺少一个方向时按0计。"
)
BALANCES = (
    "按风险等级和账户币种汇总。按本方账号匹配且同币种，成功交易的交易后余额小于当前可用余额。"
    "当前可用余额减去交易后余额为差额。输出等级编码、账户币种、笔数和最高差额。账户和流水都未删。"
)
MONTHLY = (
    "按创建月份和交易币种看成功交易，哪种交易类型的实际金额合计最高？并列全部保留，分母为0的跳过。"
    "输出币种、年月、交易类型、实际金额合计和组内占比。排除已删流水。"
)
CHANGES = (
    "每个本方账号的未删除成功流水，所有币种一起，按创建时间升序，同一时间按交易单号升序。"
    "本笔与上笔的支付渠道不一致算一次更换。输出本方账号、成功笔数和更换次数。"
)
ENDPOINT = (
    "按开户渠道和账户币种统计首笔成功交易，匹配本方账号且同币种。创建时间最早，同刻取交易单号最小。"
    "给出开户渠道、账户币种、账号数、首笔手续费为正的账号数和首笔手续费总额。流水和账户都未删。"
)
CONTACTS = (
    "成功转出交易，双方都能找到资金账户，双向统计往来，排除自转。"
    "输出所有资金账号、用户ID和往来账号去重数，无往来填0。账户和流水都未删除。"
)
OPTIONAL = (
    "逐笔查成功转账支出，用本方账号查汇款人，对方账号查收款人。"
    "汇款人没找到的仍保留并用NULL，收款人找不到的跳过。"
    "只列收款人用户ID、交易单号和汇款人用户ID。账户与流水均未删除。"
)


@pytest.mark.parametrize(
    "question,expected",
    [
        (CAP, [("C", 11, 13, 3), ("D", 7, 7, 3), ("Z", 0, 0, 0)]),
        (FLOOR, [("C", 29, 5, 3), ("D", 17, 3, 2), ("Z", 2, 2, 1)]),
        (KINDS, [("C", 335, 208, -127), ("D", 274, 0, -274)]),
        (
            KINDS.replace("转入本金减转出本金", "转出比转入多的本金"),
            [("C", 335, 208, 127), ("D", 274, 0, 274)],
        ),
        (BALANCES, [(1, "C", 2, 35), (2, "C", 4, 40), (3, "D", 1, 190)]),
        (BALANCES.replace("小于", "大于"), [(1, "C", 1, -20), (1, "Z", 1, -20)]),
        (
            MONTHLY,
            [
                ("D", "2025-03", 8, 100, 1),
                ("C", "2025-04", 8, 55, 0.5),
                ("C", "2025-04", 9, 55, 0.5),
                ("D", "2025-04", 8, 40, 40 / 41),
                ("C", "2025-05", 1, 10, 0.5),
                ("C", "2025-05", 3, 10, 0.5),
            ],
        ),
        (CHANGES, [(1, 6, 3), (2, 2, 0), (3, 3, 1), (4, 1, 0), (5, 1, 0), (6, 1, 0), (7, 1, 0)]),
        (
            ENDPOINT,
            [("A", "C", 2, 2, 4), ("B", "C", 1, 1, 4), ("B", "D", 1, 1, 5), ("C", "Z", 1, 0, 0)],
        ),
        (
            ENDPOINT.replace("首笔", "末笔").replace("最早", "最晚"),
            [("A", "C", 2, 2, 5), ("B", "C", 1, 0, 0), ("B", "D", 1, 1, 5), ("C", "Z", 1, 0, 0)],
        ),
        (CONTACTS, [(1, 101, 2), (2, 101, 1), (3, 201, 1), (4, 202, 0), (6, 204, 0), (7, 205, 0)]),
    ],
)
def test_scope_and_grain(ledger, question, expected):
    assert sorted(execute(ledger, question)) == sorted(expected)


def test_codes_and_value_source(ledger):
    rows = execute(ledger, CHANNELS)
    assert [r[0] for r in rows] == [17, 13, 11, 10, 8, 7, 6, 5, 3, 1]
    assert rows[0] == (17, 15, "bank")


def test_required_counterparty(ledger):
    rows = {ticket: (peer, own) for peer, ticket, own in execute(ledger, OPTIONAL)}
    assert rows[9] == (202, None) and 7 not in rows and 8 not in rows


_UNBOUND = [
    CHANNELS.replace("bank", "bad.code"),
    CHANNELS.replace("desk", "bank"),
    CHANNELS.replace("只看", "排除"),
    CHANNELS.replace("柜台", "未定义渠道"),
    CHANNELS.replace("降序", "降序。再列本方账号"),
    CAP.replace("封顶2", "封顶2万元"),
    CAP.replace("封顶2", "封顶2，其余不足3的按3收"),
    CAP.replace("封顶2", "封顶2%，按本金算"),
    CAP.replace("每笔", "每户"),
    CAP.replace("封顶2", "封顶2，正手续费才统计"),
    CAP + "不计免手续费流水。",
    KINDS.replace("转入本金减转出本金", "转入本金减转出本金的绝对值"),
    KINDS + "只看两个方向均有交易的渠道。",
    KINDS + "不区分交易币种。",
    KINDS + "本金大于100的才纳入。",
    KINDS + "再按账号分组。",
    BALANCES.replace("当前可用余额减去交易后余额", "取差值的绝对值"),
    BALANCES.replace("同币种", "不要求同币种"),
    BALANCES + "同时按用户分组。",
    BALANCES.replace("小于", "小于或等于"),
    BALANCES + "只算风险等级为高的账户。",
    MONTHLY.replace("组内", "全期"),
    MONTHLY.replace("并列全部保留", "并列只保留一项"),
    MONTHLY.replace("创建月份", "更新月份"),
    MONTHLY.replace("为0的跳过", "为0填0"),
    MONTHLY + "分母排除本类型。",
    MONTHLY + "只算手续费高于10的。",
    MONTHLY + "用支出抵消收入。",
    CHANGES + "不含每个账户的第一笔。",
    CHANGES.replace("所有币种一起", "同币种时才算切换"),
    CHANGES.replace("本笔", "第三笔之后本笔"),
    CHANGES.replace("上笔", "下一笔"),
    CHANGES + "第一笔也算一次。",
    CHANGES.replace("同一时间按交易单号升序", "同一时间随机决定"),
    ENDPOINT.replace("同币种", "不区分币种"),
    ENDPOINT.replace("首笔成功交易", "首笔正手续费交易"),
    ENDPOINT + "先取首笔，再比较币种。",
    ENDPOINT + "同时按账户类型统计。",
    ENDPOINT + "无符合条件的账户也要保留。",
    ENDPOINT + "手续费按八折返还。",
    CONTACTS.replace("排除自转", "不排除自转"),
    CONTACTS.replace("排除自转", "包含自转"),
    CONTACTS + "不同币种分别算。",
    CONTACTS + "账户名下用户去重。",
    CONTACTS + "只算作为付款方的记录。",
    CONTACTS + "有往来的才列出。",
    OPTIONAL.replace("收款人找不到的跳过", "收款人找不到的也保留"),
    OPTIONAL.replace("对方账号查收款人", "本方账号查收款人"),
    OPTIONAL + "两端都允许缺失。",
]


@pytest.mark.parametrize("question", _UNBOUND)
def test_ambiguous_or_extra_constraint(ledger, question):
    schema, _ = ledger
    assert build(QueryPlan.from_question(question), Catalog(schema, "mysql")) is None


def test_one_match_shared_across_fee_principal_and_actual(ledger):
    question = ENDPOINT.replace("首笔手续费总额", "首笔本金合计、首笔实际金额均值")
    assert sorted(execute(ledger, question)) == [
        ("A", "C", 2, 2, 150, 15),
        ("B", "C", 1, 1, 8, 40),
        ("B", "D", 1, 1, 30, 30),
        ("C", "Z", 1, 0, 10, 0),
    ]


def test_monthly_preaggregation_preserves_empty_account(ledger):
    question = (
        "每个资金账号按本方账号匹配成功流水，交易币种与账户币种一致。"
        "依据创建时间每月合计本金，输出资金账号、账户币种、活跃月数和最高单月本金合计。"
        "没有交易的账户也要，填0。账户与流水均未删。"
    )
    assert sorted(execute(ledger, question)) == [
        (1, "C", 2, 400),
        (2, "C", 1, 60),
        (3, "C", 2, 83),
        (4, "D", 1, 30),
        (6, "C", 0, 0),
        (7, "Z", 1, 10),
    ]


def test_partitioned_changes_and_increases(ledger):
    split = CHANGES.replace("所有币种一起", "按交易币种").replace(
        "输出本方账号", "输出本方账号、币种"
    )
    changes = execute(ledger, split)
    assert (1, "C", 4, 2) in changes and (1, "D", 2, 0) in changes
    growth = split.replace("本笔与上笔的支付渠道不一致", "本笔实际金额高于上笔实际金额").replace(
        "更换", "上升"
    )
    rows = execute(ledger, growth)
    assert (1, "C", 4, 1) in rows and (1, "D", 2, 0) in rows and (3, "C", 3, 1) in rows


def test_compared_objects_not_tied_to_transfers(ledger):
    question = (
        "未删除的成功交易，分交易币种比较充值和提现。"
        "列出币种、提现本金合计、充值本金合计和充值比提现少的本金。"
    )
    assert sorted(execute(ledger, question)) == [
        ("C", 20, 100, -80),
        ("D", 0, 10, -10),
        ("Z", 0, 10, -10),
    ]


def test_select_all_ties_without_a_ratio(ledger):
    question = MONTHLY.replace("，分母为0的跳过", "").replace("和组内占比", "")
    rows = execute(ledger, question)
    assert ("Z", "2025-04", 1, 0) in rows
    assert ("C", "2025-04", 8, 55) in rows and ("C", "2025-04", 9, 55) in rows


@pytest.mark.parametrize(
    "question,key,edit",
    [
        (CHANNELS, "carrier", dict(column_type="INT")),
        (CHANNELS, "actual", dict(column_type="TEXT")),
        (MONTHLY, "stamp", dict(is_nullable=True)),
        (CHANGES, "ticket", dict(column_comment="交易单号")),
        (CHANGES, "carrier", dict(is_nullable=True)),
        (ENDPOINT, "unit", dict(column_type="INT")),
        (CONTACTS, "dst", dict(column_type="TEXT")),
        (CONTACTS, "acct", dict(column_comment="资金账号")),
        (KINDS, "action", dict(column_comment="交易类型：8-转账支出")),
    ],
)
def test_decline_unprovable_binding(ledger, question, key, edit):
    schema, _ = ledger
    next(c for c in schema["columns"] if c["column_name"] == key).update(edit)
    assert build(QueryPlan.from_question(question), Catalog(schema, "mysql")) is None
