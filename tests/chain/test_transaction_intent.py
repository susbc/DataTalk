"""同义、否定和范围对照。"""

import pytest

from core.chain.transaction_intent import transaction_intent, TransactionIntent, transaction_check


@pytest.mark.parametrize(
    "question",
    [
        "按流水币种，求未被删除交易中的最低正手续费，免费也算在笔数里。",
        "排除已删流水。最小一笔大于零的手续费是多少？不收费的也计入交易总笔数，按交易币别汇总。",
        "在没被删除的交易里，最少收了多少？手续费大于0才参与极值，零手续费纳入全部交易笔数。按交易币种。",
    ],
)
def test_free_transactions_contribute_only_to_count(question):
    plan = transaction_intent(question)
    assert plan.keep_free and plan.positive_fee and plan.fee_extremum == "min"
    assert plan.event_currency


@pytest.mark.parametrize(
    "wording", ["未删除的流水", "排除已删除交易", "交易中已删除的不计", "交易没被删除"]
)
@pytest.mark.parametrize("scope", ["交易状态不限", "不分交易状态", "不限制状态", "全部状态"])
def test_count_ratio_synonyms(scope, wording):
    plan = transaction_intent(f"{wording}，按渠道统计充值笔数和失败率，分母包括{scope}。")
    assert plan.ratio_basis == "count" and plan.kind == "充值" and plan.status == "any"


@pytest.mark.parametrize(
    "suffix",
    [
        "只要成功和失败两类",
        "所有状态，非成功均算失败",
        "所有状态，失败或退款一起算",
        "所有状态，保留2位",
    ],
)
def test_other_status_denominator_or_rounding(suffix):
    assert not transaction_intent(f"统计未删除交易的失败率和总笔数，{suffix}。").ratio_basis


@pytest.mark.parametrize(
    "suffix",
    [
        "不排除已删除",
        "包括已删除记录",
        "只看已删除交易",
        "租户另外处理",
        "含已删交易",
        "请改为包含已删除流水",
        "使用已有SQL",
    ],
)
def test_dont_guess_active(suffix):
    assert transaction_intent(f"统计未删除账户的交易，{suffix}。") == TransactionIntent()


def test_roles_are_not_global():
    assert transaction_intent("未删除账户名下的交易都要统计").active_roles == ("owner",)
    assert transaction_intent("忽略已删除的交易和账户").active_roles == ("event", "owner")
    assert transaction_intent("交易与账户都排除已删除记录").active_roles == ("event", "owner")


@pytest.mark.parametrize("name", ["充值", "提现"])
def test_qualification_is_independent_of_output_group(name):
    q = f"找从来没有成功{name}的账户，无论什么币种，按支付渠道统计成功流水。排除已删交易和账户。"
    plan = transaction_intent(q)
    assert not plan.kind and plan.excluded_success == name
    assert not transaction_intent(q.replace("无论什么币种", "同一币种")).excluded_success


@pytest.mark.parametrize(
    "direction,expected", [("下降", "lt"), ("增加", "gt"), ("持平", ""), ("相等", "")]
)
def test_comparison_direction(direction, expected):
    q = f"每个账号按交易币种比较未删除成功流水，创建时间和单号按升序，平台交易单号对应的本金相较前一笔{direction}。"
    assert transaction_intent(q).comparison == expected
    assert not transaction_intent(q.replace("升序", "降序")).comparison


def test_ordinal_and_flag():
    q = "在每个资金账号和币种内，未删除成功交易按创建时间和交易单号升序，返回第一笔正手续费的序号。"
    assert transaction_intent(q).fee_ordinal == "first"
    assert transaction_intent(q.replace("第一笔", "最后一笔")).fee_ordinal == "last"
    assert not transaction_intent(q + "从0计数").fee_ordinal
    assert not transaction_intent(q.replace("成功", "未成功")).fee_ordinal


@pytest.mark.parametrize(
    "wording",
    [
        "未删除的成功交易，收费覆盖率用收取正手续费的笔数占总笔数的比例。",
        "已经删除的流水去掉。手续费大于零的笔数占所有交易笔数多少，按小数算。",
        "成功流水，只统计未删除的，正手续费的笔数与总笔数的比例。",
    ],
)
def test_conditional_fee_metric(wording):
    assert transaction_check(wording).ratio_basis == "charged"


@pytest.mark.parametrize("measure,slot", [("本金", "principal"), ("手续费", "fee")])
@pytest.mark.parametrize("direction,op", [("比上一笔高", "gt"), ("比前一笔低", "lt")])
def test_direction_and_measure_are_independent(measure, slot, direction, op):
    prefix = "账户按交易币种分析成功且未删除的交易，创建时间和交易单号升序。"
    check = transaction_check(prefix + measure + direction)
    assert check.prior_measure == slot and check.comparison == op
    assert not transaction_check(
        prefix + measure + direction + "，首笔也算，默认填0。"
    ).prior_measure


@pytest.mark.parametrize(
    "yes,no",
    [
        ("从未失败过", "当前渠道无失败"),
        ("一次也没有失败", "每天首次失败"),
    ],
)
def test_entity_scope_for_negative_status(yes, no):
    question = "各资金账户按交易币种统计全状态流水总数，任意币种都要检查，交易和账户均未删除。"
    assert transaction_check(yes + question).absent_status == "失败"
    assert not transaction_check(no + question).absent_status


def test_role_order_is_taken_from_attribute_request():
    query = "成功的转账支出，付款人按本方账号，收款人按对方账号，要求双方都匹配，流水和双方账户均未删除。"
    receiver = transaction_check(query + "按收款账户类型和付款账户类型分别统计。")
    assert receiver.paired_attribute == "type" and receiver.receiver_first
    sender = transaction_check(query + "按付款账户风险等级和收款账户风险等级汇总。")
    assert sender.paired_attribute == "risk" and not sender.receiver_first
    assert not transaction_check(query + "查看收款账户风险等级。").paired_attribute
