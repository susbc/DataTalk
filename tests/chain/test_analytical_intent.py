"""语义条件的近义表达与最小反例。"""

import pytest

from core.chain.analytical_intent import AnalyticalIntent, analytical_intent


BASE = "同行比较，同一开户途径、同一币种的资金账户中找高于本户余额的最小余额，没有的留空值。"
CUMULATE = "各币种分别累积账户余额，按开户先后，同秒按资金帐号从小到大。"
DECREASE = "用户每日订单表对比前一个下单日，支付金额下降时给出差额。"
DAILY = "类目销售日表按品类统计日报天数、日均买家数和最高买家数，至少有三个不同日期。"
FLAG = "按用户流失标志分组，列每组流失编码和用户数。"
SHARE = "低风险账户金额在全部金额中的比重，以小数表示。"
REFUND = (
    "原始订单和退款流水按客户统计，退款订单数占所有订单的几成？同一单多笔只计一次，没退款的也列出。"
)


@pytest.mark.parametrize(
    "question,attr,value",
    [
        (BASE, "comparison", "higher"),
        (BASE.replace("高于", "少于").replace("最小", "最高"), "comparison", "lower"),
        (CUMULATE, "ordered_balance", True),
        (CUMULATE.replace("同秒", "同一时间"), "ordered_balance", True),
        (DECREASE, "day_change", "decrease"),
        (DECREASE.replace("下降", "减少"), "day_change", "decrease"),
        (DECREASE + "只看2025-03-01以后。", "day_change", "decrease"),
        (DECREASE.replace("下降", "增加").replace("前一个", "上个"), "day_change", "increase"),
        (DAILY, "minimum_days", 3),
        (DAILY.replace("至少有三个不同日期", "只有一天的品类不用列"), "minimum_days", 2),
        (DAILY.replace("至少有三个不同日期", "剔除只有一天的品类"), "minimum_days", 2),
        (
            DAILY.replace("至少有三个不同日期", "按不同日期统计，只有一个日期的品类剔除"),
            "minimum_days",
            2,
        ),
        (DAILY.replace("至少有三个不同日期", "只有一天的品类不要"), "minimum_days", 2),
        (FLAG, "raw_group", True),
        (SHARE, "amount_share", True),
        (REFUND, "refund_orders", True),
    ],
)
def test_concepts(question, attr, value):
    plan = analytical_intent(question)
    assert getattr(plan, attr) == value
    assert plan.guidance()


@pytest.mark.parametrize(
    "question",
    [
        "",
        "这是已有SQL，" + SHARE,
        "跨库查询。" + DAILY,
        BASE.replace("高于", "不高于"),
        BASE.replace("同一币种", "跨币种"),
        BASE.replace("没有的留空值", "未匹配不保留"),
        CUMULATE.replace("从小到大", "降序"),
        CUMULATE.replace("同秒", ""),
        CUMULATE + "不含本户",
        DECREASE + "按自然日顺序计算。",
        DECREASE + "再统计增长的情况。",
        DECREASE.replace("用户", "商品"),
        DECREASE + "以负数表示。",
        DECREASE + "当日减上个下单日。",
        DECREASE + "差额按本次－上次计算。",
        DECREASE + "没有上个下单日就按0计。",
        DECREASE + "首日的上次金额默认为零。",
        DAILY.replace("至少有三个不同日期", "日报天数不限"),
        DAILY.replace("至少有三个不同日期", "只有一天的也保留"),
        DAILY + "自然日补齐。",
        DAILY.replace("至少有三个不同日期", "只有一天的品类不要剔除"),
        DAILY.replace("至少有三个不同日期", "别去掉只有一天的品类"),
        DAILY.replace("至少有三个不同日期", "不要把只有一天的品类排除"),
        DAILY + "只有一天的也要保留。",
        FLAG + "再给出流失文字标签。",
        FLAG + "显示对应组名。",
        FLAG + "返回‘流失’和‘未流失’。",
        FLAG + '写为"已流失"或"未流失"。',
        SHARE + "按百分比。",
        SHARE + "取整数。",
        REFUND.replace("只计一次", "按次统计"),
    ],
)
def test_not_enough_evidence(question):
    assert analytical_intent(question) == AnalyticalIntent()


TIER = "资金账户的开户渠道相同、币种也相同，等额按同一档，找出更低一档的余额，最低档留空。"
GAP = "用户日汇总按上一次有下单的那天比较花费，两个下单日不要求连续，增加时多花了多少？"


def test_adjacent_tier_and_order_day_synonyms():
    assert analytical_intent(TIER).comparison == "lower"
    assert analytical_intent(TIER.replace("低", "高")).comparison == "higher"
    assert analytical_intent(GAP).day_change == "increase"
    assert analytical_intent(GAP.replace("增加时多", "下降时少")).day_change == "decrease"


@pytest.mark.parametrize(
    "question",
    [
        TIER.replace("更低", "更高"),
        TIER.replace("留空", "填0"),
        TIER.replace("同一档", "不同档"),
        TIER.replace("也相同", "须不同"),
        TIER.replace("留空", "不留空"),
        GAP + "不必算差额。",
        GAP.replace("不要求连续", "必须连续"),
        GAP.replace("不要求连续", "必须相邻"),
        TIER + "只保留匹配记录。",
        GAP.replace("增加时多", "增加时少"),
    ],
)
def test_reject_ambiguous_tiers_or_calendar_requirements(question):
    assert analytical_intent(question) == AnalyticalIntent()
