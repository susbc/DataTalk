"""用户、名单和账户的统计范围。模拟不同用户编号、重复命中、失效记录和并列值。"""

from contextlib import closing
import sqlite3
from unittest.mock import Mock

import pytest

from core.chain.query_plan import QueryPlan
from core.chain.sql_chain import SQLGenerationChain
from core.sql.account_cohorts import build
from core.sql.candidate_plan import Catalog
from core.sql.candidate_selection import prepare
from core.sql.generator import SQLGenerator


@pytest.fixture
def schema():
    fields = {
        "users": {"user_id": "BIGINT", "support_tickets": "INTEGER", "is_churned": "TINYINT"},
        "user_account": {
            "account_no": "TEXT",
            "user_id": "VARCHAR(30)",
            "open_channel": "TEXT",
            "balance": "DECIMAL(20, 4)",
            "currency_code": "CHAR(3)",
            "is_deleted": "TINYINT",
        },
        "risk_blacklist": {
            "target_id": "VARCHAR(80)",
            "target_type": "TINYINT",
            "create_operator": "TEXT",
            "create_time": "DATETIME",
            "is_deleted": "TINYINT",
            "id": "INTEGER",
        },
    }
    comments = {
        "account_no": "资金账号（唯一）",
        "currency_code": "币种：CNY人民币 USD美元",
        "target_type": "类型：1-用户 2-银行卡 3-IP",
    }
    return {
        "tables": [{"table_name": t} for t in fields],
        "columns": [
            dict(
                table_name=t,
                column_name=k,
                column_type=kind,
                is_nullable=False,
                is_primary_key=(t, k) in (("users", "user_id"), ("risk_blacklist", "id")),
                column_comment="逻辑删除：0-未删 1-已删"
                if (t, k) == ("user_account", "is_deleted")
                else comments.get(k, ""),
            )
            for t, cols in fields.items()
            for k, kind in cols.items()
        ],
    }


@pytest.fixture
def database(schema):
    with closing(sqlite3.connect(":memory:")) as db:
        for table in schema["tables"]:
            name = table["table_name"]
            columns = [
                f"{c['column_name']} {c['column_type']}"
                + (" PRIMARY KEY" if c["is_primary_key"] else "")
                for c in schema["columns"]
                if c["table_name"] == name
            ]
            db.execute(f"CREATE TABLE {name}({','.join(columns)})")
        db.executescript("""
            INSERT INTO users VALUES (1,0,1),(2,2,0),(3,1,1),(4,0,0);
            INSERT INTO user_account VALUES
                ('a1','u1','news',500,'CNY',0),('a2','u1','news',600,'CNY',0),
                ('b1','u2','news',300,'CNY',0),('b2','u2','news',100,'CNY',0),
                ('c1','u3','news',300,'CNY',0),('c2','u3','news',900,'USD',0),
                ('d1','u4','news',2000,'CNY',1),('e1','u5','mail',350,'CNY',0),
                ('f1','u6','app',700,'CNY',0),('g1','u7','mail',950,'CNY',0);
            INSERT INTO risk_blacklist(target_id, target_type, create_operator, create_time, is_deleted) VALUES
                ('u1',1,'op','2024-01-01',0),('u1',1,'op','2024-01-03',0),
                ('u1',1,'op','2024-12-31',1),('u2',1,'op','2024-09-03',1),
                ('u3',2,'op','2024-09-09',0),('u4',1,'op','2024-10-20',0),
                ('missing',1,'op','2024-10-21',0),('u6',1,'op2','2024-01-09',0);
        """)
        yield db


COUNTS = "请统计用户画像中有客服工单的人数以及其中已流失的人数。"
AUTHORS = "按录入人统计拥有账户的黑名单用户，两表均未删，给出录入人、去重用户数、最近拉黑时间。"
CHANNELS = "同时有持有人命中用户黑名单的账户和未命中的账户的开户渠道，两表只看未删记录，列出开户渠道、未命中账户数。"
RANKED = "只看户主不在用户黑名单中的美元账户，两边都未删除，按开户渠道选出可用余额最低的账户，同额全部保留。输出账号、渠道、可用余额。"
BY_AUTHOR = [("op", 1, "2024-01-03"), ("op2", 1, "2024-01-09")]
BY_CHANNEL = [("news", 4)]
BY_RANK = [("mail", "g1", 950), ("news", "b1", 300), ("news", "c1", 300)]


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        (COUNTS, [(2, 1)]),
        ("提过工单的用户有多少，其中流失的用户有多少？", [(2, 1)]),
        (AUTHORS, BY_AUTHOR),
        (CHANNELS, BY_CHANNEL),
        (RANKED, [("c2", "news", 900)]),
    ],
)
def test_alternate_requests_use_the_correct_population(schema, database, question, expected):
    candidate = build(QueryPlan.from_question(question), Catalog(schema, "sqlite"))
    assert sorted(database.execute(candidate.sql)) == expected


def test_no_ticket_holders_returns_two_zero_counts(schema, database):
    database.execute("DELETE FROM users WHERE support_tickets > 0")
    candidate = build(QueryPlan.from_question(COUNTS), Catalog(schema, "mysql"))
    assert database.execute(candidate.sql).fetchall() == [(0, 0)]


@pytest.mark.parametrize(
    "question",
    [
        COUNTS.replace("有客服", "没有客服"),
        COUNTS + "另列流失占比。",
        COUNTS.replace("其中已流失", "全体已流失"),
        COUNTS.replace("客服工单", "至少三张客服工单"),
        AUTHORS.replace("两表", "只要求账户"),
        AUTHORS.replace("去重用户数", "名单行数"),
        AUTHORS + "只统计未过期的名单。",
        CHANNELS.replace("未命中账户数", "命中账户数"),
        CHANNELS.replace("持有人", "资金账号"),
        CHANNELS + "只看正常账户。",
        RANKED.replace("同额全部保留", "同额只保留一个"),
        RANKED.replace("不在", "在"),
        RANKED.replace("美元", "美元和人民币"),
        RANKED + "按渠道排序。",
    ],
)
def test_different_or_extra_requirements_are_not_discarded(schema, question):
    assert build(QueryPlan.from_question(question), Catalog(schema, "mysql")) is None


@pytest.mark.parametrize(
    ("question", "key", "update"),
    [
        (COUNTS, "user_id", {"is_primary_key": False}),
        (COUNTS, "is_churned", {"column_comment": "0-已流失 1-未流失"}),
        (COUNTS, "support_tickets", {"column_type": "TEXT"}),
        (AUTHORS, "target_type", {"column_comment": "1-用户 2-用户"}),
        (AUTHORS, "target_type", {"column_comment": ""}),
        (CHANNELS, "target_id", {"column_type": "BIGINT"}),
        (CHANNELS, "account_no", {"column_comment": ""}),
        (RANKED, "currency_code", {"column_type": "INT"}),
        (RANKED, "is_deleted", {"column_comment": "0-已删 1-未删"}),
    ],
)
def test_missing_or_contradictory_metadata_stops_compilation(schema, question, key, update):
    next(c for c in schema["columns"] if c["column_name"] == key).update(update)
    assert build(QueryPlan.from_question(question), Catalog(schema, "mysql")) is None


def test_user_role_comes_from_catalog_and_conflicting_relationships_are_rejected(schema, database):
    field = next(c for c in schema["columns"] if c["column_name"] == "target_type")
    field["column_comment"] = "对象类型：7-用户 8-银行卡"
    database.execute("UPDATE risk_blacklist SET target_type=7 WHERE target_type=1")
    candidate = build(QueryPlan.from_question(CHANNELS), Catalog(schema, "mysql"))
    assert database.execute(candidate.sql).fetchall() == BY_CHANNEL
    schema["relationships"] = [
        dict(
            from_table="user_account",
            to_table="risk_blacklist",
            from_column="account_no",
            to_column="target_id",
        )
    ]
    assert not build(QueryPlan.from_question(CHANNELS), Catalog(schema, "mysql"))


def test_conflicting_or_ambiguous_sources_do_not_produce_a_candidate(schema):
    schema["relationships"] = [
        dict(
            from_table="USER_ACCOUNT",
            to_table="risk_blacklist",
            from_column="user_id",
            to_column="target_id",
            extra_condition="x=1",
        )
    ]
    assert not build(QueryPlan.from_question(AUTHORS), Catalog(schema, "mysql"))
    schema["relationships"] = []
    schema["tables"].append(dict(table_name="other_accounts"))
    schema["columns"].extend(
        [
            dict(c, table_name="other_accounts")
            for c in schema["columns"]
            if c["table_name"] == "user_account"
        ]
    )
    assert not build(QueryPlan.from_question(RANKED), Catalog(schema, "mysql"))


# 已知失败的四份生成稿。回归只依赖此文件中的合成目录和内存记录。
@pytest.mark.parametrize(
    ("question", "draft", "expected"),
    [
        (
            "汇总用户画像，只返回一行，分别是提交过客服工单的人数和其中已流失的人数。",
            """SELECT COUNT(DISTINCT T1.user_id) AS total_tickets_users, SUM(CASE WHEN T1.is_churned = 1 THEN
        1 ELSE 0 END) AS churned_users FROM users AS T1""",
            [(2, 1)],
        ),
        (
            "只看有资金账户的黑名单用户，各录入人员拉黑的不同用户有多少，最近一次拉黑是在何时？两张表只看未删除记录，返回录入人员、人数和最晚的名单创建时间。",
            """SELECT create_operator, COUNT(DISTINCT target_id) AS user_count, MAX(create_time) AS
        last_block_time FROM risk_blacklist WHERE is_deleted = 0 AND target_type = 1 GROUP BY
        create_operator""",
            BY_AUTHOR,
        ),
        (
            "哪些开户渠道既有持有人命中用户黑名单的账户，又有未命中的账户？两边只看未删除的记录。给出渠道和该渠道内未命中的账户数。",
            """SELECT T1.open_channel, COUNT(T2.user_id) AS unhit_account_count FROM user_account AS T1 INNER
        JOIN ( SELECT DISTINCT T1.user_id, T1.open_channel FROM user_account AS T1 WHERE T1.user_id IN
        ( SELECT target_id FROM risk_blacklist WHERE target_type = 1 AND is_deleted = 0 ) GROUP BY
        T1.user_id, T1.open_channel ) AS T3 ON T1.open_channel = T3.open_channel WHERE T1.open_channel
        = T3.open_channel AND T1.user_id != T3.user_id GROUP BY T1.open_channel HAVING COUNT(DISTINCT
        CASE WHEN T1.user_id IN (SELECT target_id FROM risk_blacklist WHERE target_type = 1 AND
        is_deleted = 0) THEN T1.user_id END) > 0 AND COUNT(DISTINCT CASE WHEN T1.user_id NOT IN (SELECT
        target_id FROM risk_blacklist WHERE target_type = 1 AND is_deleted = 0) THEN T1.user_id END) >
        0 AND T1.is_deleted = 0 GROUP BY T1.open_channel""",
            BY_CHANNEL,
        ),
        (
            "持有人未被列入用户黑名单的人民币账户中，按开户渠道找出可用余额最高的所有账户，并列都保留。排除已删除的账户和黑名单记录，返回渠道、资金账号和余额。",
            """SELECT T1.open_channel, T1.account_no, T1.balance FROM user_account AS T1 LEFT JOIN
        risk_blacklist AS T2 ON T1.user_id = CAST(T2.target_id AS VARCHAR) AND T2.target_type = 1 WHERE
        T1.currency_code = 'CNY' AND T1.is_deleted = 0 AND T2.id IS NULL GROUP BY T1.open_channel,
        T1.account_no, T1.balance ORDER BY T1.open_channel, T1.balance DESC""",
            BY_RANK,
        ),
    ],
)
def test_wrong_drafts_go_through_normal_scope_binding_and_candidate_review(
    schema,
    database,
    question,
    draft,
    expected,
):
    model = Mock()
    generator = SQLGenerator(model, Mock(history_index=None), SQLGenerationChain(model))
    planning = prepare(question, schema, "mysql")
    assert planning.candidate is not None
    result = generator._validate_generation_result(
        {"status": "success", "sql": draft},
        "mysql",
        [t["table_name"] for t in schema["tables"]],
        [],
        schema_info=schema,
        user_query=question,
        planning=planning,
    )
    assert result["status"] == "success" and result["validation"]["valid"]
    assert result["sql"] == planning.candidate.sql and result["validation"]["candidate_feedback"]
    assert sorted(database.execute(result["sql"])) == expected
    model.invoke.assert_not_called()
