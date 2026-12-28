"""统计粒度只取自本轮自然语言，避免将分组、金额和明细笔数混淆。"""

import pytest

from core.chain.prompts import IncrementalSQLQuery, _business_guidance
from core.chain.schema_prompt import SchemaPrompt


def guidance(question):
    return _business_guidance(question, SchemaPrompt([], has_join_path=True))


@pytest.mark.parametrize(("question", "include", "exclude"), [
    ("列出只有正常记录、从未出现其他状态的人", "HAVING", "NOT EXISTS"),
    ("每组最早的记录，时间相同的都列出", "", "ROW_NUMBER"),
    ("每个门店最早的申请，并列时取编号最小的", "ROW_NUMBER", "DENSE_RANK"),
    ("每种商品价格最高的记录，并列都保留", "DENSE_RANK", "ROW_NUMBER"),
    ("按部门统计员工人数，同一人只计一次", "COUNT(DISTINCT", "ROW_NUMBER"),
    ("同一会员的余额只能计入一次", "按关联键汇总", "COUNT(DISTINCT"),
    ("支付额扣除退款金额，未退款的也要保留", "LEFT JOIN", "COUNT(DISTINCT"),
    ("列出所有客户的命中标记，没有的填零", "CASE WHEN EXISTS", "DISTINCT"),
    ("命中和未命中各有多少人，分别统计", "COUNT(DISTINCT CASE", "HAVING"),
    ("既有命中又有未命中的渠道，列出未命中的人数", "NOT EXISTS", "两项均"),
    ("对比有无优惠的平均价格，分别输出两列", "", "LEFT JOIN"),
    ("全部会员和其中命中的交易笔数，没有的填零", "LEFT JOIN", "DISTINCT"),
    ("输入包含同时有退货和付款的每个门店", "HAVING", "NOT EXISTS"),
    ("每个地区同一种商品的第一笔和最后一笔交易时间", "", "ROW_NUMBER"),
])
def test_only_recommend_matching_grain(question, include, exclude):
    text = guidance(question)
    assert include in text and exclude not in text


def test_ignore_the_original_statement_in_an_incremental_change():
    change = IncrementalSQLQuery("改成降序。已有 SQL：SELECT '退款金额只能计入一次' AS memo")
    assert not guidance(change)


@pytest.mark.parametrize(("question", "marker"), [
    ("按月核实每个月都登记过的员工", "逐月检查存在性"),
    ("按本账户同项目平均值筛选", "全部分组键"),
    ("找有申请但从未完成的组织", "相关 EXISTS"),
    ("销售日报中金额最高的三个组合", "综合看板"),
    ("每组覆盖几种类型和多少个不同编号", "类型列和标识列"),
    ("列出组内费用最高的所有并列人员", "组键和极值"),
])
def test_explicit_business_constraints(question, marker):
    assert marker in guidance(question)
    assert marker not in guidance(IncrementalSQLQuery("加个排序，已有 SQL：" + question))


def test_month_key_and_window_guidance_is_mysql_only():
    from core.chain.prompts import SQLPromptTemplates

    def prompt(dialect, question):
        messages = SQLPromptTemplates(dialect=dialect, max_length=4000).create_sql_generation_messages(
            question, SchemaPrompt([], has_join_path=True), ""
        )
        return messages[0].content

    for question, marker in (("按自然月统计总数", "month_key"), ("每组最近的一条，并列按编号取", "MySQL 用派生表")):
        assert marker in prompt("mysql", question)
        assert marker not in prompt("hive", question)
        assert marker not in prompt("mysql", "统计总数")
