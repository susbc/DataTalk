"""语义槽位保持否定范围、单位、分组和主体相互独立。"""

import pytest

from core.chain.query_contract import QueryContract, query_contract
from core.chain.semantic_plan import SemanticPlan
from core.chain.semantic_terms import concept_text


@pytest.mark.parametrize(
    "text",
    [
        "无交易也要保留",
        "从未发生的也要列出",
        "未匹配时仍显示0",
        "没有支付记录的会员也展示",
        "没有入账的金额记为零",
        "没匹配的仍保留",
    ],
)
def test_preserve_subject(text):
    p = query_contract(text)
    assert p.preserve and not p.exclude_matches


@pytest.mark.parametrize(
    "text",
    [
        "必须匹配，没有匹配的也列出",
        "没有匹配的不用保留",
        "未命中不用补0",
        "未命中不填0",
        "只列找不到对应记录的客户",
        "仅列不存在交易的主体",
        "去掉未匹配行，没有有效用户的填0",
    ],
)
def test_anti_and_optional_are_different(text):
    assert not query_contract(text).preserve


@pytest.mark.parametrize(
    "invalid", ["已有 SQL：全程忽略已删除记录", "跨库统计平均数", "SELECT AVG(x) FROM t", ""]
)
def test_unhandled_scope(invalid):
    assert query_contract(invalid) == QueryContract()


@pytest.mark.parametrize(
    "trailer", ["不论是否已删除", "必须保留已删记录", "不要排除已删除记录", "包括已删除记录"]
)
def test_negation_rejects_conflicting_scope(trailer):
    assert not query_contract("全程过滤已删记录，" + trailer).active


def test_two_levels():
    p = query_contract("逐日显示截至当天的累计单量、每天一行。全程忽略已删除数据。")
    assert p.running and p.all_scopes
    assert not query_contract("逐日累计截至当天，月初重置").running
    assert not query_contract("每天截至当日只看最近7天滚动累计").running


@pytest.mark.parametrize("n,expected", [("十", 10), ("千", 1000), ("１５０", 150), ("万", 10000)])
def test_units_are_not_fixed(n, expected):
    q = f"订单合计和客服工单合计换算成每{n}单的工单数。"
    assert query_contract(q).scale == expected
    assert not query_contract("逐人计算" + q).scale


def test_entity_negation_has_a_separate_scope():
    q = "按区域展示全部未删除账户总数，出现过企业账户、从未开过个人账户的组才算。"
    p = SemanticPlan.from_question(q)
    assert (p.contract.require, p.contract.forbid) == ("企业账户", "个人账户")
    assert any("HAVING" in guidance for guidance in p.guidance())
    assert not query_contract(q.replace("从未", "曾经")).forbid


def test_comparison_interval_and_units():
    assert query_contract("各流失组最高评分减去用户分数，差0到23分。").gap == 23
    assert query_contract("各流失组最高评分减去用户分数，差0到23分，不含两端。").gap is None
    assert (
        query_contract("用户黑名单中未删除、没有任何余额大于零的未删除美元账户的人").currency
        == "美元"
    )
    assert not query_contract("未删除的用户黑名单中没有任何美元或人民币余额大于零的人").currency
    assert concept_text("付款渠道、开户途径和对手方账号") == "支付渠道、开户渠道和对方账号"
