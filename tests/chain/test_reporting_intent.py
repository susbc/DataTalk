"""统计对象、极值方向和时序限制独立表达。"""

import pytest

from core.chain.reporting_intent import ReportingIntent, reporting_intent


@pytest.mark.parametrize(
    "subject,extreme",
    [("最好的名次", "min"), ("最佳排位", "min"), ("最大值", "max"), ("历史峰值", "max")],
)
@pytest.mark.parametrize(
    "moment,occurrence", [("首次", "first"), ("第一次", "first"), ("最后一次", "last")]
)
def test_extreme_and_timestamp_are_independent(subject, extreme, moment, occurrence):
    plan = reporting_intent(f"各个门店{moment}达到{subject}的时间")
    assert (plan.extreme, plan.occurrence, plan.event_relation) == (
        extreme,
        occurrence,
        "at_extreme",
    )


@pytest.mark.parametrize("value,count", [("两", 2), ("三", 3), ("12", 12)])
def test_repeat_days_are_a_threshold(value, count):
    plan = reporting_intent(
        f"原始订单按下单日期算，同款商品跨日购买至少{value}天的买家人数，没人复购记零。"
    )
    assert plan.repeat_days == count and plan.date_key == "下单日期"


@pytest.mark.parametrize(
    "q",
    [
        "首次和最后一次达到最高值的时间",
        "第一次达到最佳名次后的第二次购买时间",
        "每天的最好名次和最早日期",
        "第一次达到最佳名次的日期，按历史快照",
        "用户下单日按原始订单的dt，跨日购买商品至少两次的买家人数，只算连续购买，没有则记零",
        "原始订单按下单日期算，同款商品跨日购买恰好三天的买家人数，没人复购记零。",
        "按用户原始订单算退款率，返回订单总数和退款订单数，多笔退款不去重，未退款的也要保留。",
        "原始订单里按买家算退款率，给总订单数和退款订单数，按订单去重，未退的不保留。",
        "按用户原始订单算退款率，退款金额去重，给订单总数和退款订单数，未退款用户也保留。",
        "每个类目销售日报的日均买家数，保留两位小数。",
        "销售日报的日均订单数和日均买家数，按城市统计。",
        "按买家原始订单查首次退款后创建时间不早于退款时刻的下一单，没下单的不用列。",
    ],
)
def test_no_ambiguous_intent(q):
    assert reporting_intent(q) == ReportingIntent()
