"""用非业务库的表名验证生成前的统计范围和来源选择。"""

import pytest

from core.chain.metric_plan import daily_order_source, metric_plan
from core.chain.prompts import IncrementalSQLQuery, _business_guidance
from core.chain.schema_prompt import schema_prompt
from core.chain.semantic_plan import SemanticPlan

QUESTION = "剔除每位顾客的首单日，计算各顾客的下单天数、订单量和实付金额。"
COLUMNS = {
    "client_key": ("STRING", "顾客编号"),
    "snapshot": ("DATE", "统计日期"),
    "initial": ("DATE", "首次下单日期"),
    "orders": ("BIGINT", "当天订单量"),
    "paid": ("DECIMAL(18, 2)", "当日实付金额"),
    "lifetime": ("DECIMAL(18, 2)", "累计实付金额"),
}


def catalog(name="customer_daily", fields=None):
    return {
        k: dict(table_name=name, column_name=k, column_comment=label, column_type=dtype)
        for k, (dtype, label) in (fields or COLUMNS).items()
    }


def test_identify_daily_grain_with_cumulative_distractor():
    rows = list(catalog().values()) + list(
        catalog("dashboard", {**COLUMNS, "city_code": ("STRING", "城市")}).values()
    )
    schema = schema_prompt([], rows, query=QUESTION)
    assert schema.daily_source
    assert str(schema).startswith("表 [customer_daily]")
    assert "initial:DATE" in schema.bounded(300)
    notes = _business_guidance(QUESTION, schema)
    assert "COUNT(DISTINCT" in notes and "历史累计值" in notes
    assert "customer_daily" not in notes and "snapshot" not in notes


def test_source_selection_respects_explicit_owner_and_ambiguous_candidates():
    a, b = catalog("ledger"), catalog("history")
    assert daily_order_source({"ledger": a, "history": b}) is None
    cols = list(a.values()) + list(b.values())
    schema = schema_prompt([], cols, query=QUESTION + "查 history。")
    assert not schema.daily_source
    assert "优先使用" not in _business_guidance(QUESTION, schema)
    assert "history" in str(schema).splitlines()[0]


@pytest.mark.parametrize("change", ["extra_key", "textual", "missing", "ambiguous", "other_entity"])
def test_no_daily_hint_for_unsupported_source(change):
    fields = COLUMNS.copy()
    if change == "extra_key":
        fields["store_id"] = ("STRING", "店铺ID")
    elif change == "textual":
        fields["orders"] = ("STRING", "当日订单数")
    elif change == "missing":
        del fields["initial"]
    elif change == "ambiguous":
        fields["secondary"] = fields["paid"]
    else:
        fields["client_key"] = ("STRING", "城市编码")
    assert daily_order_source({"x": catalog("x", fields)}) is None


@pytest.mark.parametrize("change", ["不剔除", "保留", "不必剔除", "只统计", "按商品剔除"])
def test_first_day_is_a_whole_day_exclusion_only_when_explicit(change):
    assert not metric_plan(QUESTION.replace("剔除", change)).after_first_day


def test_prior_sql_and_comments_are_not_planning_instructions():
    schema = schema_prompt([], list(catalog().values()), query="按月汇总")
    query = IncrementalSQLQuery("按月汇总。已有 SQL：SELECT 1 /*" + QUESTION + "*/")
    assert "首个下单日" not in _business_guidance(query, schema)
    assert not SemanticPlan.from_question(query).metrics.after_first_day


def test_plans_for_qualification_and_ratio_can_coexist():
    plan = SemanticPlan.from_question(
        "只看出现过退件的站点，汇总全部运单笔数，用运费总和除以货值总和，按小数返回。"
    )
    assert plan.group.qualify_all and plan.metrics.decimal_ratio
    text = "".join(plan.guidance())
    assert "HAVING" in text and "1.0 * SUM" in text


@pytest.mark.parametrize(
    "query",
    [
        "运费总和除以货值总和，按百分比返回。",
        "不要按小数返回运费总和除以货值总和。",
        "逐行计算运费除以货值的平均值，按小数返回。",
        "分别返回运费总和和货值总和，按小数返回。",
        "运费总和除以货值总和取整，按小数返回。",
    ],
)
def test_do_not_reinterpret_rounding_or_unrelated_sums(query):
    assert not metric_plan(query).decimal_ratio
