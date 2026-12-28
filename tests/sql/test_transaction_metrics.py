"""在更换物理表、枚举值与统计维度后检查语义修正及拒绝分支。"""

from contextlib import closing
import sqlite3

import pytest

from core.chain.query_plan import QueryPlan
from core.sql.candidate_plan import Catalog
from core.sql.transaction_candidates import build
from core.sql.transaction_consistency import repair_transaction
from tests.sql import test_transaction_layers as movements


@pytest.fixture
def schema():
    fields = {
        "key_no": "平台交易单号",
        "account": "资金账号",
        "principal": "本金",
        "fee": "手续费",
        "medium": "支付渠道",
        "kind": "类型：8-充值 6-提现 9-退款",
        "status": "交易状态：7-成功 3-失败",
        "coin": "交易币种",
        "is_deleted": "逻辑删除：0-未删 1-已删",
    }
    return {
        "tables": [{"table_name": "events"}],
        "columns": [
            dict(
                column_name=k,
                table_name="events",
                column_type="varchar(32)" if k == "medium" else "INT",
                column_comment=v,
                is_nullable=False,
            )
            for k, v in fields.items()
        ],
    }


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as con:
        con.executescript("""
        CREATE TABLE events(key_no PRIMARY KEY,account,principal,fee,medium,kind,status,coin,is_deleted);
        INSERT INTO events VALUES
        (1,10,80,0,'up',8,7,'C',0), (2,10,40,2,'up',6,7,'C',0),
        (3,20,100,2,'up',9,7,'C',0), (4,30,100,0,'ali',9,7,'C',0),
        (5,40,10,0,'ali',6,7,'C',0), (6,20,20,5,'up',9,3,'C',0),
        (7,10,0,0,'up',6,7,'B',0), (8,30,50,3,'up',6,7,'C',1);
        PRAGMA query_only=ON;
        """)
        yield con


CHANNEL = "查未被删除的成功流水，支付渠道为银联（up）"
DETAIL = "SELECT key_no FROM events WHERE status=7 AND is_deleted=0 AND medium='银联' AND principal>=70 ORDER BY key_no"
RANK = "按交易币种分别取未删除的成功交易中账号本金合计前两档，并列全保留。"
WINDOW = "DENSE_RANK() OVER(PARTITION BY e.coin ORDER BY SUM(e.principal) DESC)"
RANKED = f"""SELECT e.coin,e.account,SUM(e.principal) AS value_sum,{WINDOW} AS pos
 FROM events e WHERE e.status=7 AND e.is_deleted=0 GROUP BY e.coin,e.account
 HAVING SUM(e.principal)>0 AND pos<=2 ORDER BY e.coin,pos,e.account"""
SHARE = "各币种所有成功交易的本金总和、充值与提现本金占比，分母为0则留空，不要已删除流水。"
PART = "SUM(CASE WHEN e.kind IN (6,8) AND e.status=7 THEN e.principal ELSE 0 END)"
RATIO = f"""SELECT e.coin,{PART} AS funds,
 CASE WHEN {PART}=0 THEN NULL ELSE CAST({PART} AS DECIMAL(16,4))/SUM(e.principal) END AS portion
 FROM events e WHERE e.status=7 AND e.is_deleted=0 GROUP BY e.coin ORDER BY e.coin"""
FEES = "按币种统计未删除成功交易的总笔数和手续费大于0的笔数占总笔数的比值。"
NUM = "SUM(CASE WHEN fee>0 THEN 1 ELSE 0 END)"
RATE = f"""SELECT coin,COUNT(*),{NUM} AS paid,
 IF(COUNT(*)=0,0.0,CAST({NUM} AS DECIMAL(10,4))/COUNT(*)) AS rate
 FROM events WHERE status=7 AND is_deleted=0 GROUP BY coin ORDER BY coin"""


@pytest.mark.parametrize(
    "question,sql,expected",
    [
        (CHANNEL, DETAIL, [(1,), (3,)]),
        (RANK, RANKED, [("C", 10, 120, 1), ("C", 20, 100, 2), ("C", 30, 100, 2)]),
        (
            RANK,
            RANKED.replace("pos<=", WINDOW + "<="),
            [("C", 10, 120, 1), ("C", 20, 100, 2), ("C", 30, 100, 2)],
        ),
        (SHARE, RATIO, [("B", 0, None), ("C", 330, 130 / 330)]),
        (FEES, RATE, [("B", 1, 0), ("C", 5, 2 / 5)]),
        (
            FEES.replace("总笔数和", "总笔数、收费笔数和"),
            RATE,
            [("B", 1, 0, 0), ("C", 5, 2, 2 / 5)],
        ),
    ],
)
def test_execute_and_preserve_scope(question, sql, expected, schema, db):
    fixed, notes = repair_transaction(sql, question, "mysql", schema)
    assert notes and db.execute(fixed).fetchall() == expected
    assert repair_transaction(fixed, question, "mysql", schema) == (fixed, [])


@pytest.mark.parametrize(
    "question,sql",
    [
        (CHANNEL, DETAIL.replace("银联", "other")),
        (CHANNEL, DETAIL.replace("medium=", "medium!=")),
        (CHANNEL, DETAIL.replace("medium=", "coin=")),
        (CHANNEL, DETAIL + "; SELECT 1"),
        (CHANNEL, DETAIL.replace("medium=", "medium='x' OR medium=")),
        (RANK, RANKED.replace("pos<=2", "pos<=3")),
        (RANK, RANKED.replace("DENSE_RANK", "ROW_NUMBER")),
        (RANK, RANKED + " LIMIT 1"),
        (RANK, RANKED.replace("pos<=2", "pos<=2 OR e.account=10")),
        (SHARE, RATIO.replace("6,8", "6,9")),
        (SHARE, RATIO.replace("e.status=7 AND e.is_deleted", "e.status=3 AND e.is_deleted")),
        (SHARE, RATIO.replace("kind IN", "kind=8 AND e.kind IN")),
        (SHARE, RATIO.replace("THEN NULL", "THEN 0")),
        (FEES, RATE.replace("fee>0", "fee>=0")),
        (FEES, RATE.replace("COUNT(*)=0", "COUNT(*)=1")),
    ],
)
def test_refuse_ambiguous_rewrite(question, sql, schema):
    assert repair_transaction(sql, question, "mysql", schema) == (sql, [])


@pytest.mark.parametrize(
    "condition,wrong", [("t.tier=4", False), ("t.tier=3", True), ("t.tier<>4", True)]
)
def test_risk_in_ratio_is_not_a_global_filter(condition, wrong):
    from core.sql.column_binding import validate_column_bindings

    schema = {
        "columns": [
            dict(
                table_name="users",
                column_name="tier",
                column_comment="风险等级：4-低 3-高",
                column_type="INT",
            ),
            dict(table_name="users", column_name="fund", column_type="INT"),
        ]
    }
    query = f"SELECT SUM(fund),1.0*SUM(CASE WHEN {condition} THEN fund ELSE 0 END)/NULLIF(SUM(fund),0) FROM users t"
    warnings = []
    assert not validate_column_bindings(
        query, schema, "mysql", business_warnings=warnings, user_query="低风险人群的金额占比"
    )
    assert any("风险等级条件" in s for s in warnings) is wrong


@pytest.mark.parametrize("action,expected", [("充值", [1]), ("取现", [2, 5, 7])])
def test_event_listing_kind(schema, db, action, expected):
    q = f"列未删除{action}明细，交易状态不限，返回平台交易单号。"
    sql = "SELECT key_no FROM events WHERE is_deleted=0 ORDER BY key_no"
    fixed, notes = repair_transaction(sql, q, "mysql", schema)
    assert notes and [row[0] for row in db.execute(fixed)] == expected
    assert repair_transaction(fixed, q, "mysql", schema) == (fixed, [])


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT key_no FROM events WHERE is_deleted=0 AND kind=9",
        "SELECT key_no FROM events WHERE is_deleted=0 AND kind IN (6,8)",
        "SELECT count(*) FROM events WHERE is_deleted=0",
        "SELECT key_no FROM events WHERE is_deleted=0 GROUP BY key_no",
    ],
)
def test_never_override_detail_filter(schema, sql):
    q = "列未删除充值清单，交易状态不限，返回交易单号。"
    assert repair_transaction(sql, q, "mysql", schema) == (sql, [])


def test_count_share_preserves_non_success_and_exact_output(schema):
    q = "按渠道列出未删除交易总笔数及成功笔数占全部笔数的比例"
    sql = "SELECT medium,COUNT(key_no),SUM(CASE WHEN status=7 THEN 1 ELSE 0 END) AS wins, 1.0*SUM(CASE WHEN status=7 THEN 1 ELSE 0 END)/COUNT(key_no) AS rate FROM events WHERE is_deleted=0 GROUP BY medium"
    fixed, notes = repair_transaction(sql, q, "mysql", schema)
    assert notes and "wins" not in fixed
    for stmt in [sql + " ORDER BY wins", sql.replace("is_deleted=0", "is_deleted=0 AND status=7")]:
        assert repair_transaction(stmt, q, "mysql", schema) == (stmt, [])
    assert repair_transaction(sql, q + "，另列成功笔数", "mysql", schema) == (sql, [])


def test_only_count_share_with_proven_inner_join(schema):
    schema["tables"].append({"table_name": "owners"})
    schema["columns"].extend(
        dict(
            table_name="owners",
            column_name=key,
            column_comment=comment,
            column_type="INT",
            is_nullable=False,
        )
        for key, comment in [
            ("owner_no", "资金账号（唯一）"),
            ("holder", "用户ID"),
            ("is_deleted", "逻辑删除：0-未删 1-已删"),
        ]
    )
    q = "账户和流水均未删除，按用户统计全部交易笔数及成功笔数占全部交易笔数的比例"
    sql = "SELECT a.holder,COUNT(t.key_no),SUM(CASE WHEN t.status=7 THEN 1 ELSE 0 END) AS wins, 1.0*SUM(CASE WHEN t.status=7 THEN 1 ELSE 0 END)/COUNT(t.key_no) AS rate FROM events t JOIN owners a ON a.owner_no=t.account WHERE t.is_deleted=0 AND a.is_deleted=0 GROUP BY a.holder"
    fixed, notes = repair_transaction(sql, q, "mysql", schema)
    assert notes and "wins" not in fixed
    for other in [
        sql.replace(" JOIN ", " LEFT JOIN "),
        sql.replace("a.owner_no=t.account", "a.holder=t.account"),
        sql + " ORDER BY 3",
    ]:
        assert repair_transaction(other, q, "mysql", schema) == (other, [])


# 复用持有多币种、未匹配账户、空费用以及反向删除编码的流水样本。
portfolio = movements.portfolio
INTERVAL = (
    "未删的成功流水，手续费大于1且不超过3，返回交易单号、交易币种和手续费。"
    "按手续费降序、交易单号升序。"
)
GAP = (
    "按本方账号和交易币种，逐笔检查成功流水。按创建时间排序，同一时间交易单号升序。"
    "列出本方账号、交易单号和本笔本金减去截至本笔的最低本金。排除已删除的流水。"
)
FREQUENCY = (
    "每种交易币种中，成功笔数最少的支付渠道，并列全部保留。"
    "列出支付渠道、交易币种、不同本方账号数和成功笔数。排除已删除的流水。"
)
DAILY = (
    "每个资金账户按本方账号匹配成功交易，交易币种和账户币种一致。按创建时间取自然日，"
    "先按日合计本金，再取最小值。给出资金账号、账户币种、活跃天数和单日本金合计最小值。"
    "没有交易也保留，填0。账户和流水均未删除。"
)
OPTIONAL = (
    "成功转账支出，逐笔用本方账号查付款人，对方账号查收款人。必须能查到收款人，"
    "找不到付款人的也保留并留空。返回收款人用户ID、交易单号、付款人用户ID和付款人开户渠道。"
    "账户和流水均未删除。"
)
SWAP = (
    "成功转账转出和转入逐笔核对，转入时本方为收款人，转出时角色互换。"
    "两端账户都能查到，返回收款账号、交易单号、汇款账号以及双方开户渠道是否相同的标记"
    "（同用0，不同用1）。流水和账户均排除已删项。"
)
RATES = "按交易币种统计未删除的成功流水，列出币种、总笔数、收费笔数和手续费大于0的笔数占比。"


@pytest.mark.parametrize(
    "question, expected",
    [
        (
            "按交易币种和支付渠道分组统计未删除的成功交易。给出支付渠道、币种、本金合计、平均手续费和去重本方账号数。",
            [
                ("P", "C", 702, 8 / 7, 6),
                ("P", "D", 70, 0, 1),
                ("Q", "C", 110, 1.5, 2),
                ("Q", "D", 15, 1, 1),
                ("Q", "U", 10, 1, 1),
            ],
        ),
        (
            "所有未删流水按交易币种分组，给出交易币种、总笔数、成功笔数和成功率。",
            [("C", 11, 10, 10 / 11), ("D", 2, 2, 1), ("U", 2, 1, 0.5)],
        ),
        (RATES, [("C", 10, 7, 0.7), ("D", 2, 1, 0.5), ("U", 1, 1, 1)]),
        (
            "未删的成功流水，本金大于100且手续费小于3，返回交易单号、本金、手续费和支付渠道。",
            [(10, 120, 1, "P"), (11, 300, 1, "P")],
        ),
        (
            "成功交易里每个支付渠道最大一笔本金有多少笔？给出渠道、最大本金和等于最大值的笔数，过滤掉已删除的记录。",
            [("P", 300, 1), ("Q", 60, 1)],
        ),
        (FREQUENCY, [("Q", "C", 2, 2), ("P", "D", 1, 1), ("Q", "D", 1, 1), ("Q", "U", 1, 1)]),
        (
            DAILY,
            [
                (1, "C", 2, 50),
                (2, "C", 1, 30),
                (3, "C", 1, 170),
                (4, "D", 1, 15),
                (5, "C", 1, 180),
                (6, "U", 0, 0),
                (8, "U", 0, 0),
            ],
        ),
    ],
)
def test_metric_scope(portfolio, question, expected):
    assert sorted(movements.execute(portfolio, question)) == sorted(expected)


def test_interval_order_and_boundaries(portfolio):
    assert movements.execute(portfolio, INTERVAL) == [(2, "C", 3), (1, "C", 2), (14, "C", 2)]
    assert movements.execute(portfolio, INTERVAL.replace("不超过3", "小于3")) == [
        (1, "C", 2),
        (14, "C", 2),
    ]


def test_running_edge_operands(portfolio):
    amounts = {ticket: gap for _, ticket, gap in movements.execute(portfolio, GAP)}
    assert len(amounts) == 13 and amounts[2] == amounts[3] == 0 and amounts[7] == 30
    other = GAP.replace("本笔本金减去截至本笔的最低本金", "截至本笔的最低交易后余额减去本笔余额")
    balances = {ticket: gap for _, ticket, gap in movements.execute(portfolio, other)}
    assert balances[14] == -175 and balances[17] == 0


def test_optional_party_preserves_deleted_match(portfolio):
    rows = {
        ticket: (payee, payer, channel)
        for payee, ticket, payer, channel in movements.execute(portfolio, OPTIONAL)
    }
    assert rows[11] == (20, None, None) and rows[13] == (20, 60, "P") and 10 not in rows


def test_inverse_roles_and_labels(portfolio):
    rows = {
        ticket: (payee, payer, flag)
        for payee, ticket, payer, flag in movements.execute(portfolio, SWAP)
    }
    assert rows[5] == (3, 1, 0) and rows[13] == (3, 8, 1)


@pytest.mark.parametrize(
    "question",
    [
        INTERVAL.replace("且", "或"),
        INTERVAL.replace("不超过3", "不超过3万"),
        GAP.replace("升序", "降序"),
        GAP.replace("截至本笔", "本笔之前"),
        FREQUENCY.replace("并列全部保留", "只取一个"),
        DAILY.replace("交易币种和账户币种一致", "忽略币种"),
        OPTIONAL.replace("对方账号查收款人", "本方账号查收款人"),
        OPTIONAL.replace("必须能查到收款人", "必须能查到付款人"),
        SWAP.replace("转出时角色互换", "转入时角色互换"),
        RATES.replace("统计", "仅统计昨天"),
        RATES.replace("占比", "占比和失败率"),
    ],
)
def test_unresolved_semantics_decline(portfolio, question):
    schema, _ = portfolio
    assert build(QueryPlan.from_question(question), Catalog(schema, "mysql")) is None


def test_daily_value_share_preserves_all_transaction_types(portfolio):
    question = (
        "未删成功流水按创建时间取自然日，列出日期、总笔数、充值笔数、充值本金合计和充值本金占比。"
        "按日期降序。"
    )
    assert movements.execute(portfolio, question) == [
        ("2025-03-02", 1, 0, 0, 0),
        ("2025-03-01", 12, 1, 10, 10 / 857),
    ]


def test_monthly_distinguishes_null_from_zero(portfolio):
    question = "按月统计成功未删除流水，列出交易月份、总笔数、零手续费笔数和收费笔数。"
    assert movements.execute(portfolio, question) == [("2025-03", 13, 3, 9)]


def test_sorting_by_success_rate_does_not_narrow_scope(portfolio):
    question = "所有未删除交易按交易币种统计，给出币种、成功率和总笔数。按成功率降序。"
    assert movements.execute(portfolio, question) == [
        ("D", 1, 2),
        ("C", 10 / 11, 11),
        ("U", 0.5, 2),
    ]


@pytest.mark.parametrize("mode", ["missing", "ambiguous", "text", "enum"])
def test_metric_source_must_be_unambiguous(portfolio, mode):
    schema, _ = portfolio
    cols = schema["columns"]
    fee = next(c for c in cols if c["column_name"] == "cost")
    status = next(c for c in cols if c["column_name"] == "state")
    if mode == "missing":
        cols.remove(fee)
    elif mode == "ambiguous":
        cols.append({**fee, "column_name": "service_fee"})
    elif mode == "text":
        fee["column_type"] = "VARCHAR(30)"
    else:
        status["column_comment"] = "交易状态"
    assert build(QueryPlan.from_question(RATES), Catalog(schema, "mysql")) is None
