"""用合成台账和内存数据验证明细聚合、空匹配及日期口径。"""

import sqlite3

import pytest

from core.sql.detail_repair import repair_detail
from core.sql.generator import SQLGenerator


@pytest.fixture
def catalog():
    fields = {
        "pools": {
            "pool_id": ("INT", "账户池编号"),
            "segment": ("TEXT", "业务分区"),
            "currency_code": ("TEXT", "账户币种"),
            "dt": ("DATE", "开户日期"),
            "opened_time": ("DATETIME", "开户时间"),
        },
        "postings": {
            "pool_id": ("INT", "账户池编号"),
            "entry_id": ("INT", "分录编号"),
            "currency_code": ("TEXT", "交易币种"),
            "direction": ("INT", "方向 1-追加，2-提取"),
            "phase": ("INT", "进度 3-确认，4-撤销"),
            "capital": ("DECIMAL(12,2)", "交易本金"),
            "received": ("DECIMAL(12,2)", "实际到账金额"),
            "charged": ("DECIMAL(12,2)", "实际扣减金额"),
            "dt": ("DATE", "分录日期"),
            "posted_time": ("DATETIME", "分录时间"),
        },
    }
    return {
        "tables": [{"table_name": table} for table in fields],
        "columns": [
            {
                "table_name": table,
                "column_name": col,
                "column_type": kind,
                "column_comment": title,
                "is_primary_key": (table, col) in {("pools", "pool_id"), ("postings", "entry_id")},
            }
            for table, cols in fields.items()
            for col, (kind, title) in cols.items()
        ],
    }


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE pools(pool_id, segment, currency_code, dt, opened_time);
        INSERT INTO pools VALUES
          (1,'A','EUR','2025-04-01','2025-04-01 11:00:00'),
          (2,'A','EUR','2025-04-01','2025-04-01 12:00:00'),
          (3,'A','USD','2025-04-01','2025-04-01 16:00:00'),
          (4,'B','JPY','2025-04-02','2025-04-02 02:00:00'),
          (5,'C','EUR','2025-04-01','2025-04-01 17:00:00');
        CREATE TABLE postings(pool_id, entry_id, currency_code, direction, phase, capital,
                              received, charged, dt, posted_time);
        INSERT INTO postings VALUES
          (1,11,'USD',1,3,25,24,0,'2025-04-01','2025-04-01 15:00:00'),
          (1,12,'EUR',2,3,10,0,12,'2025-04-03','2025-04-03 08:00:00'),
          (2,21,'USD',1,3,20,19,0,'2025-04-01','2025-04-01 17:00:00'),
          (2,22,'USD',1,4,80,75,0,'2025-04-01','2025-04-01 20:00:00'),
          (4,41,'GBP',2,3,0,0,3,'2025-04-04','2025-04-04 07:00:00'),
          (5,51,'EUR',2,4,40,0,41,'2025-04-05','2025-04-05 01:00:00');
    """)
    yield conn
    conn.close()


def _validate(sql, question, catalog, dialect="mysql", **options):
    return SQLGenerator(None, None, None)._validate_generation_result(
        {"status": "success", "sql": sql, "raw_response": sql},
        dialect,
        ["pools", "postings"],
        [],
        schema_info=catalog,
        user_query=question,
        **options,
    )


def _adjusted(sql, question, catalog, dialect="mysql"):
    result = _validate(sql, question, catalog, dialect)
    assert result["status"] == "success", result["validation"]
    assert result["validation"]["valid"] and not result["validation"]["errors"]
    assert result["raw_response"] == sql and result["sql"] != sql
    assert result["validation"]["business_adjustments"]
    assert repair_detail(result["sql"], dialect, catalog, question) is None
    return result["sql"]


FLOW = """
    SELECT p.currency_code, SUM(CASE WHEN e.direction=1 THEN e.received ELSE 0 END) AS added,
           SUM(CASE WHEN e.direction=2 THEN e.charged ELSE 0 END) AS withdrawn
    FROM pools p LEFT JOIN postings e ON p.pool_id=e.pool_id AND e.phase=3
    GROUP BY p.currency_code ORDER BY p.currency_code
"""
FLOW_Q = "只列有确认分录的交易币种，汇总追加和提取的交易本金"
NET = """
    SELECT p.segment,
      COALESCE(SUM(CASE WHEN e.direction=1 AND e.phase=3 THEN e.capital ELSE 0 END),0) -
      COALESCE(SUM(CASE WHEN e.direction=2 AND e.phase=3 THEN e.capital ELSE 0 END),0) AS delta
    FROM pools p LEFT JOIN postings e ON p.pool_id=e.pool_id AND p.segment=e.segment
    WHERE p.pool_id>0 GROUP BY p.segment ORDER BY p.segment
"""
NET_Q = "按分区统计本金净额，只列有确认追加或确认提取的组合"
MISSING = """
    SELECT p.segment, COUNT(*) AS total,
      SUM(CASE WHEN e.pool_id IS NULL THEN 1 ELSE 0 END) AS absent,
      SUM(CASE WHEN e.pool_id IS NOT NULL THEN 1 ELSE 0 END) AS present
    FROM pools p LEFT JOIN postings e ON p.pool_id=e.pool_id
    GROUP BY p.segment ORDER BY p.segment
"""
MISSING_Q = "按分区统计总行数和其中未匹配的行数"
FIRST = """
    SELECT p.pool_id, p.dt, MIN(e.posted_time) AS first_day
    FROM pools p JOIN postings e ON p.pool_id=e.pool_id
    WHERE e.posted_time>p.dt GROUP BY p.pool_id,p.dt
"""
FIRST_Q = "按各自的 dt 比较，哪些池在开户日之后才首次记账"
SAME_DAY = """
    SELECT p.opened_time, COUNT(*) AS entries
    FROM pools p JOIN postings e ON p.pool_id=e.pool_id
    WHERE DATE(p.opened_time)=DATE(e.posted_time) AND e.phase=3
    GROUP BY p.opened_time
"""
SAME_DAY_Q = "忽略时分秒，按开户日期统计当天确认的分录数"


def test_principal_and_transaction_currency_are_repaired_together(db, catalog):
    sql = _adjusted(FLOW, FLOW_Q, catalog)
    assert list(db.execute(sql)) == [("EUR", 0, 10), ("GBP", 0, 0), ("USD", 45, 0)]
    assert "p.currency_code" not in sql


def test_transaction_currency_keeps_explicit_actual_amounts(db, catalog):
    sql = _adjusted(FLOW, "只列有确认分录的交易币种，汇总实际到账和实际扣减", catalog)
    assert list(db.execute(sql)) == [("EUR", 0, 12), ("GBP", 0, 3), ("USD", 43, 0)]


def test_principal_only_preserves_outer_join_and_original_currency(db, catalog):
    sql = _adjusted(FLOW, "按账户币种汇总追加和提取的交易本金", catalog)
    assert list(db.execute(sql)) == [("EUR", 45, 10), ("JPY", 0, 0), ("USD", 0, 0)]


def test_net_scope_repairs_bad_dimension_and_filters_by_event_not_amount(db, catalog):
    original = _validate(NET, NET_Q, catalog, allow_adjustment=False)
    assert original["status"] == "error" and "e.segment" in original["error"]
    sql = _adjusted(NET, NET_Q, catalog)
    assert list(db.execute(sql)) == [("A", 35), ("B", 0)]
    assert "e.segment" not in sql
    # 不得为了限定分项丢弃原始 WHERE。
    assert list(db.execute(_adjusted(NET.replace(">0", ">1"), NET_Q, catalog))) == [
        ("A", 20),
        ("B", 0),
    ]


def test_net_scope_and_principal_repair_are_revalidated_together(db, catalog):
    raw = NET.replace("e.capital", "e.received", 1).replace("e.capital", "e.charged")
    question = NET_Q.replace("本金", "交易本金")
    sql = _adjusted(raw, question, catalog)
    assert list(db.execute(sql)) == [("A", 35), ("B", 0)]
    assert sql.count("e.capital") == 2


def test_failed_revalidation_keeps_original_when_another_column_is_missing(catalog):
    raw = NET.replace("p.pool_id>0", "p.unknown_id>0")
    original = _validate(raw, NET_Q, catalog, allow_adjustment=False)
    result = _validate(raw, NET_Q, catalog)
    assert result["status"] == "error" and result["sql"] == raw
    assert result["validation"]["errors"] == original["validation"]["errors"]
    assert "business_adjustments" not in result["validation"]


def test_unmatched_only_drops_complement_and_keeps_null_extended_row(db, catalog):
    sql = _adjusted(MISSING, MISSING_Q, catalog, "sqlite")
    assert list(db.execute(sql)) == [("A", 5, 1), ("B", 1, 0), ("C", 1, 0)]


def test_first_occurrence_compares_minimum_of_all_days(db, catalog):
    sql = _adjusted(FIRST, FIRST_Q, catalog, "hive")
    assert sorted(db.execute(sql)) == [
        (4, "2025-04-02", "2025-04-04"),
        (5, "2025-04-01", "2025-04-05"),
    ]


def test_day_projection_and_group_merge_distinct_times_keep_filter(db, catalog):
    sql = _adjusted(SAME_DAY, SAME_DAY_Q, catalog)
    assert list(db.execute(sql)) == [("2025-04-01", 2)]


@pytest.mark.parametrize(
    "sql,question",
    [
        (FLOW, "按账户币种汇总实际到账和手续费，不含交易本金"),
        (FLOW, "不含交易本金，汇总其它费用"),
        (FLOW, "不汇总交易本金，只列其它指标"),
        (FLOW, "按账户币种和交易币种列出已有未删除流水"),
        (FLOW, "按交易币种也要列出没有流水的币种"),
        (
            FLOW.replace("AND e.phase=3", "AND e.currency_code=p.currency_code"),
            "只列有交易币种的分录",
        ),
        (NET, "统计本金净额，含无分录分区"),
        (NET.replace("e.phase=3", "e.phase=4"), NET_Q),
        (NET.replace("e.direction=2", "e.direction=1"), NET_Q),
        (NET.replace("e.direction=2", "e.direction<>1"), NET_Q),
        (NET.replace("e.segment", "e.phase"), NET_Q),
        (
            NET.replace("p.segment,", "p.segment, COUNT(*) AS all_rows,"),
            NET_Q + "，还需全部明细行数",
        ),
        (MISSING, MISSING_Q + "，以及匹配成功的行数"),
        (MISSING, MISSING_Q + "、匹配成功的会员数"),
        (MISSING, MISSING_Q + "，再列出能匹配到的会员数"),
        (MISSING, MISSING_Q + "，也要给出已匹配的行数"),
        (MISSING.replace("COUNT(*)", "COUNT(e.pool_id)"), MISSING_Q),
        (MISSING.replace("ORDER BY p.segment", "ORDER BY present"), MISSING_Q),
        (MISSING.replace("e.pool_id IS NOT NULL", "e.entry_id IS NOT NULL"), MISSING_Q),
        (MISSING.replace("THEN 1 ELSE", "THEN 2 ELSE"), MISSING_Q),
        (FIRST, "开户日之后的首次记账时间"),
        (FIRST.replace("JOIN", "LEFT JOIN"), FIRST_Q),
        (FIRST.replace("e.posted_time>p.dt", "e.posted_time>p.dt AND e.phase=3"), FIRST_Q),
        (SAME_DAY, "按完整开户时间统计同日期分录数"),
        (SAME_DAY, "不要忽略时分秒"),
        (SAME_DAY + " ORDER BY p.opened_time", SAME_DAY_Q),
        (SAME_DAY.replace("DATE(e.posted_time)", "e.dt"), SAME_DAY_Q),
        (FLOW + " LIMIT 1", FLOW_Q),
        (FLOW.replace("AND e.phase", "OR e.phase"), FLOW_Q),
    ],
    ids=[
        "actual-receipts",
        "exclude-principal",
        "negated-sum",
        "both-currencies",
        "keep-empty-currencies",
        "currency-join",
        "include-empty-groups",
        "wrong-phase",
        "identical-predicates",
        "non-equality",
        "different-join-key",
        "additional-row-count",
        "explicit-success",
        "explicit-success-entity",
        "also-count-matches",
        "explicit-matches",
        "nullable-total",
        "order-by-extra-count",
        "different-null-test",
        "weighted-count",
        "first-after-cutoff",
        "outer-calendar-join",
        "additional-date-filter",
        "full-time",
        "negated-day",
        "order-by-timestamp",
        "asymmetric-date",
        "limited",
        "disjunction",
    ],
)
def test_no_repair_without_clear_sql_and_question_evidence(catalog, sql, question):
    assert repair_detail(sql, "mysql", catalog, question) is None


def test_no_first_day_inference_without_both_calendar_columns(catalog):
    catalog["columns"] = [
        c for c in catalog["columns"] if (c["table_name"], c["column_name"]) != ("postings", "dt")
    ]
    assert repair_detail(FIRST, "hive", catalog, FIRST_Q) is None


def test_duplicate_metadata_disables_adjustment(catalog):
    catalog["columns"].append(catalog["columns"][0].copy())
    assert repair_detail(FLOW, "mysql", catalog, FLOW_Q) is None


@pytest.mark.parametrize("risk", ["composite", "tenant", "ambiguous-enum", "valid-on"])
def test_no_net_repair_without_proven_unique_key_and_invalid_dimension(catalog, risk):
    fields = {(c["table_name"], c["column_name"]): c for c in catalog["columns"]}
    if risk == "composite":
        fields["pools", "segment"]["is_primary_key"] = True
    if risk == "tenant":
        catalog["columns"].append({"table_name": "pools", "column_name": "tenant_id"})
    if risk == "ambiguous-enum":
        fields["postings", "phase"]["column_comment"] = "3-确认，4-确认"
    if risk == "valid-on":
        catalog["columns"].append({"table_name": "postings", "column_name": "segment"})
    result = _validate(NET, NET_Q, catalog)
    assert result["sql"] == NET and "business_adjustments" not in result["validation"]
    assert result["status"] == ("success" if risk == "valid-on" else "error")


@pytest.mark.parametrize("risk", ["ambiguous", "different-type", "unlabelled"])
def test_no_principal_inference_from_weak_metadata(catalog, risk):
    capital = next(c for c in catalog["columns"] if c["column_name"] == "capital")
    if risk == "ambiguous":
        catalog["columns"].append(dict(capital, column_name="secondary"))
    if risk == "different-type":
        capital["column_type"] = "TEXT"
    if risk == "unlabelled":
        capital["column_comment"] = ""
    assert repair_detail(FLOW, "mysql", catalog, "按账户币种汇总交易本金") is None


DEPOSIT = """
    SELECT p.pool_id,
           COALESCE(SUM(CASE WHEN e.direction=1 AND e.phase=3 THEN e.received ELSE 0 END),0) AS deposits
    FROM pools p LEFT JOIN postings e ON p.pool_id=e.pool_id
    GROUP BY p.pool_id ORDER BY p.pool_id
"""


def _deposit_metadata(catalog):
    direction = next(c for c in catalog["columns"] if c["column_name"] == "direction")
    direction["column_comment"] = "类别 1-充值，2-提现"


def test_deposit_principal_total_keeps_direction_confirmation_and_empty_rows(db, catalog):
    _deposit_metadata(catalog)
    question = "按资金池列出确认充值的本金总额，无匹配也要展示，金额用零补齐。"
    sql = _adjusted(DEPOSIT, question, catalog)
    assert list(db.execute(DEPOSIT))[:2] == [(1, 24), (2, 19)]
    assert list(db.execute(sql)) == [(1, 25), (2, 20), (3, 0), (4, 0), (5, 0)]


def test_principal_and_optional_detail_filters_are_repaired_together(db, catalog):
    _deposit_metadata(catalog)
    for name in ("pools", "postings"):
        catalog["columns"].append(
            dict(
                table_name=name,
                column_name="is_deleted",
                column_type="INT",
                column_comment="逻辑删除 0-未删 1-已删",
            )
        )
        db.execute(f"ALTER TABLE {name} ADD COLUMN is_deleted INT DEFAULT 0")
    db.execute("UPDATE postings SET is_deleted=1 WHERE pool_id=2")
    db.execute("UPDATE pools SET is_deleted=1 WHERE pool_id=4")
    raw = DEPOSIT.replace("GROUP BY", "WHERE p.is_deleted=0 AND e.is_deleted=0 GROUP BY")
    question = "按资金池统计确认充值的本金总额，双方都排除逻辑删除。无匹配也要展示，记零。"
    result = _validate(raw, question, catalog)
    assert result["raw_response"] == raw and result["validation"]["valid"]
    assert len(result["validation"]["business_adjustments"]) == 2
    assert list(db.execute(result["sql"])) == [(1, 25), (2, 0), (3, 0), (5, 0)]
    again = _validate(result["sql"], question, catalog)
    assert again["sql"] == result["sql"] and "business_adjustments" not in again["validation"]


@pytest.mark.parametrize(
    "question",
    [
        "按资金池统计确认充值的实际到账总额，不需要充值的本金总额。",
        "仅看充值手续费总额，不包括充值的本金。",
        "不要统计充值的本金总额。",
        "无需计算充值的本金总额。",
        "汇总充值的本金以外的项目。",
    ],
)
def test_deposit_wording_alone_cannot_switch_actual_receipts_to_principal(catalog, question):
    _deposit_metadata(catalog)
    assert repair_detail(DEPOSIT, "mysql", catalog, question) is None


@pytest.mark.parametrize("question", ["充值的本金总额和提现的费用总额", "只统计提现的本金总额"])
def test_mixed_or_single_direction_does_not_replace_two_amounts(catalog, question):
    _deposit_metadata(catalog)
    assert repair_detail(FLOW, "mysql", catalog, question) is None


def test_both_directions_can_explicitly_request_principal(db, catalog):
    _deposit_metadata(catalog)
    sql = _adjusted(FLOW, "按账户币种汇总充值和提现的本金总额。", catalog)
    assert list(db.execute(sql)) == [("EUR", 45, 10), ("JPY", 0, 0), ("USD", 0, 0)]
