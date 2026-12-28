"""未匹配专门规划器时，分句级约束的正例、反例与优先级。"""

import pytest

from core.chain.semantic_plan import SemanticPlan
from core.chain.transaction_scope import transaction_scope


@pytest.mark.parametrize(
    "negative", ["从来没有失败", "没有一笔失败", "一笔都没有失败", "从未有过失败"]
)
def test_account_quantifiers(negative):
    q = f"查有过成功流水、{negative}的账号。"
    plan = transaction_scope(q)
    assert plan.history == (("成功", "some"), ("失败", "none"))
    assert "成功至少一笔" in plan.guidance()[0]


@pytest.mark.parametrize(
    "example",
    [
        "每种账户类型，没有成功流水时金额记零",
        "没有成功交易时，按账号补0",
        "按用户找出没有成功交易的账户",
        "把没有成功交易的账号排除在外，按渠道统计",
        "找出同币种没有成功交易的账号",
        "统计账号最近三天有没有成功流水",
        "查出没有成功流水、有过成功流水两类账号",
        "排除没有成功交易的账户",
        "不存在不成功交易的账户有哪些",
        "账户有一笔未成功交易",
    ],
)
def test_do_not_lift_to_entire_account(example):
    assert not transaction_scope(example).history


@pytest.mark.parametrize(
    "q,expected",
    [
        ("从未成功充值的账户的所有交易", (("成功充值", "none"),)),
        ("哪几个账号既成功充值过又成功取现过", (("成功充值", "some"), ("成功提现", "some"))),
        ("查过去一周从未成功提现的账户", ()),
        ("未成功充值的账号", ()),
        ("统计按币种从未成功充值的账户", ()),
        ("本月从未成功充值的账户", ()),
        ("所有交易里有过成功充值的账户", ()),
        ("查每人从未成功提现的账户", ()),
    ],
)
def test_type_and_status_as_one_condition(q, expected):
    assert transaction_scope(q).type_history == expected


@pytest.mark.parametrize(
    "name", ["交易并没有成功", "非成功流水", "未成功的交易", "交易状态不是成功"]
)
def test_non_success_is_broader_than_failure(name):
    p = transaction_scope(f"输出账号，条件为{name}")
    assert p.non_success and not p.history


@pytest.mark.parametrize(
    "q", ["剔除非成功交易", "未成功的交易仅限失败", "从未成功的交易账号", "没有非成功流水的账户"]
)
def test_non_success_boundaries(q):
    assert not transaction_scope(q).non_success


@pytest.mark.parametrize(
    "qualifier,expected",
    [
        ("转账收入和支出", ("支出", "收入")),
        ("转入款项", ("收入",)),
        ("转出款项", ("支出",)),
        ("转账支出，列出转入资金账号", ("支出",)),
        ("转账收入，列出转出资金账号", ("收入",)),
        ("转账的转入方和转出方", ()),
    ],
)
def test_roles_are_independent_of_direction(qualifier, expected):
    plan = transaction_scope(f"交易流水包括{qualifier}，匹配双方账户后列出收钱方和付钱方。")
    assert plan.roles == ("付款", "收款") and plan.directions == expected
    assert bool(plan.guidance()) == bool(expected)


@pytest.mark.parametrize(
    "q,field,result",
    [
        ("按账户货币分组看每个账号的交易情况", "currency", "资金账户"),
        ("按流水货币分组查每个账号的交易", "currency", "流水"),
        ("按交易币种与账户币种分组", "currency", ""),
        ("账户没有任何交易也要显示，笔数补零", "include_idle", True),
        ("排除无流水的账户，金额填零", "include_idle", False),
        ("查本金大于本方账户可用余额的单笔交易", "compare_balance", "可用余额"),
        ("账户的交易本金合计大于冻结余额", "compare_balance", ""),
        ("取各账号交易累计本金排名，并列同档、不跳号", "tiers", True),
        ("交易累计本金排名，同额时按账号排序，取前两档", "tiers", False),
        ("按账号列出交易中本金比上笔交易高的差额", "prior", True),
        ("交易比上一笔高的差额，首笔补零", "prior", False),
        ("交易按支付通道为GW-83过滤", "named_channel", True),
        ("按开户渠道为Abc查交易", "named_channel", False),
        ("成功流水里充值本金占总本金的比重", "weighted_share", True),
        ("统计交易总本金与手续费的比例", "weighted_share", False),
    ],
)
def test_separate_constraints(q, field, result):
    assert getattr(transaction_scope(q), field) == result


@pytest.mark.parametrize(
    "q",
    [
        "",
        "如何配置交易渠道GW_1",
        "改写SQL 查非成功流水",
        "SELECT * FROM 流水 WHERE 支付渠道='test'",
        "租户的非成功交易",
        "非成功订单有哪些",
        "不要使用上面的规则获取非成功交易",
    ],
)
def test_no_instructions_outside_supported_queries(q):
    assert not transaction_scope(q).guidance()


def test_fallback_only_when_specific_plan_is_silent():
    plan = SemanticPlan.from_question("按账户货币分组看每个账号的交易情况")
    assert plan.scope.guidance() and plan.guidance() == plan.scope.guidance()
    plan = SemanticPlan.from_question(
        "只查银联渠道（UP_A9）的未删除非成功交易，按账号、交易币种分组"
    )
    assert plan.transactions.channel_code and plan.scope.guidance()
    assert plan.transactions.guidance()[0] in plan.guidance()
    assert all(note not in plan.guidance() for note in plan.scope.guidance())


def test_do_not_repeat_outer_join_guidance():
    s = transaction_scope("没有流水的账户也要保留，列出交易数。")
    assert s.include_idle and s.guidance()
    assert not s.guidance(join_planned=True)


@pytest.mark.parametrize(
    "text",
    [
        "转账收入，付款人按对方账号，收款人用自身账号，双方账户都要匹配",
        "转账支出，收款方对应对方账号，付款方用本方资金账户",
    ],
)
def test_explicit_single_direction_role_mapping(text):
    s = transaction_scope(text)
    assert s.roles and s.directions
    assert s.role_bindings_given and not s.guidance()


def test_one_direction_not_enough_for_two_way_semantics():
    s = transaction_scope(
        "转账收入和支出，收入时付款人按对方账号，收款人用自身账号，双方账户都要匹配"
    )
    assert len(s.directions) == 2
    assert not s.role_bindings_given and s.guidance()


def test_no_redundant_hint_for_explicit_comparison():
    s = transaction_scope("列出账号和交易单号，交易状态不是成功。")
    assert s.non_success and s.explicit_status_comparison
    assert not s.guidance()


def test_mixed_history_must_not_be_reduced_to_a_single_type():
    p = transaction_scope("查有过成功流水但从未成功充值的资金账号。")
    assert not p.type_history
    assert not p.history


@pytest.mark.parametrize(
    "op",
    [
        "chronological",
        "holder_flag",
        "since_listing",
        "paired_channels",
        "excluded_success",
        "fee_ordinal",
        "fee_extremum",
        "ratio_basis",
    ],
)
def test_existing_scope_has_precedence_over_partial_hint(op):
    from dataclasses import replace

    plan = SemanticPlan.from_question("按流水货币分组查看账号的交易")
    assert plan.scope.guidance() and plan.guidance()
    v = getattr(plan.transactions, op)
    constrained = replace(plan.transactions, **{op: True if isinstance(v, bool) else "指定"})
    assert constrained.has_scoped_operation
    assert not replace(plan, transactions=constrained).guidance()
