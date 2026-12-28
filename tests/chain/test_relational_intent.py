"""同义表达保留同一关系操作，否定和计量单位改变时不沿用原计划。"""

import pytest
from core.chain.relational_intent import RelationalIntent, relational_intent
from core.chain.semantic_plan import SemanticPlan


@pytest.mark.parametrize(
    "query,dimension,n",
    [
        ("按城市每日销售报表算日均净销售额，至少三个不同统计日。", "城市", 3),
        ("商品分类销售日报里至少有5天的分组，计算每日平均买家数。", "类目", 5),
        ("类目销售日报表按类目求平均每天的购买用户数，2个不同日期以上。", "类目", 2),
        ("看各城市的销售日汇总求平均一天的退款金额。", "城市", None),
    ],
)
def test_daily_threshold(query, dimension, n):
    plan = relational_intent(query)
    assert plan.measure == "daily_mean" and (plan.dimension, plan.minimum) == (dimension, n)
    assert "AVG" in plan.guidance()[0]


@pytest.mark.parametrize(
    "query",
    [
        "比较两组的均值及分差，一条记录返回。",
        "并排列出两个群体的平均值和第一项减去第二项。",
        "同一行给一个平均金额、另一个平均金额和差额。",
    ],
)
def test_scalar_projection(query):
    plan = SemanticPlan.from_question(query)
    assert plan.relational.single_row and plan.relational.measure == "group_difference"
    assert any("AVG" in note for note in plan.guidance())


@pytest.mark.parametrize(
    "question",
    [
        "使用已有 SQL 对同一行的两组平均值做减法",
        "租户内要求一行，输出两组均值和分差",
        "SELECT Avg(p) as x FROM goods",
        "按用户每人一行展示不同平均值之差额",
        "城市销售日报按自然日补零后日均金额",
        "按日报看板里的类目销售日报求日均退款额",
        "按城市销售日报和类目销售日报求日均买家数",
        "各类目的名次比上次有退步，数字变大",
        "看类目排名比前次有进步但榜单必须连续",
        "忽略未退款的买家，按类目求人均退款笔数，只看退款",
        "类别交易按状态分别算失败金额百分比，状态不限",
        "各账号每个币种按创建时间和平台交易单号降序，第一次收费排第几笔",
        "退款订单量汇总统计只取最后一笔退款，按 dt 计入最后一天的合计",
        "商品有无退款订单数和至少两笔退款订单数，不要求两种都有",
    ],
)
def test_scope_or_operator_changed(question):
    assert relational_intent(question).guidance() == []


def test_stages_are_independent_of_spelling():
    qs = (
        "商品既有没退款的订单也有至少三笔退款的订单，统计两种订单数。",
        "按商品同时考察未退款和3次退款以上两组订单数量。",
    )
    a, b = map(relational_intent, qs)
    assert a == b and a.eligibility == "both" and a.minimum == 3
    assert not relational_intent(qs[0].replace("三笔", "两笔")) == a


@pytest.mark.parametrize("day,operator", [("最早", "MIN"), ("最晚", "MAX")])
def test_bucket_order(day, operator):
    q = f"把每笔订单的所有退款都记在退款{day}的dt，按归属日统计订单量和累计金额。"
    assert operator + "(dt)" in relational_intent(q).guidance()[0]


def test_role_and_chronology():
    plan = SemanticPlan.from_question(
        "每个账号和交易币种的成功流水里，第几笔交易首次产生正手续费？按创建时间和平台交易单号升序。"
    )
    assert plan.transactions.fee_ordinal == "first" and plan.relational.sequence == "first_ordinal"
    assert "ROW_NUMBER" in "".join(plan.guidance())


def test_empty_defaults():
    assert relational_intent("") == RelationalIntent()


def test_do_not_expand_negative_fee_scope():
    plan = relational_intent("找出每个交易渠道的最低正手续费，交易总笔数不含免费交易。")
    assert plan.measure != "conditional_extreme"
