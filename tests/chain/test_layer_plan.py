"""根据比较、门槛和去重要求选择统计层次。"""

import pytest

from core.chain.layer_plan import layer_plan


@pytest.mark.parametrize(
    "text,feature,marker",
    [
        ("每百人投诉数，用投诉总数乘100再除以到访总数。", "scaled_ratio", "100.0"),
        ("分班找出与组内最高分相差至多8分的考生。", "peak_gap", "PARTITION BY"),
        ("每个片区哪家店的营业额合计最高？并列都要。", "top_totals", "DENSE_RANK"),
        ("同一赛区中至少两次参赛的会员数、他们全部奖金合计。", "qualified_entities", "HAVING"),
        ("指标重复展示时仅保留一行。", "repeated_metrics", "DISTINCT"),
    ],
)
def test_plan_uses_the_requested_grain(text, feature, marker):
    plan = layer_plan(text)
    assert getattr(plan, feature)
    assert marker in "".join(plan.guidance())


@pytest.mark.parametrize(
    "text",
    [
        "给出所有场次的人均投诉总数。",
        "逐日算出每百人投诉总数乘100再除以到访总数。",
        "找出与组内最高分相差不超过5分的人，排除最高分。",
        "每个片区营业额合计最高的店，并列只取一家。",
        "同一赛区中至少两次参赛的会员数，不要求所有奖金合计。",
        "指标重复展示时仅保留一行，取最新。",
        "已有 SQL 中指标重复展示时仅保留一行。",
    ],
)
def test_no_inferred_layer_for_incompatible_requirements(text):
    assert not layer_plan(text).guidance()
