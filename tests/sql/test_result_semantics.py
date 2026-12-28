"""执行后的结果检查不重跑 SQL、不丢弃用户结果、不把风险历史用于示例。"""
import json
from decimal import Decimal
from unittest.mock import Mock

import pytest

from core.chain.sql_chain import SQLGenerationChain
from core.history.sqlite_client import SQLiteClient
from core.sql.generator import SQLGenerator
from core.sql.result_semantics import check_result_semantics


def check(question, rows, sql="SELECT id, name FROM people", **kwargs):
    return check_result_semantics(sql, "sqlite", question, rows, **kwargs)


@pytest.mark.parametrize(("question", "message"), [
    ("只给出一行", "一行"),
    ("最多返回 1 行", "上限"),
    ("整行去重", "重复行"),
    ("每个 id 只保留一行", "同一标识"),
])
def test_checks_apply_only_to_the_current_result(question, message):
    row = {"id": 1, "name": "sensitive"}
    assert not check(question, [])
    assert not check(question, [row])
    [note] = check(question, [row, dict(row)])
    assert message in note and "sensitive" not in note
    assert not check("输出明细。已有 SQL：" + question, [row, row])


def test_complete_rows_have_a_different_grain_from_entity_keys():
    rows = [{"id": 9, "name": "a"}, {"id": 9, "name": "b"}]
    assert check("每个 id 返回一行", rows)
    for question in ["去掉重复行", "每个 name 输出一行", "每位用户只返回一行", "最多1名，并列都保留", "查询近 1 天"]:
        assert not check(question, rows)
    assert not check("整行去重", [{"a": [1]}, {"a": [1]}])
    assert not check("整行去重", [{"a": 1}, {"b": 1}])
    assert check("只返回一行", rows[:1], truncated=True)
    assert not check("最多返回两列", rows[:1], truncated=True)


PAIR = ("SELECT COUNT(DISTINCT CASE WHEN visits > 0 THEN uid END) AS visitors, "
        "COUNT(DISTINCT CASE WHEN paid = 1 THEN uid END) AS buyers FROM visits")


def test_counts_must_be_comparable_and_bound_to_named_columns():
    text = "统计访客数和其中的购买人数"
    # 数据库驱动可以改变映射的键顺序和大小写。
    rows = [{"BUYERS": Decimal("30"), "VISITORS": Decimal("2")}]
    assert "子集" in check(text, rows, PAIR)[0]
    assert not check(text, [{"BUYERS": 1, "VISITORS": 2}], PAIR)
    assert not check(text, [{"BUYERS": Decimal("NaN"), "VISITORS": 2}], PAIR)
    assert not check(text, [{"BUYERS": "30", "VISITORS": "2"}], PAIR)
    assert not check(text, rows, PAIR.replace("1 THEN uid", "1 THEN order_id"))
    assert not check("统计访客数和其中的购买笔数", rows, PAIR)
    assert not check("统计访客数和购买人数", rows, PAIR)
    assert not check(text, rows, PAIR.replace(" AS buyers", ""))
    assert not check(text, rows, "SELECT * FROM t")
    assert not check(text, rows, "invalid (((")


def test_explicit_zero_fill_does_not_flag_nullable_dimensions():
    sql = "SELECT department, SUM(amount) AS total FROM sales GROUP BY department"
    assert check("没有数据填零", [{"department": 2, "total": None}], sql)
    assert not check("没有数据填零", [{"department": None, "total": 0}], sql)
    assert not check("没有数据留空", [{"department": 2, "total": None}], sql)


def test_execute_uses_bound_question_only_once_and_skips_example_promotion(tmp_path):
    db = SQLiteClient(str(tmp_path / "history.sqlite"))
    assert db.connect()
    try:
        db.execute_update("CREATE TABLE visits(uid INT, visits INT, paid INT)", raise_on_error=True)
        db.execute_update("INSERT INTO visits VALUES (1,1,1),(2,0,1)", raise_on_error=True)
        db.execute_query_limited = Mock(wraps=db.execute_query_limited)
        retriever = Mock()
        generator = SQLGenerator(None, retriever, SQLGenerationChain(None), db_client=db,
                                 config={"few_shot_enabled": True})
        added = []
        for i, question in enumerate(("统计访客数和其中的购买人数", "分别统计访客数和购买人数")):
            history = db.save_sql_history(question, PAIR, validation_status="success", session_id="s", sql_dialect="sqlite")
            added.append(history)
            result = generator.execute_sql(PAIR, history_id=history, allowed_tables=["visits"], allowed_schemas=[],
                                           user_query="不相关的问题", session_id="s")
            assert result["status"] == "success" and result["data"] == [{"visitors": 1, "buyers": 2}]
            assert db.execute_query_limited.call_count == i + 1
            saved = db.get_history_detail(history)
            preview = saved["execution_result"]
            if isinstance(preview, str):
                preview = json.loads(preview)
            if i == 0:
                assert result["semantic_warnings"] == preview["semantic_warnings"]
                assert "子集" in result["semantic_warnings"][0]
                retriever.add_history_record.assert_not_called()
                assert history not in {r["id"] for r in db.get_successful_history_for_few_shot()}
            else:
                assert "semantic_warnings" not in result
                retriever.add_history_record.assert_called_once()
                assert [r["id"] for r in db.get_successful_history_for_few_shot() if r["id"] in added] == [history]
    finally:
        db.close()


CODES = ("SELECT a.currency_code AS base_unit, b.currency_code AS event_unit "
         "FROM ledgers a JOIN entries b ON a.ref=b.ref")
MATCH = "只列双方币种一致的分录"
POSITIVE = "只看正金额退款明细"
AMOUNTS = "SELECT x.refund_amount AS value_paid FROM claims x"


def test_observed_currency_mismatch_binds_direct_columns_only():
    rows = [{"EVENT_UNIT": "GBP", "base_unit": " gbp "}, {"EVENT_UNIT": "USD", "base_unit": "EUR"}]
    assert check(MATCH, rows[:1], CODES) == []
    [note] = check(MATCH, rows, CODES, truncated=True)
    assert "币种" in note and "EUR" not in note and "USD" not in note
    for value in [None, 1, "", "not-a-code"]:
        assert not check(MATCH, [{"event_unit": value, "base_unit": "EUR"}], CODES)
    assert not check("不要求双方币种一致", rows, CODES)
    assert not check("是否双方币种一致，给出标记", rows, CODES)
    assert not check(MATCH, rows, CODES.replace("b.currency_code", "a.currency_code"))
    assert not check(MATCH, rows, CODES.replace("b.currency_code", "b.region_code"))
    assert not check(MATCH, rows, CODES.replace("JOIN", "LEFT JOIN"))
    assert not check(MATCH, [{"base_unit": "USD"}], CODES)


@pytest.mark.parametrize("sql", [AMOUNTS, AMOUNTS.replace("x.refund_amount", "SUM(x.refund_amount)")])
def test_positive_refund_warns_only_on_returned_nonpositive_values(sql):
    for value in [0, Decimal("-9347.25")]:
        [note] = check(POSITIVE, [{"VALUE_PAID": value}], sql)
        assert "退款" in note and "9347" not in note
    for value in [None, False, "0", Decimal("0.01"), float("-inf"), Decimal("NaN")]:
        assert not check(POSITIVE, [{"VALUE_PAID": value}], sql)


def test_grouped_positive_sum_keeps_empty_rows_and_complex_metrics_out_of_scope():
    sql = "SELECT area, SUM(refund_amount) AS total FROM claims GROUP BY area"
    rows = [{"total": 0, "area": "private"}]
    assert check("按区域汇总正金额退款", rows, sql)
    for text in ["按区域汇总退款", "汇总正金额退款，无退款也保留", "不只看正金额退款",
                 "只看正金额退款，显示抵消后的净金额"]:
        assert not check(text, rows, sql)
    for expr in ["SUM(charge)", "SUM(refund_amount)-SUM(charge)", "SUM(DISTINCT refund_amount)",
                 "COALESCE(SUM(refund_amount),0)", "COUNT(refund_amount)"]:
        assert not check(POSITIVE, rows, sql.replace("SUM(refund_amount)", expr))
    assert not check(POSITIVE, rows, sql.replace("claims", "(SELECT * FROM claims) c"))
    assert not check(POSITIVE, [], sql)
