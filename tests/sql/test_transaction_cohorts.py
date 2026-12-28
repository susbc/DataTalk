"""合成多账户同用户、多条名单和多币种数据，验证去重与反关联边界。"""

from contextlib import closing
import sqlite3
from unittest.mock import Mock

import pytest

from core.chain.query_plan import QueryPlan
from core.sql import account_cohorts, transaction_cohorts
from core.sql.candidate_plan import Catalog
from core.sql.candidate_selection import prepare
from core.sql.generator import SQLGenerationChain, SQLGenerator


MIX = (
    "未删除流水按支付渠道与流水币种汇总，仅保留有成功交易的组。"
    "给出币种、支付渠道、成功流水涉及的不同资金账号数，以及非成功流水的本金总额。"
)
PARTIES = (
    "统计成功转账支出，按收款方开户渠道与交易币种输出不同付款人数、不同收款人数和转账本金总额。"
    "用本方账号匹配付款方、对方账号匹配收款方，双方账户必须匹配，交易与双方账户均不能已删除。"
)
RANK = (
    "按资金账号挑出成功流水里单笔本金最大的全部交易，并列全保留。"
    "流水币种与账户币种相同，账户和流水都未删除。返回持有人ID、资金账号、流水号及本金。"
)
LISTED = (
    "持有人命中用户黑名单且有交易的账户，按资金账号统计不同支付渠道数和失败流水笔数。"
    "渠道数不分交易状态，没有失败记零。返回资金账号和这两列，账户、黑名单及流水都排除已删除行。"
)
FREE = (
    "找出从未有成功流水收取正手续费的账户，无交易的账户也保留。"
    "按开户渠道、账户币种统计，输出开户渠道、账户币种、账户总数和可用余额总额。"
    "账户和交易都去掉已删除行。"
)
OUTSIDE = (
    "按风险等级与开户渠道汇总户主未被永久列入用户类黑名单的账户。"
    "给出账户风险等级、开户渠道、账户数和其中可用余额等于0的账户数量。"
    "永久表示无到期时间，账户和黑名单均未删除。"
)


@pytest.fixture
def schema():
    active = "逻辑删除：7-已删 9-未删"
    tables = {
        "wallets": dict(
            acct="资金账号（唯一）",
            person="用户ID",
            unit="账户币种",
            origin="开户渠道",
            tier="风险等级",
            funds="可用余额",
            flag=active,
        ),
        "moves": dict(
            key_no="平台交易单号",
            src="本方账号",
            dst="对方账号",
            unit="交易币种",
            medium="支付渠道",
            kind="交易类型：5-转账支出 6-转账收入",
            state="交易状态：4-失败 8-成功 2-处理中",
            face="本金",
            cost="手续费",
            flag=active,
        ),
        "flags": dict(
            holder="对象ID", role="对象类型：6-用户 3-设备", expiry="到期时间", flag=active
        ),
    }
    types = {"origin": "TEXT", "medium": "TEXT", "unit": "CHAR(3)", "expiry": "DATETIME"}
    return {
        "tables": [{"table_name": t} for t in tables],
        "columns": [
            dict(
                table_name=t,
                column_name=k,
                column_comment=note,
                column_type=types.get(k, "INT"),
                is_nullable=k == "expiry",
                is_primary_key=False,
            )
            for t, fields in tables.items()
            for k, note in fields.items()
        ],
    }


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as con:
        con.executescript("""
            CREATE TABLE wallets(acct PRIMARY KEY,person,unit,origin,tier,funds,flag);
            INSERT INTO wallets VALUES
              (1,10,'CNY','mall',2,0,9),(2,10,'CNY','mall',2,40,9),
              (3,11,'CNY','app',1,0,9),(4,11,'CNY','app',1,11,9),
              (5,90,'CNY','app',1,13,7),(6,12,'USD','web',3,20,9),(7,13,'CNY','app',1,30,9);
            CREATE TABLE moves(key_no,src,dst,unit,medium,kind,state,face,cost,flag);
            INSERT INTO moves VALUES
              (101,1,3,'CNY','x',5,8,100,0,9),(102,1,4,'CNY','x',5,8,100,4,9),
              (103,2,3,'CNY','x',5,8,50,0,9),(104,1,3,'USD','x',9,8,700,0,9),
              (105,1,3,'CNY','x',5,4,150,1,9),(106,1,3,'CNY','y',5,2,200,5,9),
              (107,2,3,'CNY','x',5,8,800,4,7),(108,5,3,'CNY','x',5,8,75,1,9),
              (109,2,5,'CNY','x',5,8,10,0,9),(110,3,1,'CNY','x',5,2,20,1,9),
              (111,4,1,'CNY','x',5,4,30,1,9);
            CREATE TABLE flags(holder,role,expiry,flag);
            INSERT INTO flags VALUES
              (10,6,NULL,9),(10,6,NULL,9),(11,6,'2027-01-01',9),(12,6,NULL,7),(13,3,NULL,9);
            PRAGMA query_only=ON;
        """)
        yield con


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        (MIX, [("CNY", "x", 3, 200), ("USD", "x", 1, 0)]),
        (PARTIES, [("app", "CNY", 1, 1, 250)]),
        (PARTIES.replace("收款方开户渠道", "付款方开户渠道"), [("mall", "CNY", 1, 1, 250)]),
        (RANK, [(10, 1, 101, 100), (10, 1, 102, 100), (10, 2, 103, 50)]),
        (LISTED, [(1, 2, 1), (2, 1, 0), (3, 1, 0), (4, 1, 1)]),
        (FREE, [("mall", "CNY", 1, 40), ("app", "CNY", 3, 41), ("web", "USD", 1, 20)]),
        (OUTSIDE, [(1, "app", 3, 1), (3, "web", 1, 0)]),
    ],
)
def test_project_conditions_and_membership_on_renamed_schema(question, expected, schema, db):
    for dialect in ("mysql", "sqlite"):
        candidate = prepare(question, schema, dialect).candidate
        assert candidate and candidate.columns == len(expected[0])
        assert sorted(db.execute(candidate.sql)) == sorted(expected)


@pytest.mark.parametrize("question", [MIX, PARTIES, RANK, LISTED, FREE, OUTSIDE])
def test_default_compiler_accepts_bound_plan_without_calling_model(question, schema):
    model = Mock()
    generator = SQLGenerator(model, Mock(history_index=None), SQLGenerationChain(model))
    planning = prepare(question, schema, "mysql")
    context = dict(
        final_query=question,
        detected_database_id="mock",
        detected_dialect="mysql",
        schema_info=schema,
    )
    result = generator._compile_steps(context, planning)
    assert result and result["sql"] == planning.candidate.sql
    assert result["validation"]["selection"]["selected"] == "compiled"
    assert not result["validation"]["semantic_coverage"]["missing"]
    model.invoke.assert_not_called()


def compile_question(question, schema):
    plan = QueryPlan.from_question(question)
    catalog = Catalog(schema, "mysql")
    if "风险等级" in question:
        return account_cohorts.build(plan, catalog)
    return transaction_cohorts.compile_cohort(plan, catalog)


@pytest.mark.parametrize(
    "question",
    [
        MIX.replace("非成功", "失败"),
        MIX.replace("成功流水涉及的", "所有流水涉及的"),
        MIX.replace("仅保留有成功交易的组", "包括无成功交易的组"),
        PARTIES.replace("不同付款人数", "不同付款账号数"),
        PARTIES.replace("转账支出", "转账收入"),
        PARTIES.replace("双方账户必须匹配", "没有匹配也保留"),
        RANK.replace("相同", "不同"),
        RANK.replace("并列全保留", "并列按单号只取首笔"),
        RANK.replace("账户和流水", "流水"),
        LISTED.replace("不分交易状态", "仅成功交易"),
        LISTED.replace("账户、黑名单及流水", "账户及流水"),
        LISTED.replace("用户黑名单", "设备黑名单"),
        FREE.replace("正手续费", "零手续费"),
        FREE.replace("去掉已删除", "保留已删除"),
        FREE.replace("也保留", "不统计"),
        OUTSIDE.replace("无到期时间", "尚未过期"),
        OUTSIDE.replace("永久列入", "列入"),
        OUTSIDE.replace("账户和黑名单均未删除", "账户未删除"),
        OUTSIDE + "只看高风险账户。",
    ],
)
def test_refuse_unbound_scope_and_reversed_roles(question, schema):
    assert compile_question(question, schema) is None


@pytest.mark.parametrize("question", [PARTIES, RANK, LISTED, FREE, OUTSIDE])
def test_missing_unique_account_identity_blocks_fanout(question, schema):
    next(c for c in schema["columns"] if c["column_name"] == "acct")["column_comment"] = "资金账号"
    assert compile_question(question, schema) is None


@pytest.mark.parametrize("question", [PARTIES, RANK, LISTED, FREE])
def test_composite_relationship_cannot_be_silently_ignored(question, schema):
    schema["relationships"] = [
        dict(
            from_table="moves",
            to_table="wallets",
            from_column="src",
            to_column="acct",
            has_extra_condition=True,
        )
    ]
    assert compile_question(question, schema) is None
