"""交易规划只在角色、统计要求及方向足够明确时提供提示。"""

import pytest

from core.chain.flow_plan import flow_plan


@pytest.mark.parametrize(
    "role,question,old,new",
    [
        (
            "peer_groups",
            "未删且成功的流水按有无对方账号分两组，NULL或空串标为0，其他标为1，列出笔数和本金最大值。",
            "空串标为0",
            "空串标为1",
        ),
        (
            "absent_peer",
            "未删成功交易里，没有对方账号（NULL或空串）、实际金额与本金相等的有哪些？",
            "相等",
            "不相等",
        ),
        (
            "weighted_failure",
            "按支付渠道和流水币种列出失败的本金比例，用小数；包含全部状态，仅本金总额大于零，排除已删除流水。",
            "全部状态",
            "成功状态",
        ),
        (
            "preceding",
            "每个本方账号按交易币种分开，查未删除的成功交易中本笔本金比前一笔低的，按创建时间升序、交易单号升序。",
            "低",
            "高",
        ),
        (
            "paired_channels",
            "只看未删的成功转出，用本方账号找付款方、对方账号找收款方，双方必须匹配。按交易币种和开户渠道是否相同分组，同为1，不同为0，统计笔数和手续费。",
            "同为1",
            "同为0",
        ),
        (
            "listed_holder",
            "按交易币种看未删的流水总笔数与创建时间达到或晚于持有人的用户黑名单录入时间的笔数。不限状态，没有名单也算，忽略到期时间。",
            "没有名单也算",
            "仅限名单",
        ),
        (
            "no_incoming",
            "未删除资金账户有成功转出，但本方账号在任意币种没有成功转入流水，按交易币种统计转出笔数与手续费。",
            "任意币种",
            "同币种",
        ),
        (
            "missing_reverse",
            "未删成功转账支出未匹配到成功转账收入，交易币种相同且本金相等，本方账号与对方账号互换，不限时间。",
            "互换",
            "相同",
        ),
    ],
)
def test_flow_requires_explicit_direction_and_semantics(role, question, old, new):
    plan = flow_plan(question)
    assert getattr(plan, role) and len(plan.guidance()) == 1
    assert not flow_plan(question.replace(old, new)).guidance()
    assert not flow_plan("已有 SQL " + question).guidance()
