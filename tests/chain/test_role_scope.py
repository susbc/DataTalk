from dataclasses import FrozenInstanceError

import pytest
from core.chain.role_scope import role_plan


@pytest.mark.parametrize(
    "question",
    [
        "按收款方统计转账收入和支出。",
        "成功充值发生在同日即可，允许不同币种。",
        "仅列退款未找到原订单的情况。",
        "对象类型为3时按对象编号查找账户，只保留匹配。",
        "已有 SQL，查找同一买家退款当天其他订单号，不重复且订单号不同。",
    ],
)
def test_weak_or_negative_request_has_no_special_guidance(question):
    assert role_plan(question).guidance() == []


def test_immutable_role_plan_and_independent_notes():
    plan = role_plan(
        "找出本账号同一自然日同币种成功充值之外的非充值交易，每笔只列一次，流水未删除。"
    )
    assert plan.paired_events and "EXISTS" in plan.guidance()[0]
    plan.guidance().clear()
    assert len(plan.guidance()) == 1
    with pytest.raises(FrozenInstanceError):
        plan.paired_events = False
