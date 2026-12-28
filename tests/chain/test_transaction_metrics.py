"""同一计量范围的改写，共用规划和校验。"""

import pytest

from core.chain.semantic_plan import SemanticPlan
from core.chain.semantic_terms import transaction_text
from core.chain.transaction_intent import transaction_check, transaction_intent


@pytest.mark.parametrize(
    "text", ["银联渠道（UP_A9）", "UP_A9(银联)", "银联，渠道编码为UP_A9", "银联通道(代码: UP_A9)"]
)
def test_explicit_channel_code(text):
    q = f"只查{text}的成功交易流水，忽略已删除记录"
    plan = transaction_intent(q)
    assert (plan.channel_label, plan.channel_code) == ("银联", "UP_A9")
    assert plan.guidance() and "UP_A9" not in str(plan.guidance())
    assert transaction_check(q).channel_code == "UP_A9"


@pytest.mark.parametrize(
    "text",
    [
        "银联渠道",
        "开户渠道是银联(up)",
        "非银联(up)",
        "银联(up)或支付宝(ali)",
        "排除银联(up)",
        "不限渠道，比如银联(up)",
        "银联(up)或银联(other)",
        "银联(a' OR 1=1)",
        "银联(a，b)",
        "银联渠道（测试）",
    ],
)
def test_dont_guess_channel(text):
    assert not transaction_intent(f"未删除成功交易，{text}").channel_code


@pytest.mark.parametrize("types", ["充值与提现", "取现加充值", "提现、充值", "充值和提现"])
def test_local_subset_and_population(types):
    q = f"按支付通道列未删除的所有成功交易本金合计、{types}的本金比重，分母是零时留空。"
    intent = transaction_intent(q)
    assert set(intent.principal_types) == {"充值", "提现"} and not intent.kind
    plan = SemanticPlan.from_question(q)
    assert intent.guidance() and intent.guidance()[0] in plan.guidance()


@pytest.mark.parametrize(
    "extra", ["保留2位", "按百分比", "只看充值", "各占几成", "只要笔数", "另列实际到账"]
)
def test_ambiguous_subset(extra):
    q = "未删除的所有成功流水本金总额、充值加提现本金的占比，分母为零留空。" + extra
    assert not transaction_intent(q).principal_types


@pytest.mark.parametrize(
    "text,limit",
    [
        ("前两档，同额算同一档", 2),
        ("前3位，保留并列", 3),
        ("前十名，不跳号", 10),
        ("前2位，不保留并列", 0),
        ("前两位与前三名，并列保留", 0),
        ("前3名，打破并列", 0),
        ("后两位，并列保留", 0),
        ("前2名，金额相同按账号升序", 0),
    ],
)
def test_dense_cutoff(text, limit):
    assert transaction_intent("按交易币种取各个账号手续费合计" + text).rank_limit == limit


def test_do_not_infer_party_from_transaction_position():
    q = transaction_text("转帐收入由本端账号收款，本方是收款端，付款端是对手方账号")
    assert q == "转账收入由本方账号收款,本方是收款方,付款方是对方账号"


@pytest.mark.parametrize(
    "extra", ["正手续费笔数和占比", "手续费大于0的笔数、比例", "收费次数及比例"]
)
def test_keep_separate_numerator(extra):
    q = "未删除交易，逐组统计总笔数、正手续费的" + extra
    assert transaction_check(q).separate_numerator


@pytest.mark.parametrize(
    "limit,expected",
    [
        ("头两档", 2),
        ("头三个名次", 3),
        ("前四位", 4),
        ("排除头两名", 0),
        ("倒数头两档", 0),
        ("头三笔", 0),
    ],
)
def test_dense_rank_head_and_boundaries(limit, expected):
    q = f"未删交易，按账号本金总和排名，并列不跳号，{limit}"
    assert transaction_intent(q).rank_limit == expected


@pytest.mark.parametrize(
    "extra",
    [
        "排除充值流水",
        "非充值清单",
        "充值记录或红包",
        "充值流水之外",
        "各类交易，包括充值流水",
        "不分类型，充值清单仅作参考",
    ],
)
def test_detail_type_is_not_a_mention(extra):
    assert not transaction_check(f"未删除交易，交易状态不限，{extra}，列交易单号").detail_kind


@pytest.mark.parametrize(
    "extra", ["另列成功笔数", "单列成功笔数", "保留两位", "按百分比", "仅看成功交易"]
)
def test_success_share_exclusions(extra):
    q = f"未删除交易，按渠道列总笔数和成功笔数占全部笔数的比例，{extra}"
    assert not transaction_check(q).explicit_count_share
