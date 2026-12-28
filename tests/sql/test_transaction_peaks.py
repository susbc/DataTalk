"""合成账户与流水，枚举、列名、表名均独立于部署环境。"""
from contextlib import closing
import sqlite3

import pytest

from core.chain.query_plan import QueryPlan
from core.sql.candidate_plan import Catalog
from core.sql.candidate_selection import prepare
from core.sql.transaction_candidates import build


PRINCIPAL = (
    "每个支付渠道在每种币种下，成功交易中单笔本金最高的是哪几笔？"
    "不算已删除流水，若并列都保留。输出支付渠道、币种、平台交易单号和本金。"
)
FEE = (
    "每种账户类型下，未删除的成功人民币（CNY）流水中手续费最高的是哪几笔？"
    "排除已删除的账户，只看有正手续费的交易，并列时全部保留。"
    "给出账户类型编码、交易单号和手续费。"
)
DAY = (
    "哪些用户在开户当天发生过交易？比较账户与流水的创建日期，忽略时分秒及交易状态。"
    "只算未删除的账户及流水，输出开户日期、用户ID和当天交易笔数。"
)


@pytest.fixture
def schema():
    deleted = ("TINYINT", "逻辑删除：7-已删 9-未删")
    tables = {
        "wallets": {
            "acct": ("INT", "资金账号（唯一）"), "holder": ("INT", "用户ID"),
            "category": ("INT", "账户类型"), "opened": ("DATETIME", "创建时间"),
            "removed": deleted,
        },
        "events": {
            "source_acct": ("INT", "本方账号"), "receipt": ("VARCHAR(64)", "平台交易单号"),
            "channel": ("VARCHAR(20)", "支付渠道"), "currency": ("CHAR(3)", "交易币种"),
            "value_amt": ("DECIMAL(18, 4)", "本金"), "cost": ("DECIMAL(18, 4)", "手续费金额"),
            "state": ("TINYINT", "交易状态：8-成功 3-失败"), "happened": ("DATETIME", "创建时间"),
            "removed": deleted,
        },
    }
    return {
        "tables": [dict(table_name=t) for t in tables],
        "columns": [
            dict(table_name=t, column_name=k, column_type=kind, column_comment=label,
                 is_nullable=False)
            for t, fields in tables.items() for k, (kind, label) in fields.items()
        ],
    }


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as con:
        con.executescript("""
            CREATE TABLE wallets(acct PRIMARY KEY,holder,category,opened,removed);
            INSERT INTO wallets VALUES (1,7,10,'2024-01-01 08:00',9), (2,7,10,'2024-01-01 10:00',9),
                (3,7,20,'2024-01-02 03:45',9), (4,9,20,'2024-01-01 04:55',7),
                (5,8,30,'2024-01-01 00:00',9);
            CREATE TABLE events(source_acct,receipt,channel,currency,value_amt,cost,state,happened,removed);
            INSERT INTO events VALUES
                (1,'a','web','CNY',100,5,8,'2024-01-01 17:10',9),
                (2,'b','web','CNY',100,5,8,'2024-01-01 18:10',9),
                (1,'c','web','CNY',900,90,3,'2024-01-01 19:10',9),
                (1,'d','web','CNY',800,80,8,'2024-01-01 10:10',7),
                (1,'e','web','USD',30,7,8,'2024-01-03 17:00',9),
                (2,'f','web','USD',60,7,8,'2024-01-03 18:10',9),
                (3,'g','app','CNY',70,2,8,'2024-01-02 13:10',9),
                (4,'h','app','CNY',40,99,8,'2024-01-01 09:10',9),
                (5,'i','app','CNY',20,0,8,'2024-01-02 00:00',9);
            PRAGMA query_only=ON;
        """)
        yield con


@pytest.mark.parametrize(("question", "expected"), [
    (PRINCIPAL, [("web", "CNY", "a", 100), ("web", "CNY", "b", 100),
                 ("web", "USD", "f", 60), ("app", "CNY", "g", 70)]),
    ("按交易币种和支付渠道分组找成功流水中本金最大的各笔交易，并列全部列出。"
     "排除已删除的交易，列出交易单号、支付渠道、交易币种和本金。",
     [("a", "web", "CNY", 100), ("b", "web", "CNY", 100),
      ("f", "web", "USD", 60), ("g", "app", "CNY", 70)]),
    (FEE, [(10, "a", 5), (10, "b", 5), (20, "g", 2)]),
    ("各账户类型下未删除的成功美元（USD）流水中手续费最高的是哪几笔？"
     "排除已删除的账户，只算正手续费，若并列全部保留。给出交易单号、手续费金额与账户类型。",
     [("e", 7, 10), ("f", 7, 10)]),
    (DAY, [("2024-01-01", 7, 3), ("2024-01-02", 7, 1)]),
    ("账户与流水均未删除，按账户与交易的创建日期比较，交易状态不限，"
     "统计开户当日有交易的用户，输出用户ID、开户日和交易笔数。",
     [(7, "2024-01-01", 3), (7, "2024-01-02", 1)]),
])
def test_bound_candidates_preserve_all_rows_and_grain(question, expected, schema, db):
    for dialect in ("mysql", "sqlite"):
        candidate = prepare(question, schema, dialect).candidate
        assert candidate and candidate.columns == len(expected[0])
        assert sorted(db.execute(candidate.sql)) == sorted(expected)


@pytest.mark.parametrize("question", [
    PRINCIPAL.replace("都保留", "只取一笔"),
    PRINCIPAL.replace("最高", "最低"),
    PRINCIPAL.replace("单笔本金", "本金合计"),
    PRINCIPAL.replace("在每种币种下", ""),
    PRINCIPAL + "只看最近30天。",
    PRINCIPAL + "只看微信支付。",
    FEE.replace("人民币（CNY）", "美元（CNY）"),
    FEE.replace("人民币（CNY）", "排除美元"),
    FEE.replace("人民币（CNY）", "不计美元"),
    FEE.replace("只看有正手续费", "排除正手续费"),
    FEE.replace("只看有正手续费", "忽略正手续费"),
    FEE.replace("只看有正手续费", "不算正手续费"),
    FEE.replace("成功", "过滤成功"),
    PRINCIPAL.replace("成功", "排除成功"),
    PRINCIPAL.replace("成功", "剔除成功"),
    FEE.replace("排除已删除的账户，", ""),
    FEE.replace("只看有正手续费", "只看没有手续费"),
    FEE.replace("未删除的", "", 1),
    FEE.replace("交易单号和手续费", "交易单号和本金"),
    FEE + "手续费相同按单号升序只选第一笔。",
    DAY.replace("开户当天", "开户次日"),
    DAY.replace("在开户当天", ""),
    DAY.replace("比较账户", "按账户统计，比较账户"),
    DAY.replace("只算未删除", "排除未删除"),
    DAY.replace("忽略时分秒及交易状态", "忽略时分秒，只算成功流水"),
    DAY.replace("用户ID", "资金账号"),
    DAY + "无交易也要列出。",
])
def test_unknown_scope_or_extra_constraints_fall_back(question, schema):
    assert build(QueryPlan.from_question(question), Catalog(schema, "mysql")) is None


@pytest.mark.parametrize(("question", "field", "update"), [
    (DAY, "opened", {"column_type": "INT"}),
    (DAY, "acct", {"column_comment": "资金账号"}),
    (FEE, "source_acct", {"column_type": "VARCHAR(20)"}),
    (FEE, "cost", {"column_type": "VARCHAR(20)"}),
    (FEE, "currency", {"column_type": "INT"}),
    (PRINCIPAL, "state", {"column_comment": "交易状态：7-成功 8-成功"}),
    (PRINCIPAL, "channel", None),
])
def test_ambiguous_or_incompatible_metadata_falls_back(question, field, update, schema):
    column = next(c for c in schema["columns"] if c["column_name"] == field)
    if update:
        column.update(update)
    else:
        schema["columns"].append({**column, "column_name": "other_channel"})
    assert build(QueryPlan.from_question(question), Catalog(schema, "mysql")) is None


@pytest.mark.parametrize("question", [FEE, DAY])
def test_owner_join_must_respect_declared_role_and_composite_conditions(schema, question):
    plan = QueryPlan.from_question(question)
    edge = dict(from_table="WALLETS", to_table="events", from_column="acct", to_column="source_acct")
    schema["relationships"] = [edge]
    assert build(plan, Catalog(schema, "mysql"))
    for change in (
        {"to_column": "counterparty"},
        {"extra_condition": "events.currency=wallets.currency"},
        {"join_sql": "events JOIN wallets ON source_acct=acct AND events.valid=1"},
        {"additional_conditions": ["events.dt=wallets.dt"]},
    ):
        schema["relationships"] = [edge, dict(edge, **change)]
        assert not build(plan, Catalog(schema, "mysql"))
