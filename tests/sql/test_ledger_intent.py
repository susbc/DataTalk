"""在异名列、不同枚举、整数金额和重复名单上验证输出反推与保守回退。"""

from contextlib import closing
import sqlite3

import pytest

from core.chain.query_plan import QueryPlan
from core.sql.candidate_plan import Catalog
from core.sql.column_binding import validate_column_bindings
from core.sql.ledger_intent import build
from core.sql.validator import is_safe_read_query, validate_query_scope


@pytest.fixture
def ledger():
    flag = "逻辑删除：6-未删 9-已删"
    tables = {
        "wallets": dict(
            acct="资金账号（唯一）",
            person="用户ID",
            origin="开户渠道",
            ccy="账户币种",
            grade="风险等级",
            funds="可用余额",
            removed=flag,
        ),
        "entries": dict(
            ticket="交易单号（全局唯一）",
            src="本方账号",
            dst="对方账号",
            action="交易类型：5-转账支出 6-转账收入 8-充值 9-提现 10-手续费扣除",
            state="交易状态：7-成功 4-失败",
            unit="交易币种",
            route="支付渠道",
            cost="手续费",
            principal="本金",
            stamp="创建时间",
            batch="对账批次号",
            removed=flag,
        ),
        "flags": dict(
            obj="对象ID", category="对象类型：4-用户 7-银行卡", expiry="到期时间", removed=flag
        ),
    }
    rows = {
        "wallets": [
            (1, 11, "A", "C", 1, 21, 6),
            (2, 11, "A", "C", 1, 51, 6),
            (3, 12, "A", "C", 1, 66, 6),
            (4, 13, "B", "D", 2, 10, 6),
            (5, 20, "C", "C", 2, 28, 6),
            (6, 20, "C", "C", 2, 72, 6),
            (7, 21, "C", "C", 3, 13, 9),
        ],
        "entries": [
            (1, 1, None, 8, 7, "C", "w", 0, 100, 1, None, 6),
            (2, 1, None, 8, 7, "C", "w", 2, 100, 1, "", 6),
            (3, 1, None, 8, 7, "C", "w", 1, 200, 1, "X", 6),
            (4, 1, 5, 5, 7, "C", "t", 3, 40, 2, None, 6),
            (5, 2, 6, 5, 7, "C", "t", 0, 20, 1, "X", 6),
            (6, 5, 2, 6, 7, "C", "t", 3, 10, 1, "X", 6),
            (7, 6, 1, 6, 7, "C", "t", 0, 20, 2, "X", 6),
            (8, 1, 7, 5, 7, "C", "t", 0, 900, 2, "X", 6),
            (9, 3, None, 8, 4, "C", "t", 0, 11, 1, "X", 6),
            (10, 3, None, 8, 7, "C", "w", 2, 200, 2, None, 9),
            (11, 2, None, 8, 7, "D", "w", 0, 0, 2, "X", 6),
            (12, 2, None, 8, 7, "C", "v", 0, 100, 2, "X", 6),
            (13, 5, None, 8, 7, "C", "o", 0, 150, 2, "X", 6),
            (14, 7, None, 8, 7, "D", "t", 0, 0, 2, "X", 6),
        ],
        "flags": [(11, 4, 1, 6), (11, 4, 2, 6), (1, 7, 1, 6), (3, 7, 2, 6), (20, 4, 1, 9)],
    }
    schema = {
        "tables": [dict(table_name=t) for t in tables],
        "columns": [
            dict(
                table_name=t,
                column_name=k,
                column_comment=v,
                is_nullable=k in ("dst", "batch"),
                column_type="TEXT"
                if k in ("origin", "ccy", "unit", "route", "batch", "stamp")
                else "INT",
            )
            for t, cols in tables.items()
            for k, v in cols.items()
        ],
    }
    with closing(sqlite3.connect(":memory:")) as db:
        for t, cols in tables.items():
            db.execute(f"CREATE TABLE {t} ({', '.join(cols)})")
            db.executemany(f"INSERT INTO {t} VALUES ({','.join('?' for _ in cols)})", rows[t])
        db.execute("UPDATE entries SET stamp = '2022-04-0' || stamp || ' 12:30:00'")
        yield schema, db


def run(ledger, question):
    schema, db = ledger
    cat = Catalog(schema, "mysql")
    c = build(QueryPlan.from_question(question), cat)
    assert c and c.stages
    assert is_safe_read_query(c.sql, "mysql")
    assert not validate_column_bindings(c.sql, schema, "mysql")
    assert validate_query_scope(
        c.sql, allowed_tables=sorted(cat.bound), allowed_schemas=[], dialect="mysql"
    )["valid"]
    cursor = db.execute(c.sql)
    assert c.columns == len(cursor.description)
    return sorted(cursor.fetchall())


MISSING = "未删成功流水，手续费为正，批次号为空串或NULL。输出交易单号、手续费和批次号。"
LIMIT = "未删除的成功交易，本金至少100，免手续费。返回交易单号及本金。"
COUNT = "未删成功流水按支付渠道统计。返回渠道、免手续费的去重账号数、不同账号数及收费的不同账号数。"
RATE = "按支付渠道和币种统计成功交易。逐笔手续费除以本金，排除已删和本金不为正的记录。输出渠道、币种、平均费率和笔数。"
SHARE = (
    "成功未删交易按支付渠道和交易币种。分母为零时留NULL。"
    "给出币种、支付渠道、本渠道本金占同币种全部渠道本金的比例及本金合计。"
)
RANK = (
    "按交易币种、支付渠道和交易类型统计未删成功流水。手续费合计，只保留合计为正的类型。"
    "选最高的一个，并列优先交易类型编码较大的。输出渠道、币种、类型编码、笔数和手续费合计。"
)
ROLLING = (
    "同一本方账号和同一币种，逐笔看最近四笔未删成功流水，"
    "按创建时间升序，同刻按交易单号降序。本笔和前三笔，不满四笔不列。"
    "输出交易单号、账号、币种、这四笔的平均本金。"
)
BALANCE = (
    "按开户渠道、账户币种比较从未成功和成功过的平均可用余额。"
    "账户和流水均未删，按本方账号匹配，跨币种，无流水计入从未成功组，无账户返回NULL。"
    "返回账户币种、开户渠道及两组各自的平均余额，先列从未成功。"
)
BOTH = "成功转账收入和转账支出，三处未删，双方都能匹配。收入时本方为收款人，支出时对方为收款人。"
TRANSFERS = (
    BOTH
    + "按交易币种和付款方风险等级，返回币种、等级、不同收款人用户数、不同收款方账号数和最小本金。"
)
LISTED = (
    "三表均未删除，不限状态，不看到期。本方账号匹配资金账户。"
    "本方账号匹配类型7的对象ID或者用户ID命中类型4的对象ID。"
    "按支付渠道输出渠道、命中黑名单笔数、交易笔数、命中黑名单笔数占总笔数的比例。"
)
DAY = (
    "每个开户渠道按本方账号匹配资金账户，账户和流水都未删。流水创建时间的自然日，跨币种。"
    "先看当天去重账号数，账号多的优先，账号数并列再看成功笔数，仍并列选较晚的日期。"
    "返回开户渠道、日期、成功笔数和当天成功账号数。"
)


def test_fee_is_an_amount_unless_business_type_is_explicit(ledger):
    assert run(ledger, MISSING) == [(2, 2, ""), (4, 3, None)]
    assert run(ledger, MISSING.replace("空串或NULL", "NULL")) == [(4, 3, None)]
    assert run(ledger, MISSING.replace("空串或NULL", "空字符串")) == [(2, 2, "")]
    assert run(ledger, MISSING.replace("成功", "成功充值")) == [(2, 2, "")]
    assert run(ledger, LIMIT) == [(1, 100), (8, 900), (12, 100), (13, 150)]
    assert run(ledger, LIMIT.replace("至少100", "高于100")) == [(8, 900), (13, 150)]
    assert run(ledger, LIMIT.replace("至少100", "达到150.1")) == [(8, 900)]


def test_fee_deduction_type_does_not_imply_positive_fee(ledger):
    ledger[1].execute(
        "INSERT INTO entries VALUES (15, 1, NULL, 10, 7, 'C', 'w', 0, 25, '2022-01-01', 'Z', 6)"
    )
    query = "未删成功流水，交易类型为手续费扣除。返回交易单号、交易类型编码、手续费、批次号。"
    assert run(ledger, query) == [(15, 10, 0, "Z")]
    assert run(ledger, query.replace("未删", "手续费为正且未删")) == []


def test_per_account_conditional_counts_and_per_row_mean(ledger):
    assert run(ledger, COUNT) == [("o", 1, 1, 0), ("t", 4, 5, 2), ("v", 1, 1, 0), ("w", 2, 2, 1)]
    assert ("w", "C", pytest.approx((0.02 + 0.005) / 3), 3) in run(ledger, RATE)
    assert all(row[1] != "D" for row in run(ledger, RATE))


def test_share_and_type_selection_use_group_sums(ledger):
    rows = run(ledger, SHARE)
    assert ("C", "w", pytest.approx(400 / 1640), 400) in rows
    assert ("D", "w", None, 0) in rows
    assert run(ledger, RANK) == [("t", "C", 6, 2, 3), ("w", "C", 8, 3, 3)]
    assert run(ledger, RANK.replace("大的", "小的"))[0] == ("t", "C", 5, 3, 3)


def test_temporal_ties_and_partition_order(ledger):
    assert run(ledger, ROLLING) == [(4, 1, "C", 285), (8, 1, "C", 325)]
    assert run(ledger, ROLLING.replace("降序", "升序")) == [(4, 1, "C", 110), (8, 1, "C", 310)]
    assert (3, 1, "C", 200) in run(ledger, ROLLING.replace("不列", "也保留"))
    assert run(ledger, DAY) == [("A", "2022-04-02", 4, 2), ("C", "2022-04-02", 2, 2)]
    assert run(ledger, DAY.replace("较晚", "较早"))[0][1] == "2022-04-01"


def test_active_accounts_contribute_once_and_preserve_empty_sets(ledger):
    assert run(ledger, BALANCE) == [("C", "A", 66, 36), ("C", "C", None, 50), ("D", "B", 10, None)]
    assert run(ledger, BALANCE.replace("先列从未成功", "先列成功过"))[0] == ("C", "A", 36, 66)


def test_match_directions_and_identifier_grains(ledger):
    assert run(ledger, TRANSFERS) == [("C", 1, 1, 2, 10)]
    reverse = BOTH + "按收款方风险等级、交易币种，返回等级编码、币种、去重付款人用户数和最高本金。"
    assert run(ledger, reverse) == [(2, "C", 1, 40)]
    assert run(ledger, LISTED) == [
        ("o", 0, 1, 0),
        ("t", 4, 6, pytest.approx(2 / 3)),
        ("v", 1, 1, 1),
        ("w", 4, 4, 1),
    ]


@pytest.mark.parametrize(
    "text",
    [
        MISSING.replace("空串或NULL", "空白"),
        MISSING.replace("未删", "已删"),
        MISSING + "只看交易类型10。",
        LIMIT.replace("免手续费", "免手续费且手续费为正"),
        LIMIT.replace("至少100", "高于100（含）"),
        LIMIT + "还要给出风险等级。",
        LIMIT + "按币种分组。",
        COUNT + "仅统计收费账号。",
        COUNT.replace("收费的不同账号数", "收费的不同账号数（只算充值）"),
        COUNT.replace("去重账号数", "去重账号数（提现）"),
        COUNT.replace("不同账号数", "不同持有人数"),
        RATE.replace("不为正", "小于零"),
        RATE.replace("手续费除以本金", "本金除以手续费"),
        SHARE.replace("同币种", "同类型"),
        SHARE.replace("留NULL", "填0"),
        RANK.replace("合计为正", "合计不小于0"),
        RANK + "同额全部保留。",
        ROLLING.replace("前三笔", "前两笔"),
        ROLLING.replace("这四笔", "这五笔"),
        ROLLING.replace("同刻按交易单号降序", ""),
        ROLLING.replace("本笔和", ""),
        DAY.replace("仍并列选较晚的日期", ""),
        DAY.replace("跨币种", "同币种"),
        BALANCE.replace("从未成功组", "成功组"),
        BALANCE.replace("先列从未成功", ""),
        BALANCE.replace("账户和流水", "流水"),
        BALANCE.replace("返回NULL", "填0"),
        TRANSFERS.replace("对方为收款人", "本方为收款人"),
        TRANSFERS.replace("双方都能匹配", "查不到也保留"),
        LISTED.replace("或者", "以及"),
        LISTED.replace("类型7", "类型4"),
        LISTED.replace("不看到期", "未到期"),
        LISTED.replace("三表", "账户和流水"),
    ],
)
def test_unknown_or_conflicting_terms_refuse_candidate(ledger, text):
    assert build(QueryPlan.from_question(text), Catalog(ledger[0], "sqlite")) is None


@pytest.mark.parametrize(
    "text,key,patch",
    [
        (MISSING, "batch", dict(column_type="INT")),
        (RATE, "cost", dict(column_type="TEXT")),
        (TRANSFERS, "dst", dict(column_type="TEXT")),
        (LISTED, "person", dict(column_type="TEXT")),
        (LIMIT, "state", dict(column_comment="交易状态：2-成功 7-成功")),
        (DAY, "stamp", dict(column_type="INT")),
        (ROLLING, "stamp", dict(is_nullable=True)),
        (ROLLING, "ticket", dict(column_comment="交易单号")),
        (BALANCE, "acct", dict(column_comment="资金账号")),
    ],
)
def test_metadata_must_prove_binding(ledger, text, key, patch):
    schema = ledger[0]
    next(c for c in schema["columns"] if c["column_name"] == key).update(patch)
    assert build(QueryPlan.from_question(text), Catalog(schema, "mysql")) is None
