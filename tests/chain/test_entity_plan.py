from dataclasses import FrozenInstanceError

import pytest

from core.chain.entity_plan import entity_plan


@pytest.mark.parametrize(
    "q,role",
    [
        (
            "两两配对资金账号，账户类型不同、币种一致、开户渠道相同。双方未删，每对按字典序仅一次。",
            "account_pairs",
        ),
        (
            "用户黑名单按风险等级看名下账户不同支付渠道和失败笔数，没有账户、无流水均保留并补零，排除已删除。",
            "subject_activity",
        ),
        (
            "每笔退款按退款日期和用户注册城市的省编码分组，求下单当日和下单日之后金额，缺失补零。",
            "refund_buckets",
        ),
    ],
)
def test_specific_question_selects_one_immutable_plan(q, role):
    plan = entity_plan(q)
    assert getattr(plan, role)
    assert len(plan.guidance()) == 1
    with pytest.raises(FrozenInstanceError):
        setattr(plan, role, False)
    assert not entity_plan("已有 SQL：" + q).guidance()


@pytest.mark.parametrize(
    "text",
    [
        "列出未删除账户的不同支付渠道数量和失败笔数。",
        "账户类型不同、开户渠道相同、币种相同的资金账号每对按字典序仅一次。",
        "按退款日期比较下单当日和下单日之后的金额，缺失补零。",
        "按用户黑名单看风险等级和名下账户不同支付渠道及失败笔数，未删除，未开户与无流水一律不保留，为0。",
    ],
)
def test_ambiguous_requests_are_not_planned(text):
    assert not entity_plan(text).guidance()
