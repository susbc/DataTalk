"""交易统计分层的结果、投影顺序和适用边界。使用与业务库不同的表、字段和枚举。"""

from contextlib import closing
import sqlite3

import pytest

from core.chain.query_plan import QueryPlan
from core.sql.candidate_plan import Catalog
from core.sql.column_binding import validate_column_bindings
from core.sql.transaction_candidates import build
from core.sql.validator import is_safe_read_query, validate_query_scope


BALANCE = (
    "列出交易单号、本方账号、交易币种和交易后余额。只看交易后账户余额不足一百的成功流水。"
    "按币种升序，余额从小到大，最后按交易单号升序。忽略已删除的记录。"
)
ORDINAL = (
    "本方账号的成功流水，按创建时间取自然日，同刻按交易单号升序，所有币种合并。"
    "返回本方账号、平台交易单号、当天序号和当天后续成功笔数。排除已删除的流水。"
)
DIVERSE = (
    "按开户渠道和账户币种看本方成功交易，交易币种不限，没交易的账户也统计。"
    "给出开户渠道、账户币种、全部账户数、至少两种不同交易类型的账户数和这些账户的可用余额合计。"
    "账户和流水都未删除。"
)
FEES = (
    "本方账户至少有一次成功流水且每笔手续费均大于0，所有交易类型和所有币种一起算。"
    "列出资金账号、用户ID、成功笔数和不同支付渠道数。账户和流水中的已删记录都排除。"
)
UNIQUE = (
    "找所有成功流水只用一个支付渠道的交易类型，不区分交易币种。"
    "列出支付渠道、交易类型、成功笔数和本方账号去重数。排除已删除流水。"
)
TOP = (
    "按支付渠道和交易币种，找累计本金最高的付款人，并列都保留。"
    "成功转账支出用本方账号找付款人，对方账号找收款人，两端都能匹配账户。"
    "列出支付渠道、币种、付款人用户ID、累计本金和不同收款人数。账户和流水均未删除。"
)
LISTED = (
    "成功转账的支出流水和收入流水都算，对方资金账号对照类型为7的黑名单对象ID，到期与否都算。"
    "按交易币种统计全部成功转账笔数、命中笔数和命中本金总和，未命中填零。流水和黑名单里的已删项都不计。"
)
USAGE = (
    "成功转账支出，本方账号查付款人，对方账号查收款人，两边都能找到账户。每一笔列出交易单号、"
    "付款人用户ID、收款人用户ID和收款账号在整个统计期作为本方的成功流水数。"
    "所有币种、交易类型合并，没有就记0。账户和交易全程排除已删记录。"
)
EXTREME = (
    "单笔交易本金最低的成功流水有多少笔？分别按支付渠道和交易币种，"
    "给出渠道、币种、最低本金和达到最低值的笔数。已删除流水除外。"
)
MODE = (
    "每个账户的成功交易里最常出现的交易类型，按本方账号匹配，所有币种合并。"
    "给出资金账号、开户渠道、最常用的类型编码和这个类型的成功笔数。次数相同取编码最小。账户和流水均未删除。"
)
MAPPED = (
    "成功转账支出和转账收入逐笔核对，支出时本方是付款方，收入时本方是收款方。"
    "两端账户都能查到，返回交易单号、付款方资金账号、收款方资金账号，以及双方开户渠道是否相同的标记"
    "（同为1，不同为0）。流水和账户均排除已删项。"
)


@pytest.fixture
def portfolio():
    flags = "逻辑删除：7-已删 9-未删"
    columns = {
        "wallets": {
            "acct": "资金账号（唯一）",
            "owner": "用户ID",
            "origin": "开户渠道",
            "unit": "账户币种",
            "money": "可用余额",
            "removed": flags,
        },
        "events": {
            "receipt": "交易单号（全局唯一）",
            "src": "本方账号",
            "dst": "对方账号",
            "action": "交易类型：5-转账支出 6-转账收入 8-充值 9-提现",
            "state": "交易状态：8-成功 3-失败",
            "currency": "交易币种",
            "channel": "支付渠道",
            "amount": "本金",
            "cost": "手续费",
            "remaining": "交易后余额",
            "created": "创建时间",
            "deleted": flags,
        },
        "blocked": {
            "obj": "对象ID",
            "obj_type": "对象类型：7-资金账号 4-用户",
            "deadline": "到期时间",
            "flag": flags,
        },
    }
    rows = {
        "wallets": [
            (1, 10, "O", "C", 100, 9),
            (2, 10, "O", "C", 20, 9),
            (3, 20, "O", "C", 101, 9),
            (4, 20, "O", "D", 10, 9),
            (5, 30, "O", "C", 1, 9),
            (6, 40, "X", "U", 10, 9),
            (7, 50, "X", "C", 80, 7),
            (8, 60, "P", "U", 20, 9),
        ],
        "events": [
            (2, 1, 4, 5, 8, "C", "P", 20, 3, 90, "2025-03-01", 9),
            (1, 1, 3, 5, 8, "C", "P", 50, 2, 99, "2025-03-01", 9),
            (3, 1, 3, 8, 8, "U", "Q", 10, 1, 95, "2025-03-01", 9),
            (4, 2, 3, 5, 8, "C", "P", 30, 0, 100, "2025-03-01", 9),
            (5, 3, 1, 6, 8, "C", "P", 70, 0, 70, "2025-03-01", 9),
            (6, 3, 1, 5, 8, "C", "P", 100, 1, 65, "2025-03-01", 9),
            (7, 1, 4, 5, 8, "C", "Q", 50, 1, 30, "2025-03-02", 9),
            (8, 1, None, 4, 3, "U", "Q", 120, 0, 30, "2025-03-01", 9),
            (9, 4, None, 9, 8, "D", "Q", 15, 1, 50, "2025-03-01", 9),
            (10, 5, 7, 5, 8, "C", "P", 120, 1, 40, "2025-03-01", 9),
            (11, 7, 3, 5, 8, "C", "P", 300, 1, 70, "2025-03-01", 9),
            (12, 5, 1, 5, 8, "C", "P", 670, 0, 90, "2025-03-01", 7),
            (13, 8, 3, 5, 8, "C", "P", 12, None, 200, "2025-03-01", 9),
            (14, 5, 1, 5, 8, "C", "Q", 60, 2, 215, "2025-03-01", 9),
            (15, 5, 3, 6, 3, "C", "Q", 200, 0, 90, "2025-03-01", 9),
            (17, 3, 1, 6, 8, "D", "P", 70, 0, 50, "2025-03-01", 9),
        ],
        "blocked": [(3, 7, None, 9), (3, 7, "2010-01-01", 9), (1, 7, None, 7), (4, 4, None, 9)],
    }
    schema = {
        "tables": [dict(table_name=name) for name in columns],
        "columns": [
            dict(
                table_name=name,
                column_name=k,
                column_comment=label,
                column_type="TEXT"
                if k in {"channel", "origin", "currency", "unit", "created", "deadline"}
                else "INT",
                is_nullable=k in {"dst", "cost", "deadline"},
            )
            for name, cols in columns.items()
            for k, label in cols.items()
        ],
    }
    with closing(sqlite3.connect(":memory:")) as db:
        for name, cols in columns.items():
            db.execute(f"CREATE TABLE {name} ({', '.join(cols)})")
            db.executemany(f"INSERT INTO {name} VALUES ({','.join('?' for k in cols)})", rows[name])
        db.execute("PRAGMA query_only=ON")
        yield schema, db


def execute(portfolio, text):
    schema, db = portfolio
    catalog = Catalog(schema, "mysql")
    candidate = build(QueryPlan.from_question(text), catalog)
    assert candidate and candidate.stages
    assert is_safe_read_query(candidate.sql, "mysql")
    assert validate_query_scope(
        candidate.sql, allowed_tables=list(catalog.bound), allowed_schemas=[], dialect="mysql"
    )["valid"]
    assert not validate_column_bindings(candidate.sql, schema, "mysql")
    cursor = db.execute(candidate.sql)
    assert len(cursor.description) == candidate.columns
    return cursor.fetchall()


@pytest.mark.parametrize(
    "question,expected",
    [
        (BALANCE, [7, 10, 6, 5, 11, 2, 1, 9, 17, 3]),
        (BALANCE.replace("不足一百", "不超过100"), [7, 10, 6, 5, 11, 2, 1, 4, 9, 17, 3]),
        (BALANCE.replace("不足一百", "高于99.9").replace("从小到大", "从大到小"), [14, 13, 4]),
        (BALANCE.replace("不足一百", "低于一千"), [7, 10, 6, 5, 11, 2, 1, 4, 13, 14, 9, 17, 3]),
    ],
)
def test_balance_filters_and_order(portfolio, question, expected):
    assert [r[0] for r in execute(portfolio, question)] == expected


def test_later_events_after_ties_exclude_current(portfolio):
    answer = execute(portfolio, ORDINAL)
    assert len(answer) == 13
    assert sorted(v for v in answer if v[0] == 1) == [
        (1, 1, 1, 2),
        (1, 2, 2, 1),
        (1, 3, 3, 0),
        (1, 7, 1, 0),
    ]


def test_partition_and_projection_follow_explicit_currency_scope(portfolio):
    text = ORDINAL.replace("所有币种合并", "按交易币种分开").replace(
        "当天序号", "交易币种、当天序号"
    )
    assert sorted(v for v in execute(portfolio, text) if v[0] == 1) == [
        (1, 1, "C", 1, 1),
        (1, 2, "C", 2, 0),
        (1, 3, "U", 1, 0),
        (1, 7, "C", 1, 0),
    ]


@pytest.mark.parametrize(
    "question,expected",
    [
        (UNIQUE, [("P", 6, 2, 1), ("Q", 8, 1, 1), ("Q", 9, 1, 1)]),
        (
            UNIQUE.replace("支付渠道、交易类型、成功笔数", "交易类型、支付渠道、成功笔数"),
            [(6, "P", 2, 1), (8, "Q", 1, 1), (9, "Q", 1, 1)],
        ),
        (
            DIVERSE,
            [("O", "C", 4, 2, 201), ("O", "D", 1, 0, 0), ("P", "U", 1, 0, 0), ("X", "U", 1, 0, 0)],
        ),
        (
            DIVERSE.replace("两种", "三种"),
            [("O", "C", 4, 0, 0), ("O", "D", 1, 0, 0), ("P", "U", 1, 0, 0), ("X", "U", 1, 0, 0)],
        ),
        (
            DIVERSE.replace("交易类型", "支付渠道"),
            [("O", "C", 4, 2, 101), ("O", "D", 1, 0, 0), ("P", "U", 1, 0, 0), ("X", "U", 1, 0, 0)],
        ),
        (FEES, [(1, 10, 4, 2), (4, 20, 1, 1), (5, 30, 2, 2)]),
        (FEES.replace("均大于0", "均不大于0"), [(2, 10, 1, 1)]),
        (
            FEES.replace("均大于0", "均低于三"),
            [(2, 10, 1, 1), (3, 20, 3, 1), (4, 20, 1, 1), (5, 30, 2, 2)],
        ),
        (FEES.replace("一次", "两次"), [(1, 10, 4, 2), (5, 30, 2, 2)]),
        (FEES.replace("支付渠道数", "交易类型数"), [(1, 10, 4, 2), (4, 20, 1, 1), (5, 30, 2, 1)]),
        (TOP, [("P", "C", 10, 100, 1), ("P", "C", 20, 100, 1), ("Q", "C", 30, 60, 1)]),
        (TOP.replace("最高", "最低"), [("P", "C", 60, 12, 1), ("Q", "C", 10, 50, 1)]),
        (
            TOP.replace("最高的", "最高的前两档").replace("不同收款人数", "不同收款人数、档位"),
            [
                ("P", "C", 10, 100, 1, 1),
                ("P", "C", 20, 100, 1, 1),
                ("P", "C", 60, 12, 1, 2),
                ("Q", "C", 10, 50, 1, 2),
                ("Q", "C", 30, 60, 1, 1),
            ],
        ),
        (
            TOP.replace("转账支出", "转账收入").replace(
                "本方账号找付款人，对方账号找收款人", "对方账号找付款人，本方账号找收款人"
            ),
            [("P", "C", 10, 70, 1), ("P", "D", 10, 70, 1)],
        ),
        (LISTED, [("C", 10, 4, 392), ("D", 1, 0, 0)]),
        (
            USAGE,
            [
                (1, 10, 20, 3),
                (2, 10, 20, 1),
                (4, 10, 20, 3),
                (6, 20, 10, 4),
                (7, 10, 20, 1),
                (13, 60, 20, 3),
                (14, 30, 10, 4),
            ],
        ),
    ],
)
def test_layer_results(portfolio, question, expected):
    assert sorted(execute(portfolio, question)) == sorted(expected)


def test_count_at_extreme_and_repartition(portfolio):
    assert sorted(execute(portfolio, EXTREME)) == [
        ("P", "C", 12, 1),
        ("P", "D", 70, 1),
        ("Q", "C", 50, 1),
        ("Q", "D", 15, 1),
        ("Q", "U", 10, 1),
    ]
    # 两笔同一类型的最高成功本金都是 70，一笔已删的 670 不应成为极值。
    by_kind = (
        EXTREME.replace("最低", "最高")
        .replace("支付渠道和交易币种", "交易类型")
        .replace("渠道、币种", "交易类型")
    )
    assert sorted(execute(portfolio, by_kind)) == [(5, 300, 1), (6, 70, 2), (8, 10, 1), (9, 15, 1)]


def test_choose_by_frequency_then_code(portfolio):
    assert sorted(execute(portfolio, MODE)) == [
        (1, "O", 5, 3),
        (2, "O", 5, 1),
        (3, "O", 6, 2),
        (4, "O", 9, 1),
        (5, "O", 5, 2),
        (8, "P", 5, 1),
    ]
    channel = (
        MODE.replace("交易类型", "支付渠道")
        .replace("类型编码", "支付渠道")
        .replace("这个类型", "该渠道")
        .replace("编码最小", "字典序最小")
    )
    for order, expected in [("最小", "P"), ("最大", "Q")]:
        assert sorted(execute(portfolio, channel.replace("最小", order))) == [
            (1, "O", expected, 2),
            (2, "O", "P", 1),
            (3, "O", "P", 3),
            (4, "O", "Q", 1),
            (5, "O", expected, 1),
            (8, "P", "P", 1),
        ]


def test_compare_two_active_accounts_with_dynamic_roles(portfolio):
    expected = [
        (1, 1, 3, 1),
        (2, 1, 4, 1),
        (4, 2, 3, 1),
        (5, 1, 3, 1),
        (6, 3, 1, 1),
        (7, 1, 4, 1),
        (13, 8, 3, 0),
        (14, 5, 1, 1),
        (17, 1, 3, 1),
    ]
    assert sorted(execute(portfolio, MAPPED)) == expected
    reversed_sides = (
        MAPPED.replace("支出时本方是付款方", "支出时出款方对应本方")
        .replace("收入时本方是收款方", "收入时出款方用对方")
        .replace("付款方资金账号、收款方资金账号", "受款人用户ID、出款方用户ID")
        .replace("同为1，不同为0", "不同写0，否则写1")
    )
    users = {1: 10, 2: 10, 3: 20, 4: 20, 5: 30, 8: 60}
    assert sorted(execute(portfolio, reversed_sides)) == [
        (k, users[r], users[p], s) for k, p, r, s in expected
    ]
    reverse = MAPPED.replace("同为1，不同为0", "一致填0，否则填1").replace(
        "支出时本方是付款方", "支出时对方是收款方"
    )
    assert sorted(execute(portfolio, reverse)) == [(k, p, r, 1 - s) for k, p, r, s in expected]
    currency = MAPPED.replace("开户渠道", "账户币种")
    assert [(p, r) for _, p, r, s in sorted(execute(portfolio, currency)) if not s] == [
        (1, 4),
        (1, 4),
        (8, 3),
    ]


@pytest.mark.parametrize(
    "base,alternative",
    [
        (
            DIVERSE,
            DIVERSE.replace("至少两种不同交易类型", "成功办理过至少两类交易").replace(
                "账户和流水都未删除", "两个表都忽略已删除记录"
            ),
        ),
        (
            TOP,
            TOP.replace(
                "列出支付渠道、币种、付款人用户ID、累计本金和不同收款人数",
                "列支付渠道、币种、累计本金最高的付款人用户ID、他在组里的转出本金总额及收款人去重人数",
            ).replace("账户和流水均未删除", "账户和流水都不看已删的"),
        ),
    ],
)
def test_account_qualification_and_leader_synonyms(portfolio, base, alternative):
    assert sorted(execute(portfolio, base)) == sorted(execute(portfolio, alternative))


@pytest.mark.parametrize(
    "question",
    [
        EXTREME + "只计本金大于10的交易。",
        EXTREME + "再统计最高本金。",
        EXTREME.replace("交易本金", "手续费").replace("最低本金", "最低手续费"),
        MODE.replace("次数相同取编码最小", "并列都保留"),
        MODE.replace("所有币种合并", "按币种分开"),
        MODE + "没有成功流水也保留。",
        MAPPED.replace("收入时本方是收款方", "收入时本方是付款方"),
        MAPPED.replace("不同为0", "不同为1"),
        MAPPED.replace("流水和账户", "账户"),
        MAPPED + "仅统计相同的情况。",
        MAPPED + "只看开户渠道不同的流水。",
        MAPPED + "收入时收款方按对方账号。",
        MAPPED.replace("同为1，不同为0", "同为1，不同为0，账号只保留首位"),
        MAPPED + "对方账户查不到也保留。",
        BALANCE.replace("一百", "一百二十"),
        BALANCE.replace("一百", "100万"),
        BALANCE.replace("一百", "100,000"),
        BALANCE.replace("一百", "1e3"),
        BALANCE.replace("一百", "100且大于10"),
        BALANCE.replace("本方", "对方"),
        BALANCE + "另列手续费。",
        BALANCE.replace("交易后账户余额", "可用余额"),
        ORDINAL.replace("升序", "降序"),
        ORDINAL.replace("所有币种合并", "每个币种分开"),
        ORDINAL.replace("后续", "当天全部"),
        ORDINAL + "后续笔数含本笔。",
        DIVERSE.replace("交易币种不限", "只计同币种"),
        DIVERSE + "仅限本周。",
        DIVERSE.replace("这些账户", "全部账户"),
        DIVERSE.replace("账户和流水", "流水"),
        FEES.replace("每笔", "仅一笔"),
        FEES.replace("均大于0", "均不大于0且大于0"),
        FEES + "包括已删除账户。",
        FEES + "另外给出余额。",
        UNIQUE.replace("只用一个", "只用两个"),
        UNIQUE + "只统计微信渠道。",
        TOP.replace("本方账号找付款人", "本方账号找收款人"),
        TOP.replace("并列都保留", "并列只取一人"),
        TOP.replace("最高的", "最高的前两名"),
        TOP.replace("收款人数", "收款账号数"),
        TOP + "只取最近七天。",
        TOP + "排除自转账。",
        LISTED.replace("为7", "为4"),
        LISTED.replace("支出流水", "不计支出流水"),
        USAGE.replace("收款账号在", "付款人的其他账号在"),
        USAGE.replace("整个统计期", "本月"),
        USAGE.replace("成功流水数", "成功转账次数"),
    ],
)
def test_unsupported_scope_or_conflict_defer(portfolio, question):
    assert build(QueryPlan.from_question(question), Catalog(portfolio[0], "mysql")) is None


@pytest.mark.parametrize(
    "question,field,update",
    [
        (FEES, "state", dict(column_comment="交易状态：0-成功 1-成功")),
        (FEES, "cost", dict(column_type="VARCHAR(32)")),
        (BALANCE, "remaining", dict(column_type="TEXT")),
        (TOP, "acct", dict(column_comment="资金账号")),
        (TOP, "dst", dict(column_type="TEXT")),
        (UNIQUE, "channel", dict(is_nullable=True)),
        (ORDINAL, "receipt", dict(column_comment="交易单号")),
        (ORDINAL, "created", dict(is_nullable=True)),
        (DIVERSE, "removed", dict(column_comment="逻辑删除：3-已删 4-已删")),
    ],
)
def test_incompatible_metadata_defer(portfolio, question, field, update):
    next(c for c in portfolio[0]["columns"] if c["column_name"] == field).update(update)
    assert build(QueryPlan.from_question(question), Catalog(portfolio[0], "mysql")) is None
