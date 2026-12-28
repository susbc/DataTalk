"""问句只为有证据的业务约束置位，不依赖 SQL 生成或具体数据源。"""

from dataclasses import FrozenInstanceError

import pytest

from core.chain.business_intent import BusinessIntent


@pytest.mark.parametrize(
    "question",
    [
        "按下单日汇总付款金额减去全部退款，无退款的订单也计入。",
        "按订单创建日期统计，支付总额扣除退货款，未发生退款的单子照常纳入。",
    ],
)
def test_daily_net_preserves_unrefunded_orders_but_does_not_add_nonbuyers(question):
    intent = BusinessIntent.from_question(question)
    assert intent.net_refunds and intent.by_order_day
    assert intent.keep_unmatched and intent.include_unrefunded
    assert not intent.include_unpaid


@pytest.mark.parametrize(
    "question,nonbuyer",
    [
        ("把从未购买过的会员也列出，贡献补０。", True),
        ("保留没有下单的会员，贡献填零。", True),
        ("没有匹配数据的展馆也展示。", False),
        ("无明细的网点补零。", False),
    ],
)
def test_keep_unmatched_does_not_assume_a_missing_order_or_refund(question, nonbuyer):
    intent = BusinessIntent.from_question(question)
    assert intent.keep_unmatched and intent.include_unpaid is nonbuyer
    assert not intent.include_unrefunded


@pytest.mark.parametrize(
    "question,keep_ties,key",
    [
        ("参赛分数最高的都要，同分时一起返回。", True, ""),
        ("保留所有并列第一的球员。", True, ""),
        ("积分最高的同分时取球员编号最小的。", False, "球员"),
        ("找排名第一的选手，成绩相同按球员 ＩＤ 升序。", False, "球员"),
        ("积分最高的球员是谁？", False, ""),
    ],
)
def test_top_score_and_tie_breaker_are_independent(question, keep_ties, key):
    intent = BusinessIntent.from_question(question)
    assert intent.highest
    assert intent.keep_ties is keep_ties
    assert intent.smallest_key == key


@pytest.mark.parametrize(
    "question",
    [
        "同一币种的借款本金合计，剔除已删除合同。",
        "本金按币种一致的合同汇总，仅看未删除的借据。",
    ],
)
def test_amount_currency_and_deletion_synonyms(question):
    intent = BusinessIntent.from_question(question)
    assert intent.principal and intent.same_currency and intent.filter_deleted


@pytest.mark.parametrize(
    "question",
    [
        "按省统计下单人数，标注省份代码。",
        "每个省份有多少不同的下单用户？列出省份编码。",
    ],
)
def test_grouping_and_display_code_normalize_the_regional_level(question):
    intent = BusinessIntent.from_question(question)
    assert intent.per_region == intent.region_code == "省份"
    assert intent.distinct_buyers


def test_multiple_geographic_levels_do_not_imply_one_grouping_key():
    intent = BusinessIntent.from_question("按省份统计各个城市的订单量，标出城市代码。")
    assert intent.per_region == ""
    assert intent.region_code == "城市"
    assert not intent.distinct_buyers


@pytest.mark.parametrize(
    "question,attribute",
    [
        ("支付净额不扣除退款。", "net_refunds"),
        ("订单净额用退款金额减去支付金额。", "net_refunds"),
        ("不要按订单创建日期，按结算月。", "by_order_day"),
        ("未退款的单子不计入。", "include_unrefunded"),
        ("无订单会员无需保留。", "include_unpaid"),
        ("访客没有下单。里程补零。", "keep_unmatched"),
        ("不要过滤已删除的预约。", "filter_deleted"),
        ("实际到账金额，不含本金。", "principal"),
        ("允许跨币种，忽略原有的同币种限制。", "same_currency"),
        ("不要求同一币种。", "same_currency"),
        ("不要求币种一致。", "same_currency"),
        ("同分时不要全部列出。", "keep_ties"),
        ("同分时不要选运动员编号最小的。", "smallest_key"),
        ("成绩从低到高，显示最低分。", "highest"),
        ("购买人数不去重，按次数统计。", "distinct_buyers"),
    ],
)
def test_no_positive_constraint_from_unsupported_or_negated_request(question, attribute):
    assert not getattr(BusinessIntent.from_question(question), attribute)


def test_excluding_deleted_rows_is_not_a_request_to_include_them():
    assert BusinessIntent.from_question("不含已删除的预约。").filter_deleted


def test_no_retention_when_absence_is_explicitly_excluded():
    intent = BusinessIntent.from_question("没有下单的会员不要保留。")
    assert not intent.keep_unmatched and not intent.include_unpaid


@pytest.mark.parametrize("question", ["", "对已有 SQL 解释最高积分", "SELECT '保留所有并列第一'"])
def test_empty_or_sql_input_supplies_no_business_constraints(question):
    assert BusinessIntent.from_question(question) == BusinessIntent()


def test_intent_is_immutable_and_question_local():
    intent = BusinessIntent.from_question("请列出最高分。")
    assert intent.highest
    with pytest.raises(FrozenInstanceError):
        intent.highest = False
    assert not BusinessIntent.from_question("查看成绩。").highest
