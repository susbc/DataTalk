"""以自建钱包与返利明细验证漏掉单个约束的纠错范围。"""

import sqlite3
from contextlib import closing

import pytest

from core.sql.constraint_repair import repair_constraints


@pytest.fixture
def catalog():
    model = {
        "purses": {"purse_id": "钱包编号", "unit": "钱包币种", "area": "大区", "enabled": "启用"},
        "events": {
            "event_id": "活动编号",
            "purse_id": "钱包编号",
            "unit": "交易币种",
            "action": "动作：7-充值 8-提现",
            "cost": "支出金额",
        },
        "rebates": {"line_id": "明细编号", "event_id": "活动编号", "value_paid": "返利金额"},
    }
    return {
        "tables": [{"table_name": table} for table in model],
        "columns": [
            dict(
                table_name=t,
                column_name=k,
                column_comment=v,
                column_type="TEXT" if k == "unit" else "INT",
                is_primary_key=i == 0,
            )
            for t, cols in model.items()
            for i, (k, v) in enumerate(cols.items())
        ],
    }


MONEY = """
    SELECT p.unit, COUNT(DISTINCT p.purse_id), SUM(e.cost)
    FROM purses p JOIN events e ON p.purse_id=e.purse_id
    WHERE e.action=7 AND p.enabled=1 GROUP BY p.unit
"""
MONEY_Q = "按钱包币种计算支出金额和钱包数，只统计同币种的充值。"
REBATES = """
    SELECT p.area, COUNT(DISTINCT p.purse_id), COUNT(DISTINCT e.event_id), SUM(r.value_paid)
    FROM purses p JOIN events e ON p.purse_id=e.purse_id
    JOIN rebates r ON e.event_id=r.event_id WHERE p.enabled=1 GROUP BY p.area
"""
REBATES_Q = "按大区汇总正金额返利，计算不同钱包数、不同活动数及返利总额。"


@pytest.mark.parametrize(
    "sql,question,expected",
    [
        (MONEY, MONEY_Q, [("EUR", 1, 25)]),
        (MONEY, "按钱包币种汇总充值支出，要求币种一致。", [("EUR", 1, 25)]),
        (REBATES, REBATES_Q, [(1, 1, 1, 18)]),
        (
            REBATES,
            "按大区统计返利金额大于零的明细，返回钱包数、活动数及返利总额。",
            [(1, 1, 1, 18)],
        ),
    ],
    ids=["match-currency", "require-equality", "positive-events", "positive-details"],
)
def test_correct_scope_preserves_all_qualifying_rows(catalog, sql, question, expected):
    fixed, notes = repair_constraints(sql, "sqlite", catalog, question)
    assert notes and repair_constraints(fixed, "sqlite", catalog, question) is None
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE purses(purse_id,unit,area,enabled);
            CREATE TABLE events(event_id,purse_id,unit,action,cost);
            CREATE TABLE rebates(line_id,event_id,value_paid);
            INSERT INTO purses VALUES (1,'EUR',1,1),(2,'USD',1,1),(3,'EUR',2,0);
            INSERT INTO events VALUES (10,1,'EUR',7,25),(11,1,'USD',7,33),
                (12,1,'EUR',8,50),(20,2,'EUR',7,40),(30,3,'EUR',7,100);
            INSERT INTO rebates VALUES (1,10,9),(2,10,9),(3,11,-3),
                (4,20,0),(5,20,NULL),(6,30,8);
        """)
        assert list(db.execute(sql)) != expected
        assert list(db.execute(fixed)) == expected


@pytest.mark.parametrize(
    "text",
    [
        "按钱包币种汇总充值支出，允许跨币种。",
        "按钱包币种汇总充值，不要求币种一致。",
        "匹配同币种的提现，汇总钱包支出。",
        "按钱包币种展示充值支出，只有提现要求币种一致。",
        "按钱包币种汇总，匹配同币种的充值和异币种的提现。",
        "按钱包币种汇总充值，是否匹配同币种仅作标记。",
        "按钱包币种汇总充值支出。",
        "按团队统计，要求币种一致。",
    ],
)
def test_no_currency_inference_from_display_or_other_roles(catalog, text):
    assert repair_constraints(MONEY, "mysql", catalog, text) is None


@pytest.mark.parametrize(
    "text",
    [
        "按大区汇总返利，筛选总额为正的地区。",
        "按大区汇总正金额支出和返利总额。",
        "只对返利总额统计正金额返利，钱包数统计全部钱包。",
        "按大区统计返利金额大于0.5的明细。",
        "按大区统计正金额返利以外的活动。",
        "不汇总正金额返利，零元也要算。",
        "统计正金额返利或补偿。",
        "按大区汇总正金额返利，但不同钱包数包括零金额明细。",
    ],
)
def test_no_amount_inference_from_aggregate_or_mixed_populations(catalog, text):
    assert repair_constraints(REBATES, "hive", catalog, text) is None


@pytest.mark.parametrize(
    "before,after",
    [
        ("JOIN", "LEFT JOIN"),
        ("e.purse_id", "e.purse_id AND p.unit=e.unit"),
        ("e.action=7", "e.action=7 AND e.unit='USD'"),
        ("e.action=7", "e.action=7 OR p.enabled=0"),
        ("e.action=7", "e.action=8"),
        ("SUM(e.cost)", "SUM(DISTINCT e.cost)"),
        ("DISTINCT p.purse_id", "p.purse_id"),
        ("p.unit", "e.unit"),
        ("GROUP BY p.unit", "GROUP BY p.unit LIMIT 1"),
        ("GROUP BY p.unit", "GROUP BY p.unit; SELECT 1"),
    ],
)
def test_constraints_are_not_overridden_or_applied_to_complex_queries(catalog, before, after):
    assert repair_constraints(MONEY.replace(before, after), "mysql", catalog, MONEY_Q) is None


@pytest.mark.parametrize(
    "predicate", ["r.value_paid>=0", "r.value_paid<0", "r.value_paid=0", "r.value_paid>7"]
)
def test_existing_refund_predicate_is_respected(catalog, predicate):
    sql = REBATES.replace("p.enabled=1", "p.enabled=1 AND " + predicate)
    assert repair_constraints(sql, "hive", catalog, REBATES_Q) is None


@pytest.mark.parametrize(
    "risk", ["composite", "tenant", "namespace", "ambiguous-currency", "text-amount"]
)
def test_insufficient_or_conflicting_metadata(catalog, risk):
    sql, question = MONEY, MONEY_Q
    if risk == "composite":
        next(c for c in catalog["columns"] if c["column_name"] == "area")["is_primary_key"] = True
    if risk == "tenant":
        catalog["columns"].append(dict(table_name="events", column_name="tenant_id"))
    if risk == "namespace":
        for t in catalog["tables"]:
            t["schema_name"] = "other" if t["table_name"] == "purses" else "main"
    if risk == "ambiguous-currency":
        catalog["columns"].append(
            dict(table_name="events", column_name="counter", column_comment="结算币种")
        )
    if risk == "text-amount":
        next(c for c in catalog["columns"] if c["column_name"] == "value_paid")["column_type"] = (
            "TEXT"
        )
        sql, question = REBATES, REBATES_Q
    assert repair_constraints(sql, "mysql", catalog, question) is None
