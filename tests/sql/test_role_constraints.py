"""自关联角色、非聚合键和筛选作用域的执行回归。"""
from contextlib import closing
import sqlite3

import pytest

from core.sql.generator import SQLGenerator

LOOKUP = """SELECT DISTINCT m.peer_wallet_no AS recipient, m.peer_wallet_no AS holder_id
FROM moves m WHERE m.kind=7 AND m.is_deleted=0
AND NOT EXISTS (SELECT 1 FROM moves x WHERE x.wallet_no=m.peer_wallet_no
                AND x.kind=7 AND x.is_deleted=0)
GROUP BY m.peer_wallet_no"""
ASK = "列出作为对方收到过转出款但自己没有转出过的钱包及持有人ID，只保留未删除的钱包和流水"
ANTI = """SELECT w.region, COUNT(DISTINCT w.wallet_no) FROM wallets w
JOIN moves m ON w.wallet_no=m.wallet_no
WHERE m.is_deleted=0 AND w.is_deleted=0
GROUP BY w.region HAVING COUNT(DISTINCT w.wallet_no)>0
AND w.wallet_no NOT IN (SELECT x.wallet_no FROM moves x WHERE x.kind=8 AND x.is_deleted=0)"""
FILTER = "只要有流水但从未退款的钱包，按地区统计不同钱包数，双方均未删除"


@pytest.fixture
def schema():
    labels = {
        "moves": {
            "wallet_no": "钱包编号", "peer_wallet_no": "对方钱包编号", "kind": "业务",
            "is_deleted": "删除状态 0-未删 1-已删",
        },
        "wallets": {
            "wallet_no": "钱包编号（唯一）", "holder_id": "持有人ID", "region": "地区",
            "is_deleted": "0-未删 1-已删",
        },
    }
    return {
        "tables": [dict(table_name=t) for t in labels],
        "columns": [
            dict(table_name=t, column_name=k, column_comment=label,
                 column_type="INT" if k in ("kind", "is_deleted") else "TEXT", is_nullable=False)
            for t, fields in labels.items() for k, label in fields.items()
        ],
    }


def validate(schema, sql, question, allowed=("moves", "wallets"), **settings):
    return SQLGenerator(None, None, None, config=settings)._validate_generation_result(
        dict(sql=sql, status="success"), "mysql", list(allowed), [],
        schema_info=schema, user_query=question,
    )


def test_owner_id_is_not_a_copy_of_another_role(schema):
    out = validate(schema, LOOKUP, ASK)
    assert out["validation"]["business_adjustments"] and out["validation"]["valid"]
    assert validate(schema, out["sql"], ASK)["sql"] == out["sql"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE wallets(wallet_no, holder_id, is_deleted);
            INSERT INTO wallets VALUES ('a', 'u1',0), ('b','u2',0), ('c','u3',1), ('d','u4',0);
            CREATE TABLE moves(wallet_no, peer_wallet_no, kind, is_deleted);
            INSERT INTO moves VALUES ('a','b',7,0),('a','b',7,0),('a','c',7,0),('a','d',7,0),
              ('d','a',7,0),('b','a',7,1),('a','unknown',7,0),('b','d',8,0);
        """)
        assert list(db.execute(out["sql"])) == [("b", "u2")]


@pytest.mark.parametrize("risk", ["scope", "shadow", "blocked", "unverified", "duplicate", "tenant", "type", "label",
                                  "relation", "partial", "other_role", "same_key", "incomplete-question", "not-unique"])
def test_counterparty_repair_requires_authorization_and_unambiguous_evidence(schema, risk):
    cols = schema["columns"]
    key = next(c for c in cols if c["table_name"] == "wallets" and c["column_name"] == "wallet_no")
    if risk == "unverified":
        cols[-1]["column_comment"] = None
    if risk == "duplicate":
        schema["tables"].append(dict(table_name="alternative"))
        cols.extend([dict(c, table_name="alternative") for c in cols if c["table_name"] == "wallets"])
    if risk == "tenant":
        cols.append(dict(table_name="moves", column_name="tenant_id"))
    if risk == "type":
        key["column_type"] = "INT"
    if risk == "label":
        cols[1]["column_comment"] = "观察编号"
    if risk == "relation":
        schema["relationships"] = [dict(from_table="moves", to_table="wallets")]
    if risk == "not-unique":
        key["column_comment"] = "钱包编号"
    query = ASK if risk != "incomplete-question" else "查询对方和编号"
    sql = {"other_role": LOOKUP.replace("x.wallet_no", "x.peer_wallet_no"),
           "same_key": LOOKUP.replace("peer_wallet_no", "wallet_no"),
           "shadow": LOOKUP.replace("moves m", "moves role_owner").replace("m.", "role_owner.")}.get(risk, LOOKUP)
    options = {"scope": {"sql_scope_enforcement": False}, "blocked": {"sql_blocked_tables": ["wallets"]},
               "partial": {"allowed": ["moves"]}}.get(risk, {})
    assert validate(schema, sql, query, **options)["sql"] == sql


def test_exclude_individuals_before_counting_by_region(schema):
    out = validate(schema, ANTI, FILTER)
    assert out["validation"]["valid"] and out["validation"]["business_adjustments"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE wallets(wallet_no,region,is_deleted);
            INSERT INTO wallets VALUES ('a','north',0), ('b','north',0), ('c','south',0);
            CREATE TABLE moves(wallet_no,kind,is_deleted);
            INSERT INTO moves VALUES ('a',7,0),('a',8,0),('b',7,0),('b',8,1),('c',8,0);
        """)
        assert list(db.execute(out["sql"])) == [("north", 1)]
    assert validate(schema, out["sql"], FILTER)["sql"] == out["sql"]


@pytest.mark.parametrize("risk", ["nullable", "already-grouped", "or", "correlated", "other-scope"])
def test_do_not_move_ambiguous_or_group_level_tests(schema, risk):
    sql = ANTI
    if risk == "nullable":
        schema["columns"][0]["is_nullable"] = True
    if risk == "already-grouped":
        sql = sql.replace("w.region", "w.wallet_no")
    if risk == "or":
        sql = sql.replace("AND w.wallet_no", "OR w.wallet_no")
    if risk == "correlated":
        sql = sql.replace("x.kind=8", "x.kind=m.kind")
    if risk == "other-scope":
        sql = sql.replace("SELECT x.wallet_no", "SELECT x.peer_wallet_no")
    assert validate(schema, sql, FILTER)["sql"] == sql
