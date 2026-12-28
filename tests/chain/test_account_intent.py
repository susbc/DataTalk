"""同一限制在换词、换数值和改变否定范围后应有可辨别的计划。"""

import pytest

from core.chain.account_intent import AccountIntent, GroupRequirement, account_intent


@pytest.mark.parametrize("verb", ["开过", "办理过", "办过", "开立过", "有过", "出现过"])
def test_presence_and_absence_are_separate(verb):
    q = f"按渠道列出{verb}企业账户但从未{verb}个人账户的组合，统计全部未删除账户。"
    assert account_intent(q).qualifications == (
        GroupRequirement("账户类型", True, label="企业账户"),
        GroupRequirement("账户类型", False, label="个人账户"),
    )


@pytest.mark.parametrize(
    "condition", ["没有风险等级为8的记录", "风险等级代码8的记录一条也没有", "未出现过风险等级=8"]
)
def test_explicit_enum_value(condition):
    p = account_intent(f"各个限制场景中，哪些{condition}？黑名单排除已删记录。")
    assert p.qualifications == (GroupRequirement("风险等级", False, code="8"),)


def test_owner_role_and_anti_scope():
    p = account_intent(
        "用户类黑名单排除已删除记录，名下有未删除美元账户余额超过20.25的人不要，没开户也保留。"
    )
    assert p.exclude_owner and p.preserve_missing and not p.match_either_role
    assert p.currency == "美元" and p.minimum_exclusive == "20.25"


def test_equivalent_anti_scopes():
    positive = "没开过户也要包括。用户黑名单排除已删除记录。"
    left = account_intent(positive + "有未删除的人民币账户可用余额为正的就排除。")
    right = account_intent(positive + "留下没有任何未删除人民币账户可用余额大于零的人。")
    assert left.exclude_owner and left == right


def test_only_requested_matching_dimensions():
    p = account_intent(
        "非企业账户列出币种、开户渠道，再列同一币种的企业账户数，没有时填零。双方只取未删除的记录。"
    )
    assert p.peer_type == "企业账户" and p.shared_dimensions == ("币种",)


@pytest.mark.parametrize(
    "question",
    [
        "各渠道有个人户或者没有企业户，列全部未删除的账户数量。",
        "各渠道开立过企业账户并开立过个人账户，统计全部未删除账户。",
        "各渠道开立过企业账户但没开立过个人账户，只算企业账户的全部未删除账户数。",
        "按渠道列出开过企业账户、没开过个人账户的组合，不排除已删除的账户，求总数。",
        "已有 SQL 按渠道开过企业账户但没有个人账户，统计全部未删除账户数。",
        "一行显示两组的平均值，只返回差值，前者减后者。",
        "一行三列，依次是两组的平均值与后者减前者。",
        "从最早起逐日汇总事件，但不累计。",
        "每日显示截至昨天的累计笔数。",
        "非企业账户与企业账户的开户渠道不同，没有也要显示。双方未删除。",
        "用户类黑名单排除已删除记录，有未删除的人民币账户余额为正或没有开户的都要。",
        "用户黑名单排除已删除记录，只有未删除美元账户余额超过3万的人不要，没开户也保留。",
        "用户黑名单排除已删除记录，有未删除美元或人民币账户余额为正的人不要，没开户也保留。",
    ],
)
def test_no_speculation(question):
    assert account_intent(question) == AccountIntent()
