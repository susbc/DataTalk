"""只依据当前问句判断单位、保留方向和数值标记。"""

import pytest

from core.chain.metric_plan import metric_plan
from core.chain.output_plan import output_plan
from core.chain.semantic_terms import semantic_text
from core.chain.layer_plan import layer_plan
from core.chain.role_scope import role_plan


@pytest.mark.parametrize(
    "unit",
    [
        "返回小数，不换算成百分数",
        "不要转换为百分比，以小数表示",
        "按小数输出，不取整",
        "不转成百分率，保留为小数",
        "以小数返回，剔除已删除项",
    ],
)
def test_negation_is_limited_to_its_target(unit):
    assert metric_plan(f"赔付合计除以保费合计。{unit}").decimal_ratio


@pytest.mark.parametrize(
    "unit",
    [
        "不要按小数返回",
        "不用小数形式，按百分数展示",
        "小数与百分比各给一列",
        "保留两位小数",
        "保留二位小数",
        "保留2位小数",
        "保留２位小数",
        "不要转成百分比",
        "不保留小数",
        "返回小数然后取整",
    ],
)
def test_ambiguous_or_non_decimal_output_is_not_promoted(unit):
    assert not metric_plan(f"赔付合计除以保费合计。{unit}").decimal_ratio


@pytest.mark.parametrize(
    "question",
    [
        "按是否延期分两类，延期标为１，准时标为０。",
        "客户有无订单的标记，有返回1，无返回0。",
    ],
)
def test_numeric_label_is_not_a_join_request(question):
    plan = output_plan(question)
    assert plan.numeric_flag and not plan.keep_zero


@pytest.mark.parametrize(
    "question",
    [
        "有无退款，标记值用字符，记为1或记为0。",
        "有无下单分别记为10和记为01。",
        "延期记为1，准时记为0，返回文本标记。",
        "标志记为'0'和'1'。",
        "已有 SQL：按有无标记为0或标记为1。",
        "两类标志不记为0也不记为1。",
    ],
)
def test_leave_text_and_other_encodings_alone(question):
    assert not output_plan(question).numeric_flag


def test_semantic_roles_survive_normalization():
    q = "转账支出按收款人的账户风险级别、交易币种分组，用交易对手方账号匹配，计算不同付款人账号和转出本金。"
    assert role_plan(q).outgoing_recipient
    assert not role_plan(q.replace("收款人的账户", "付款账户")).outgoing_recipient
    assert "不超过15" in semantic_text("与最高分差距不高于 １５ 分")
    assert layer_plan("与组内最高评分的差值不大于 15 分").peak_gap
    assert not layer_plan("与组内最高评分的差值大于 15 分").peak_gap


def test_keep_zero_and_anti_join_are_distinct():
    zero = output_plan("分别列出两类合同命中的不同客户数，没有匹配时记为零。")
    absent = output_plan("只返回没有对应发票的合同。")
    assert zero.keep_zero and not zero.only_absent
    assert absent.only_absent and not absent.keep_zero
    assert not output_plan("不只返回没有对应发票的合同。").only_absent
    assert not output_plan("分别列出两类合同命中的不同客户数，必须匹配，未命中补0。").keep_zero
