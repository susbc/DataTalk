"""验证数仓粒度、角色和归属日期的组合条件。"""

import pytest

from core.chain.warehouse_plan import warehouse_plan


@pytest.mark.parametrize(
    "text,scope,grain,conflict",
    [
        (
            "原始订单里同一买家同日买的商品组合按字典顺序排列，统计去重买家，日期取 ds。",
            "buyer_day",
            "item_pair",
            "每天分别列出。",
        ),
        (
            "最近一次退款日决定订单归属，把历次退款记在该日，按日期统计订单量和金额。",
            "all_at_last",
            "day",
            "仅取末次退款。",
        ),
        (
            "用户日汇总，按首单日分群统计用户数和跨日复购人数。",
            "after_first",
            "first_day",
            "必须有首日分区。",
        ),
        (
            "类目排名与上一条有记录的日期比较，找名次改善的行，数值越小越好。",
            "previous_record",
            "category_date",
            "必须连续。",
        ),
        (
            "按会员性别和商品类目计算人均退款笔数，无退款的会员也参与。",
            "rows_per_buyer",
            "buyer_category",
            "排除未退款的人。",
        ),
        (
            "订单明细按本类目至少三单筛买家，统计买家人数及包括首单的净销售额总额。",
            "buyer_category",
            "category",
            "跨类目统计。",
        ),
        (
            "按用户注册城市的省编码和退款日分别求同日退款与下单后退款的金额，ds 判日，逐笔累加，缺少补零。",
            "refund_date",
            "region_day",
            "分区必须一致。",
        ),
    ],
)
def test_semantic_scope_requires_compatible_constraints(text, scope, grain, conflict):
    plan = warehouse_plan(text)
    assert (plan.event_scope, plan.grain) == (scope, grain)
    assert plan.guidance()
    assert not warehouse_plan(text + conflict).guidance()
    assert not warehouse_plan("不要" + text).guidance()
    assert not warehouse_plan("已有 SQL " + text).guidance()


@pytest.mark.parametrize("quantity,n", [("两", 2), ("五", 5), ("17", 17)])
def test_threshold_is_taken_from_order_requirement(quantity, n):
    plan = warehouse_plan(
        f"订单明细内每个类目统计至少有{quantity}笔订单的用户人数，并汇总入选者所有订单的净销售额。"
    )
    assert plan.threshold == n
    assert str(n) in plan.guidance()[0]


@pytest.mark.parametrize(
    "text",
    [
        "按性别和品类统计人均退款金额，未退款用户也参与。",
        "按用户最后退款日统计人数。",
        "订单明细里每个类目至少有三名买家，统计买家人数及首单净销售额合计。",
        "用户日汇总按首单日统计人数和同日回购人数。",
        "同一用户同日原始订单有多少不同商品搭配？",
        "原始订单中同一用户同日买的商品组合按字典序统计不同买家数，日期取 dt 或 ds。",
        "按类目比较连续两个自然日的排名变化。",
        "按用户注册城市的省编码和退款日统计下单当天、下单日之后每笔退款金额，缺失补零。",  # 由实体规划器处理
    ],
)
def test_no_duplicate_or_ambiguous_hints(text):
    assert not warehouse_plan(text).guidance()
