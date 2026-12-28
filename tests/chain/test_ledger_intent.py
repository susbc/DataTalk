"""同义词不改变业务角色，反向、取反或额外范围则要改变规划。"""

import pytest

from core.chain.ledger_intent import LedgerIntent, ledger_intent

ACTIVITY = (
    "未删除的资金账号按账户类型和币种分三组，发生过成功交易的、有交易但未曾成功的、"
    "从未发生过交易的分别有多少账户？只用未删除流水。"
)
NO_FAILURE = (
    "只统计有交易、从未失败的资金账户。只要任意币种失败过就排除整户。"
    "账户和流水均未删除，按开户渠道和流水币种列去重账号数、所有状态的流水笔数。"
)
PAIR = (
    "按付款人风险等级、收款人风险等级、交易币种汇总成功转出本金。"
    "本方和对方两端账户都能匹配才算，账户和流水都未删除。"
)
BOTH = (
    "核对成功转账，支出本方是付款，收入本方是收款，另一端看对方。双方账户都必须匹配。"
    "未删除账户和流水，按付款方用户ID、收款方用户ID、交易币种汇总支出本金减收入本金，单边也保留。"
)
OUTER = (
    "每个未删账户报成功转账支出笔数和去重对方账号数。对方为NULL或空串不计人数，"
    "无转出的填零，流水要排除已删除项。"
)


@pytest.mark.parametrize(
    "text",
    [
        ACTIVITY,
        ACTIVITY.replace("未曾成功", "一次都没成功"),
        ACTIVITY.replace("未曾成功", "没有成功过").replace("资金账号", "资金账户"),
    ],
)
def test_account_buckets(text):
    assert ledger_intent(text).partition_status == "成功"
    assert "MAX(" in ledger_intent(text).guidance()[0]


@pytest.mark.parametrize("term", ["从未失败", "没有失败过", "一直没有过失败", "从来都没有失败"])
def test_history_not_row_filter(term):
    plan = ledger_intent(NO_FAILURE.replace("从未失败", term))
    assert plan.excluded_status == "失败"
    assert "NOT EXISTS" in plan.guidance()[0]


@pytest.mark.parametrize("term", ["转出", "转账支出", "汇出款项", "转帐支出"])
def test_sender_and_receiver(term):
    plan = ledger_intent(PAIR.replace("转出", term))
    assert plan.party_attribute == "风险等级"
    assert plan.direction == "转账支出"
    assert not plan.receiver_first


def test_reverse_direction():
    plan = ledger_intent(
        PAIR.replace("转出", "转入").replace("付款人风险等级、收款人", "入账人风险档次、出账人")
    )
    assert plan.direction == "转账收入"
    assert plan.receiver_first
    assert "收款为本方" in plan.guidance()[0]


def test_polarity():
    for debit, credit, side in [("支出", "收入", "转账支出"), ("收入", "支出", "转账收入")]:
        plan = ledger_intent(BOTH.replace("支出本金减收入本金", f"{debit}本金减去{credit}本金"))
        assert plan.positive_side == side
        assert plan.direction == "双向"


def test_include_owners_without_events():
    assert ledger_intent(OUTER).preserve_accounts


@pytest.mark.parametrize(
    "text",
    [
        ACTIVITY + "另报总流水数。",
        ACTIVITY + "只算同币种。",
        ACTIVITY + "交易仅限本月。",
        NO_FAILURE + "每个币种分别判断，仅看该币种。",
        NO_FAILURE + "仅限人民币。",
        PAIR + "只列高风险账户。",
        PAIR + "仅统计同一用户。",
        PAIR + "不要求双方都存在。",
        PAIR.replace("账户和流水都未删除", "仅账户未删除"),
        PAIR + "保留已删流水。",
        PAIR + "本方账号是收款人。",
        PAIR.replace("转出", "转出和收入"),
        BOTH + "只列差异非零。",
        BOTH.replace("单边也保留", "两边都要有"),
        BOTH.replace("支出本金减收入本金", "支出与收入本金总和"),
        OUTER + "只保留有转出的账户。",
        "已有 SQL " + OUTER,
        "",
        None,
    ],
)
def test_underspecified_or_conflicting(text):
    assert ledger_intent(text) == LedgerIntent()


@pytest.mark.parametrize(
    "scope",
    [
        "另按全部未删除流水统计",
        "另按所有交易统计",
        "不分交易状态和类型计算",
        "按全量流水统计",
        "交易类型不限，另算",
        "不管交易是否成功，另算",
        "按任意状态计算",
    ],
)
def test_payee_count_can_have_a_different_scope(scope):
    text = OUTER.replace("和去重", f"，{scope}去重")
    assert not ledger_intent(text).preserve_accounts


@pytest.mark.parametrize(
    "one_side", ["仅能找到一侧记录仍保留", "只查到一边也计入", "只存在一方的流水也要算"]
)
def test_active_voice_keeps_the_same_direction_plan(one_side):
    text = (
        BOTH.replace(
            "支出本方是付款，收入本方是收款，另一端看对方", "支出由本方汇给对方，收入时对方转给本方"
        )
        .replace("支出本金减收入本金", "支出本金总和减去收入本金总和")
        .replace("单边也保留", one_side)
    )
    assert ledger_intent(text) == ledger_intent(BOTH)
    reverse = text.replace("支出本金总和减去收入本金总和", "收入本金总额减去支出本金总额")
    assert ledger_intent(reverse).positive_side == "转账收入"


@pytest.mark.parametrize("warning", ["支出时对方付给本方", "转入本方转给对方", "一边缺失不统计"])
def test_mismatched_direction_and_exclusion_do_not_prompt(warning):
    assert ledger_intent(BOTH + warning) == LedgerIntent()


@pytest.mark.parametrize(
    "kind,require,optional,position",
    [
        ("转账支出", "收款", "付款", "对方"),
        ("转账收入", "付款", "收款", "对方"),
        ("转账收入", "收款", "付款", "本方"),
        ("转账支出", "付款", "收款", "本方"),
    ],
)
def test_unmatched_amount_uses_the_optional_role(kind, require, optional, position):
    peer = "本方" if position == "对方" else "对方"
    text = (
        f"成功{kind}按{require}方开户渠道和交易币种汇总，{require}人用{position}账号匹配，必须找到。"
        f"{optional}人按{peer}账号查，匹配不到仍保留。列本金总额及未找到{optional}账户的本金之和。"
        "账户和流水均未删除。"
    )
    plan = ledger_intent(text)
    assert plan.optional_party == optional
    hint = plan.guidance()[0]
    assert f"{position}账号 INNER JOIN {require}账户" in hint
    assert f"{peer}账号 LEFT JOIN {optional}账户" in hint
    assert "IS NULL" in hint
    assert not ledger_intent(text.replace("匹配不到仍保留", "匹配不到不计入")).guidance()
    assert not ledger_intent(text.replace(f"{peer}账号", f"{position}账号")).guidance()
