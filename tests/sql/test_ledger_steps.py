"""以不同的物理列、枚举和角色次序验证交易步骤及保守回退。"""

from contextlib import closing
import sqlite3

import pytest

from core.chain.query_plan import QueryPlan
from core.sql.candidate_plan import Catalog
from core.sql.column_binding import validate_column_bindings
from core.sql.ledger_steps import build
from core.sql.validator import is_safe_read_query, validate_query_scope


@pytest.fixture
def books():
    flag = "逻辑删除：6-未删 9-已删"
    tables = {
        "wallets": {
            "acct": "资金账号（唯一）",
            "person": "用户ID",
            "channel": "开户渠道",
            "ccy": "账户币种",
            "grade": "风险等级",
            "available": "可用余额",
            "removed": flag,
        },
        "movements": {
            "receipt": "交易单号（全局唯一）",
            "src": "本方账号",
            "dst": "对方账号",
            "action": "交易类型：5-转账支出 6-转账收入 8-充值 9-提现",
            "state": "交易状态：7-成功 4-失败",
            "unit": "交易币种",
            "method": "支付渠道",
            "cost": "手续费",
            "principal": "本金",
            "net": "实际收付金额",
            "ending": "交易后余额",
            "stamp": "创建时间",
            "deleted": flag,
        },
        "flags": {
            "obj": "对象ID",
            "category": "对象类型：4-用户 7-银行卡",
            "until_ts": "到期时间",
            "deleted": flag,
        },
    }
    rows = {
        "wallets": [
            (1, 10, "A", "C", 1, 100, 6),
            (2, 10, "A", "C", 1, 50, 6),
            (3, 20, "B", "C", 2, 30, 6),
            (4, 20, "B", "D", 2, 30, 6),
            (5, 30, "C", "C", 3, 50, 9),
            (6, 40, "D", "C", 1, 0, 6),
        ],
        "movements": [
            (1, 1, None, 8, 7, "C", "web", 1, 100, 99, 70, 1, 6),
            (2, 1, None, 8, 4, "C", "web", 10, 20, 10, 20, 1, 6),
            (3, 1, None, 8, 7, "C", "web", 0, 100, 88, 40, 1, 6),
            (4, 1, 3, 5, 7, "C", "cash", 1, 10, 9, 60, 2, 6),
            (5, 2, 3, 5, 7, "C", "cash", 0, 20, 19, 55, 2, 6),
            (6, 6, 3, 5, 7, "C", "cash", 4, 30, 26, 45, 2, 6),
            (7, 5, 4, 5, 7, "D", "cash", 1, 40, 39, 0, 2, 6),
            (8, 1, 5, 5, 7, "C", "cash", 5, 11, 6, 30, 2, 6),
            (9, 3, 1, 6, 7, "C", "cash", 0, 20, 15, 40, 3, 6),
            (10, 1, None, 9, 7, "D", "cash", 1, 10, 9, 70, 1, 6),
            (11, 1, None, 9, 7, "C", "cash", 1, 10, 9, 72, 3, 9),
            (12, 2, None, 9, 4, "C", "cash", 2, 10, 8, 80, 2, 6),
            (13, 3, None, 9, 7, "C", "cash", 2, 0, 5, 20, 4, 6),
        ],
        "flags": [(10, 4, 1, 6), (10, 4, 2, 6), (20, 7, 1, 6), (40, 4, 1, 9)],
    }
    schema = {
        "tables": [dict(table_name=name) for name in tables],
        "columns": [
            dict(
                table_name=t,
                column_name=k,
                column_comment=v,
                is_nullable=k == "dst",
                column_type="TEXT" if k in {"channel", "ccy", "method", "unit"} else "INT",
            )
            for t, cols in tables.items()
            for k, v in cols.items()
        ],
    }
    with closing(sqlite3.connect(":memory:")) as db:
        for t, cols in tables.items():
            db.execute(f"CREATE TABLE {t} ({', '.join(cols)})")
            db.executemany(f"INSERT INTO {t} VALUES ({','.join('?' for _ in cols)})", rows[t])
        yield schema, db


def run(books, question):
    schema, db = books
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


COVER = (
    "开户渠道的充值覆盖率。按本方账号匹配，跨币种，账户和流水均排除已删。"
    "无成功充值的渠道也保留，输出开户渠道、全部账号数、至少成功充值一次的账号数和覆盖率。"
)
FEES = "按支付渠道、交易币种统计未删成功充值。输出币种、支付渠道、实际到账金额合计、免手续费笔数和充值笔数。"
RATE = "未删除的成功流水，本金大于0。逐笔用手续费除以本金，等权平均。按支付渠道和交易币种给出渠道、币种、笔数及平均手续费率。"
RATIO = "未删成功流水按本方账号和交易币种分组，手续费合计为正。给出账号、币种、提现手续费合计、手续费合计和提现手续费占比。"
BENCH = "未删除成功流水按交易币种算单笔平均手续费。只要手续费超过均值的，返回币种、平台交易单号、平均手续费和手续费。"
RANK = (
    "未删成功流水，按交易币种、支付渠道统计。按交易类型汇总手续费，只保留合计为正的类型。"
    "手续费合计降序取前一名，并列优先类型编码大的。返回币种、渠道、交易类型编码、笔数和手续费合计。"
)
SOURCE = (
    "成功转账支出，交易和账户均未删。对方查收款账户，查不到就排除。本方查付款账户，找不到仍保留。"
    "按收款方用户ID和交易币种，给出交易币种、收款方用户ID、不同付款人用户数、收款笔数及本金合计。"
)
BOTH = "成功转账支出，账户和流水都未删除。本方查付款人，对方查收款人，两边都能匹配。"
LIMIT = (
    BOTH
    + "收款账户与流水币种相同，只列收款账户可用余额不低于本金的交易。输出交易单号、收款人用户ID、付款人用户ID和收款账户可用余额。"
)
TOP = (
    BOTH
    + "按收款账户和交易币种比较本金合计最高，并列都保留。返回收款账户、付款人用户ID、币种、转账笔数、本金合计。"
)
GAP = "账户和流水均未删，本方账号匹配且同币种，成功交易后余额低于可用余额。差额用交易后余额减可用余额。按风险等级、币种给出等级编码、币种、笔数及最小差额。"
ORDER = "按创建时间升序，同一时刻按交易单号升序。"
BASE = "每个本方账号按交易币种看未删成功流水。"
ENDS = (
    BASE + ORDER + "至少三笔，给出账号、币种、首笔交易后余额、末笔交易后余额和首笔减末笔的余额差。"
)
NEXT = (
    BASE
    + ORDER
    + "首次成功充值之后紧接的成功流水，无首次充值或后续成功流水的分组跳过。输出本方账号、币种、首次充值单号、下一笔交易单号与下一笔交易类型编码。"
)
FIRST = (
    "账户和流水均未删除，本方账号匹配且同币种。首笔成功流水以创建时间最早，同刻取交易单号最小的。"
    "按开户渠道和账户币种列出开户渠道、币种、账号数、首笔手续费大于0的账号数、首笔手续费总额。"
)
LIST = (
    "按用户黑名单对象类型为4的对象ID查持有人用户ID，合并名下资金账号作为本方的交易。"
    "只列有交易的人，不限状态和币种，忽略到期，三表都未删。创建时间最晚，同刻取交易单号最大的。"
    "返回持有人用户ID、最近一笔交易的本方账号、平台交易单号和交易状态编码。"
)


def test_account_population_and_zero_subsets(books):
    assert run(books, COVER) == [("A", 2, 1, 0.5), ("B", 2, 0, 0), ("D", 1, 0, 0)]
    assert run(books, COVER.replace("一次", "三次")) == [
        ("A", 2, 0, 0),
        ("B", 2, 0, 0),
        ("D", 1, 0, 0),
    ]
    assert run(books, COVER.replace("充值", "提现")) == [
        ("A", 2, 1, 0.5),
        ("B", 2, 1, 0.5),
        ("D", 1, 0, 0),
    ]
    assert run(books, FIRST) == [("A", "C", 2, 1, 1), ("B", "C", 1, 0, 0), ("D", "C", 1, 1, 4)]


def test_ratio_bases_and_integer_storage(books):
    assert run(books, FEES) == [("C", "web", 187, 1, 2)]
    assert ("web", "C", 2, 0.005) in run(books, RATE)
    assert ("cash", "C", 5) in [r[:3] for r in run(books, RATE)]
    assert run(books, RATIO) == [
        (1, "C", 0, 7, 0),
        (1, "D", 1, 1, 1),
        (3, "C", 2, 2, 1),
        (5, "D", 0, 1, 0),
        (6, "C", 0, 4, 0),
    ]
    assert run(books, BENCH) == [("C", 6, 13 / 8, 4), ("C", 8, 13 / 8, 5), ("C", 13, 13 / 8, 2)]
    assert ("D", "cash", 9, 1, 1) in run(books, RANK)
    assert ("D", "cash", 5, 1, 1) in run(books, RANK.replace("大的", "小的"))


def test_party_and_holder_grains(books):
    assert run(books, SOURCE) == [("C", 20, 2, 3, 60), ("D", 20, 0, 1, 40)]
    assert run(books, TOP) == [(3, 10, "C", 2, 30), (3, 40, "C", 1, 30)]
    assert run(books, LIMIT) == [(4, 20, 10, 30), (5, 20, 10, 30), (6, 20, 40, 30)]
    assert run(books, LIMIT.replace("不低于", "高于")) == [(4, 20, 10, 30), (5, 20, 10, 30)]
    reverse = LIMIT.replace("支出", "收入").replace(
        "本方查付款人，对方查收款人", "对方查付款人，本方查收款人"
    )
    assert run(books, reverse) == [(9, 20, 10, 30)]
    assert run(books, LIST) == [(10, 2, 12, 4)]
    assert run(books, GAP) == [(1, "C", 4, -70), (2, "C", 1, -10)]


def test_malformed_duplicate_mapping_does_not_amplify_events(books):
    books[1].execute("INSERT INTO wallets VALUES (2,88,'E','C',1,50,6)")
    assert run(books, SOURCE) == [("C", 20, 2, 3, 60), ("D", 20, 0, 1, 40)]
    assert run(books, TOP) == [(3, 40, "C", 1, 30)]


def test_first_matching_event_and_ordered_endpoints(books):
    assert run(books, ENDS) == [(1, "C", 70, 30, 40)]
    assert run(books, ENDS.replace("单号升序", "单号降序")) == [(1, "C", 40, 60, -20)]
    assert run(books, NEXT) == [(1, "C", 1, 3, 8)]


@pytest.mark.parametrize(
    "text",
    [
        COVER.replace("跨币种", "只算同币种"),
        COVER.replace("至少", "恰好"),
        COVER.replace("账号数和覆盖率", "持有人数和覆盖率"),
        FEES + "还要给出本金。",
        FEES + "只算手续费。",
        RATIO + "按交易币种分组。",
        COVER + "只看支付渠道。",
        RATIO + "只用提现交易。",
        RATE.replace("本金大于0", "本金至少为0"),
        RANK + "并列都保留。",
        LIMIT.replace("支出", "收入"),
        LIMIT.replace("本方查付款人", "对方查付款人"),
        SOURCE.replace("就排除", "也保留"),
        GAP.replace("且同币种", ""),
        ENDS.replace("同一时刻按交易单号升序", ""),
        NEXT + "下一笔不能是充值。",
        LIST.replace("类型为4", "类型为7"),
        LIST.replace("忽略到期", "尚未到期"),
        LIST.replace("有交易的人", "有成功交易的人"),
        FIRST + "只算手续费为正的流水。",
    ],
)
def test_unexplained_conditions_decline(books, text):
    assert build(QueryPlan.from_question(text), Catalog(books[0], "sqlite")) is None


@pytest.mark.parametrize(
    "question,key,patch",
    [
        (TOP, "acct", {"column_comment": "资金账号"}),
        (GAP, "ccy", {"column_type": "INT"}),
        (FEES, "net", {"column_type": "TEXT"}),
        (RATIO, "action", {"column_comment": "交易类型：5-提现 7-提现"}),
        (ENDS, "stamp", {"is_nullable": True}),
        (LIST, "obj", {"column_type": "TEXT"}),
    ],
)
def test_ambiguous_columns_and_keys_decline(books, question, key, patch):
    schema = books[0]
    next(f for f in schema["columns"] if f["column_name"] == key).update(patch)
    assert build(QueryPlan.from_question(question), Catalog(schema, "sqlite")) is None


def test_conditional_or_incompatible_relationships_decline(books):
    schema = books[0]
    edge = dict(from_table="movements", from_column="src", to_table="wallets", to_column="acct")
    schema["relationships"] = [edge]
    assert run(books, COVER)[0] == ("A", 2, 1, 0.5)
    for change in ({"condition": "source = scope"}, {"to_column": "person"}):
        schema["relationships"] = [dict(edge, **change)]
        assert build(QueryPlan.from_question(COVER), Catalog(schema, "mysql")) is None


def test_changed_projection_and_boundaries(books):
    assert run(books, GAP.replace("交易后余额低于可用余额", "可用余额高于交易后余额")) == run(
        books, GAP
    )
    assert run(
        books, FEES.replace("免手续费笔数和充值笔数", "充值笔数、收取手续费笔数及免手续费笔数")
    ) == [("C", "web", 187, 2, 1, 1)]
    assert run(books, RATIO.replace("提现", "充值"))[0] == (1, "C", 1, 7, 1 / 7)
