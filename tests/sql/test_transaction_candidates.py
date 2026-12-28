"""换表名、列名和编码的执行反例，覆盖多笔、并列、混合状态、跨币种和缺失端点。"""

from contextlib import closing
import sqlite3

import pytest

from core.chain.query_plan import QueryPlan
from core.sql.candidate_plan import Catalog
from core.sql.column_binding import validate_column_bindings
from core.sql.transaction_candidates import build
from core.sql.validator import is_safe_read_query, validate_query_scope


CROSSING = (
    "每个资金账号的未删除成功交易，分交易币种，按创建时间升序逐笔累加本金，"
    "同一时间按平台交易单号升序。列出账号、币种、首次达到100的交易单号和累计本金。"
)
TIERS = (
    "未删除成功流水，按交易币种找各资金账号累计本金最高和次高这两档，并列不跳号。"
    "列出交易币种、资金账号、累计本金和档位。"
)
EXCESS = (
    "各资金账号分交易币种统计未删除成功交易，至少两笔。最大一笔本金超过其他笔合计时，"
    "列出账号、交易币种、最大本金和差额。"
)
PARTITION = (
    "按账户类型、账户币种分别统计三个账号数。成功过的、有过交易但从未成功的、没有任何交易的。"
    "只按本方账号统计，账户和流水都未删除。"
)
CHANNELS = (
    "按资金账号统计，交易状态不限，按创建时间看自然日。"
    "返回资金账号、持有人用户ID、有流水的天数和其中至少两个不同支付渠道的天数。"
    "没有流水的账户补零。账户和流水都未删除。"
)
RISK = (
    "按支付渠道看成功交易。匹配本方资金账户，账户和流水都未删除。"
    "给出支付渠道、持有人总数、其中中高风险持有人人数。按用户ID去重。"
)
FAVORITE = (
    "每个持有人把名下账户所有币种的成功交易都算上，找笔数最多的支付通道。"
    "并列取渠道名字典序最小的。列用户ID、渠道、该渠道成功笔数和全部成功笔数。"
    "账户和流水都未删除。"
)
RECONCILIATION = (
    "核对成功转账，支出时本方付给对方，收入时对方付给本方。两个账号都要能查到资金账户。"
    "按付款方用户ID、收款方用户ID和交易币种汇总，返回支出本金合计减去收入本金合计。"
    "单边也要保留。删掉的账户和流水都不参与。"
)
NET = (
    "只算成功的转账支出流水，本方账号记流出，对方账号记流入。各自与账户币种相同，另一端查不到也算。"
    "所有账户都列出，按资金账号和账户币种计算流入本金、流出本金和流入减流出。没有交易补零。"
    "账户和流水都未删除。"
)


@pytest.fixture
def schema():
    flags = "逻辑删除：7-已删 9-未删"
    fields = {
        "entries": {
            "ticket": "平台交易单号（全局唯一）",
            "src": "本方账号",
            "dst": "对方账号",
            "action": "交易类型：5-转账支出 6-转账收入 9-退款",
            "state": "交易状态：8-成功 4-失败",
            "currency": "交易币种",
            "principal": "本金",
            "method": "支付渠道",
            "created": "创建时间",
            "flag": flags,
        },
        "owners": {
            "acct": "资金账号（唯一）",
            "client": "平台用户唯一ID",
            "category": "账户类型",
            "unit": "账户币种",
            "grade": "风险等级：9-低 7-中 8-高",
            "marker": flags,
        },
    }
    return {
        "tables": [dict(table_name=t) for t in fields],
        "columns": [
            dict(
                table_name=t,
                column_name=k,
                column_comment=label,
                column_type="TEXT" if k in {"method", "unit", "currency", "created"} else "INT",
                is_nullable=k == "dst",
            )
            for t, columns in fields.items()
            for k, label in columns.items()
        ],
    }


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as con:
        con.executescript("""
            CREATE TABLE owners(acct PRIMARY KEY,client,category,unit,grade,marker);
            INSERT INTO owners VALUES
            (1,10,1,'C',8,9),(2,10,1,'C',9,9),(3,20,1,'C',7,9),(4,30,1,'U',9,9),
            (5,40,1,'C',9,9),(6,50,1,'C',9,7),(7,60,1,'C',9,9);
            CREATE TABLE entries(ticket PRIMARY KEY,src,dst,action,state,currency,principal,method,created,flag);
            INSERT INTO entries VALUES
            (2,1,3,5,8,'C',80,'B','2025-01-01 08:00',9),
            (1,1,3,5,8,'C',20,'A','2025-01-01 08:00',9),
            (3,1,3,5,8,'C',20,'A','2025-01-02',9),
            (4,3,1,6,8,'C',70,'A','2025-01-01',9),
            (5,3,1,5,8,'C',50,'B','2025-01-02',9),
            (6,2,3,5,8,'C',50,'B','2025-01-01',9),
            (7,2,999,5,8,'C',30,'A','2025-01-02',9),
            (8,2,3,9,8,'U',7,'B','2025-01-03',9),
            (9,4,3,5,8,'C',20,'A','2025-01-04',9),
            (10,1,3,5,4,'C',100,'C','2025-01-01',9),
            (11,7,3,5,4,'C',200,'A','2025-01-04',9),
            (12,5,3,5,8,'C',900,'A','2025-01-04',7),
            (13,6,3,5,8,'C',900,'B','2025-01-04',9);
            PRAGMA query_only=ON;
        """)
        yield con


@pytest.mark.parametrize(
    "question,expected",
    [
        (CROSSING, [(1, "C", 2, 100), (3, "C", 5, 120), (6, "C", 13, 900)]),
        (
            CROSSING.replace("达到100", "突破100"),
            [(1, "C", 3, 120), (3, "C", 5, 120), (6, "C", 13, 900)],
        ),
        (
            CROSSING.replace("达到100", "达到119.95"),
            [(1, "C", 3, 120), (3, "C", 5, 120), (6, "C", 13, 900)],
        ),
        (TIERS, [("C", 6, 900, 1), ("C", 1, 120, 2), ("C", 3, 120, 2), ("U", 2, 7, 1)]),
        (
            TIERS.replace("最高和次高这两档", "前三档"),
            [("C", 6, 900, 1), ("C", 1, 120, 2), ("C", 3, 120, 2), ("C", 2, 80, 3), ("U", 2, 7, 1)],
        ),
        (EXCESS, [(1, "C", 80, 40), (2, "C", 50, 20), (3, "C", 70, 20)]),
        (EXCESS.replace("至少两笔", "不少于3笔"), [(1, "C", 80, 40)]),
        (
            EXCESS.replace("至少两笔", "至少成功三笔").replace("差额", "超出的金额"),
            [(1, "C", 80, 40)],
        ),
        (PARTITION, [(1, "C", 3, 1, 1), (1, "U", 1, 0, 0)]),
        (PARTITION.replace("成功", "失败"), [(1, "C", 2, 2, 1), (1, "U", 0, 1, 0)]),
        (
            CHANNELS,
            [
                (1, 10, 2, 1),
                (2, 10, 3, 0),
                (3, 20, 2, 0),
                (4, 30, 1, 0),
                (5, 40, 0, 0),
                (7, 60, 1, 0),
            ],
        ),
        (
            CHANNELS.replace("至少两个", "至少四个"),
            [
                (1, 10, 2, 0),
                (2, 10, 3, 0),
                (3, 20, 2, 0),
                (4, 30, 1, 0),
                (5, 40, 0, 0),
                (7, 60, 1, 0),
            ],
        ),
        (RISK, [("A", 3, 2), ("B", 2, 2)]),
        (FAVORITE, [(10, "A", 3, 6), (20, "A", 1, 2), (30, "A", 1, 1)]),
        (
            FAVORITE.replace("所有币种", "币种合并").replace(
                "全部成功笔数", "所有渠道成功的总笔数"
            ),
            [(10, "A", 3, 6), (20, "A", 1, 2), (30, "A", 1, 1)],
        ),
        (RECONCILIATION, [(10, 20, "C", 100), (20, 10, "C", 50), (30, 20, "C", 20)]),
        (
            RECONCILIATION.replace("支出本金合计减去收入本金合计", "收入本金减支出本金"),
            [(10, 20, "C", -100), (20, 10, "C", -50), (30, 20, "C", -20)],
        ),
        (
            RECONCILIATION.replace("付款方用户ID、收款方用户ID", "收款方用户ID、付款方用户ID"),
            [(20, 10, "C", 100), (10, 20, "C", 50), (20, 30, "C", 20)],
        ),
        (
            NET,
            [
                (1, "C", 50, 120, -70),
                (2, "C", 0, 80, -80),
                (3, "C", 1090, 50, 1040),
                (4, "U", 0, 0, 0),
                (5, "C", 0, 0, 0),
                (7, "C", 0, 0, 0),
            ],
        ),
        (
            NET.replace("流入本金、流出本金", "流出本金、流入本金")
            .replace("流出", "转出")
            .replace("流入", "转入")
            .replace("各自", "两端分别入账，各自")
            .replace("也算", "也照算"),
            [
                (1, "C", 120, 50, -70),
                (2, "C", 80, 0, -80),
                (3, "C", 50, 1090, 1040),
                (4, "U", 0, 0, 0),
                (5, "C", 0, 0, 0),
                (7, "C", 0, 0, 0),
            ],
        ),
    ],
)
def test_resolved_query_on_alternate_metadata(question, expected, schema, db):
    catalog = Catalog(schema, "mysql")
    result = build(QueryPlan.from_question(question), catalog)
    assert result and result.reason and result.stages
    assert is_safe_read_query(result.sql, "mysql")
    assert validate_query_scope(
        result.sql, allowed_tables=list(catalog.bound), allowed_schemas=[], dialect="mysql"
    )["valid"]
    assert not validate_column_bindings(result.sql, schema, "mysql")
    assert result.columns == len(expected[0])
    assert sorted(db.execute(result.sql)) == sorted(expected)


@pytest.mark.parametrize(
    "question",
    [
        CROSSING.replace("100", "100万"),
        CROSSING.replace("首次", "最后一次"),
        CROSSING + "另列发生时间。",
        CROSSING.replace("升序", "降序"),
        CROSSING.replace("首次达到", "首次未达到"),
        TIERS + "只看人民币。",
        TIERS + "只列本金大于100的。",
        EXCESS + "只看最近一周。",
        EXCESS.replace("超过", "不超过"),
        EXCESS.replace("未删除", ""),
        EXCESS.replace("超过", "超过100"),
        NET + "只列有流入的。",
        NET + "排除自转账。",
        NET.replace("流入减流出", "流出减流入"),
        NET.replace("记流出", "记流入"),
        PARTITION + "只计同币种。",
        PARTITION + "另报总流水数。",
        PARTITION + "按开户渠道分组。",
        RISK + "风险等级编码为2或3。",
        RISK + "按开户渠道计算。",
        RISK + "只算最近5天交易。",
        RISK + "其中还要列出高风险人数占比。",
        FAVORITE.replace("字典序最小", "字典序最大"),
        FAVORITE + "保留已删账户。",
        FAVORITE + "每个币种单独算。",
        RECONCILIATION.replace("单边也要保留", "两边都有记录才算"),
        RECONCILIATION.replace("支出时本方付给对方", "支出时对方付给本方"),
        RECONCILIATION.replace("两个账号都要能查到", "不要求都能查到"),
        RECONCILIATION + "只取绝对值。",
        CHANNELS.replace("交易状态不限", "只看失败"),
        "已有SQL：" + EXCESS,
        "查所有交易",
        "",
    ],
)
def test_conflicting_or_partial_intent_is_not_compiled(question, schema):
    assert build(QueryPlan.from_question(question), Catalog(schema, "mysql")) is None


@pytest.mark.parametrize(
    "field,update",
    [
        ("acct", {"column_comment": "资金账号"}),
        ("acct", {"column_type": "TEXT"}),
        ("marker", {"column_comment": "逻辑删除：0-已删 1-已删"}),
        ("state", {"column_comment": "交易状态：0-成功 1-成功"}),
        ("action", {"column_comment": "交易类型：1-其他 2-转账支出"}),
        ("src", {"column_comment": "资金账号", "type_discriminator": "event_type"}),
    ],
)
def test_missing_or_ambiguous_proof_fails_closed(schema, field, update):
    next(c for c in schema["columns"] if c["column_name"] == field).update(update)
    assert build(QueryPlan.from_question(RECONCILIATION), Catalog(schema, "mysql")) is None


FIRST = (
    "分支付渠道统计每天成功交易的本方账号数，其中第一次在本渠道成功交易的账号数。"
    "按创建时间取自然日，全部币种合并，账号去重，忽略已删除的流水。"
)
MISSING = (
    "每个支付渠道的成功笔数、其中外部交易单号缺失的笔数和缺失涉及的不同本方账号数。"
    "空字符串或NULL算缺失，未删除流水才算。"
)
LISTED = (
    "成功转账支出和转账收入全部按交易币种汇总总笔数、命中笔数与命中本金总额。"
    "对方账号匹配黑名单对象类型为7的对象ID，忽略到期日，没命中记零。流水和名单都未删除。"
)
LARGEST_GAP = (
    "逐户看本方成功交易后账户余额与可用余额差距最大的交易，比较差额绝对值。"
    "交易与账户币种相同，并列取交易单号最小的。列资金账号、账户币种、交易单号和差额绝对值，"
    "没有流水也保留，后两项NULL。账户与流水都未删除。"
)
ACTIVITY = (
    "成功转账支出，每笔给出交易单号、付款方用户ID、收款方用户ID、收款账户作为本方的成功交易笔数。"
    "付款方用本方账号，收款方用对方账号，两端都能匹配账户。"
    "所有交易类型和币种一起计数，没有记录记零。账户和流水均忽略已删除记录。"
)


@pytest.fixture
def extended(schema, db):
    extra = {
        "owners": {"available": "可用余额"},
        "entries": {"external": "外部交易单号", "remaining": "交易后账户余额"},
        "denied": {
            "object_key": "对象ID",
            "object_kind": "对象类型：7-资金账号 5-用户",
            "deadline": "到期时间",
            "deleted": "逻辑删除：3-未删 6-已删",
        },
    }
    schema["tables"].append(dict(table_name="denied"))
    for table, columns in extra.items():
        for key, label in columns.items():
            schema["columns"].append(
                dict(
                    table_name=table,
                    column_name=key,
                    column_comment=label,
                    column_type="TEXT" if key in {"external", "deadline"} else "INT",
                    is_nullable=key in {"external", "deadline"},
                )
            )
    db.executescript("""
        PRAGMA query_only=OFF;
        INSERT INTO entries VALUES (14,2,5,5,8,'C',10,'A','2025-01-02 22:00',9);
        CREATE TABLE denied(object_key,object_kind,deadline,deleted);
        INSERT INTO denied VALUES (3,7,NULL,3),(3,7,'2015-01-01',3),(1,5,NULL,3),
           (5,7,NULL,6),(999,7,'2010-01-01',3);
        ALTER TABLE owners ADD COLUMN available INT;
        ALTER TABLE entries ADD COLUMN external TEXT;
        ALTER TABLE entries ADD COLUMN remaining INT;
        UPDATE owners SET available=CASE WHEN acct=2 THEN 50 ELSE 100 END;
        UPDATE entries SET external=CASE
           WHEN ticket IN (1,4,14) THEN NULL WHEN ticket=7 THEN '' WHEN ticket=3 THEN ' ' ELSE 'ref' END;
        UPDATE entries SET remaining=CASE ticket
           WHEN 1 THEN 80 WHEN 2 THEN 120 WHEN 3 THEN 105 WHEN 4 THEN 70 WHEN 5 THEN 100
           WHEN 6 THEN 45 WHEN 7 THEN 95 WHEN 14 THEN 51 ELSE 900 END;
        PRAGMA query_only=ON;
    """)
    return schema, db


@pytest.mark.parametrize(
    "question,expected",
    [
        (
            FIRST,
            [
                ("A", "2025-01-01", 2, 2),
                ("A", "2025-01-02", 2, 1),
                ("A", "2025-01-04", 1, 1),
                ("B", "2025-01-01", 2, 2),
                ("B", "2025-01-02", 1, 1),
                ("B", "2025-01-03", 1, 0),
                ("B", "2025-01-04", 1, 1),
            ],
        ),
        (MISSING, [("A", 6, 4, 3), ("B", 5, 0, 0)]),
        (LISTED, [("C", 10, 7, 1120)]),
        (LISTED.replace("对方账号", "本方账号"), [("C", 10, 2, 120)]),
        (
            LARGEST_GAP,
            [
                (1, "C", 1, 20),
                (2, "C", 7, 45),
                (3, "C", 4, 30),
                (4, "U", None, None),
                (5, "C", None, None),
                (7, "C", None, None),
            ],
        ),
        (
            ACTIVITY,
            [
                (1, 10, 20, 2),
                (2, 10, 20, 2),
                (3, 10, 20, 2),
                (5, 20, 10, 3),
                (6, 10, 20, 2),
                (9, 30, 20, 2),
                (14, 10, 40, 0),
            ],
        ),
        (
            ACTIVITY.replace("收款账户作为", "付款账户作为"),
            [
                (1, 10, 20, 3),
                (2, 10, 20, 3),
                (3, 10, 20, 3),
                (5, 20, 10, 2),
                (6, 10, 20, 4),
                (9, 30, 20, 1),
                (14, 10, 40, 4),
            ],
        ),
        (
            ACTIVITY.replace("转账支出", "转账收入")
            .replace("付款方用本方账号，收款方用对方账号", "付款方用对方账号，收款方用本方账号")
            .replace("付款方用户ID、收款方用户ID", "收款方用户ID、付款方用户ID"),
            [(4, 20, 10, 2)],
        ),
    ],
)
def test_different_grains_are_bound_and_executed(question, expected, extended):
    schema, db = extended
    catalog = Catalog(schema, "mysql")
    result = build(QueryPlan.from_question(question), catalog)
    assert result
    assert result.columns == len(expected[0])
    assert not validate_column_bindings(result.sql, schema, "mysql")
    assert sorted(db.execute(result.sql)) == sorted(expected)


@pytest.mark.parametrize(
    "question",
    [
        FIRST.replace("本渠道", "任意渠道"),
        FIRST.replace("全部币种合并", "分币种"),
        FIRST + "只看微信支付渠道。",
        FIRST + "只看新增账号。",
        MISSING.replace("空字符串或NULL", "NULL"),
        MISSING + "空格也算缺失。",
        MISSING + "只看有漏填的渠道。",
        MISSING + "NULL不算缺失。",
        LISTED.replace("为7", "为5"),
        LISTED.replace("为7", "为7或5"),
        LISTED.replace("忽略到期日", "只看未到期名单"),
        LISTED.replace("对方账号", "本方和对方账号"),
        LISTED + "只统计命中账号。",
        LISTED + "不计转账收入。",
        LARGEST_GAP.replace("最小", "最大"),
        LARGEST_GAP.replace("币种相同", "币种不同"),
        LARGEST_GAP.replace("NULL", "补0"),
        LARGEST_GAP + "不保留未匹配账户。",
        LARGEST_GAP.replace("比较差额绝对值", "不用绝对值比较"),
        ACTIVITY.replace("收款方用对方", "收款方用本方"),
        ACTIVITY.replace("作为本方", "作为对方"),
        ACTIVITY.replace("所有交易类型和币种", "只算转账支出"),
        ACTIVITY.replace("两端都能", "两端不要求"),
        ACTIVITY + "只看转账之前的交易。",
        ACTIVITY + "按用户合并计数。",
    ],
)
def test_distinct_obligations_do_not_alias(question, extended):
    schema, _ = extended
    assert build(QueryPlan.from_question(question), Catalog(schema, "mysql")) is None


@pytest.mark.parametrize(
    "question,field,update",
    [
        (FIRST, "src", {"is_nullable": True}),
        (FIRST, "created", {"is_nullable": True}),
        (MISSING, "external", {"column_type": "INT"}),
        (LISTED, "object_key", {"column_type": "TEXT"}),
        (LISTED, "object_kind", {"column_comment": "对象类型：7-用户 8-资金账号"}),
        (LARGEST_GAP, "ticket", {"column_comment": "交易单号"}),
        (LARGEST_GAP, "remaining", {"column_comment": "剩余金额"}),
        (ACTIVITY, "dst", {"column_type": "TEXT"}),
    ],
)
def test_incompatible_role_metadata_does_not_produce_a_candidate(extended, question, field, update):
    schema, _ = extended
    next(c for c in schema["columns"] if c["column_name"] == field).update(update)
    assert build(QueryPlan.from_question(question), Catalog(schema, "mysql")) is None
