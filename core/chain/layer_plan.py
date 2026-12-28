"""区分统计指标、组内比较和展示重复的不同计算层次。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .semantic_terms import semantic_text


@dataclass(frozen=True, slots=True)
class LayerPlan:
    scaled_ratio: bool = False
    peak_gap: bool = False
    top_totals: bool = False
    qualified_entities: bool = False
    repeated_metrics: bool = False

    def guidance(self) -> list[str]:
        if self.scaled_ratio:
            return [
                "次数已在主体表中存储，FROM 只写这一张已列出的表。带天数后缀的次数是列，绝不能作为表，不写 JOIN 或 GROUP BY。"
                "在同表 WHERE 同时筛选全部要求，有过即该列 > 0。输出 COUNT(*) 和 100.0 * SUM(分子次数列) / SUM(分母次数列)。"
            ]
        if self.peak_gap:
            return [
                "在同一张明细表中用 MAX(评分列) OVER (PARTITION BY 组键) 得到每行的组内最高分。"
                "外层直接计算 组内最高分 - 本行评分，WHERE 限制该差值 <= 指定上限，保留差值为零的行。不要额外联表或分组。"
            ]
        if self.top_totals:
            return [
                "先按分区维度、候选维度 GROUP BY，在这一层同时输出合计以及 DENSE_RANK() OVER "
                "(PARTITION BY 分区维度 ORDER BY SUM(金额列) DESC) AS pos。外层只取 pos=1，保留全部并列。不用 HAVING、LIMIT 或相关子查询。"
            ]
        if self.qualified_entities:
            return [
                "请先写 WITH qualified AS (...)。在 qualified 内只从明细表读一次，按维度ID与主体ID两列一起分组，"
                "HAVING COUNT(*) >= 所要求的笔数，并输出 SUM(金额) AS subtotal。"
                "主查询从 qualified 按维度ID分组，对行数和 subtotal 分别使用 COUNT(*)、SUM。全程不乘笔数。"
            ]
        if self.repeated_metrics:
            return [
                "已汇总的指标在多行重复展示，直接 SELECT DISTINCT 所要求的维度和指标列，对原列用 WHERE 比较，不再对重复金额求和。"
            ]
        return []


def layer_plan(question: str) -> LayerPlan:
    if not question or re.search(r"已有\s*SQL|\b(?:select|with)\b", question, re.I):
        return LayerPlan()
    text = semantic_text(question)

    def has(pattern):
        return bool(re.search(pattern, text, re.I))

    if (
        has(r"每百|每100")
        and has(
            r"(?:总数|合计|总量).{0,9}(?:乘(?:以)?100|[×*]100).{0,5}(?:除|/).{0,12}(?:总数|合计|总量)"
        )
        and not has(r"先算|人均|按天|逐日")
    ):
        return LayerPlan(scaled_ratio=True)
    if (
        has(r"(?:组内|该组|所在组|各组).{0,5}最高")
        and has(r"距|相差|差值|差距")
        and has(r"(?:不超过|至多|小于等于)\d+")
        and not has(r"不含最高|最高分除外|排除最高|高于最高")
    ):
        return LayerPlan(peak_gap=True)
    if (
        has(r"每[个种类]|各[个组]|组内")
        and has(r"(?:合计|总额|总和)(?:值)?(?:最大|最高|第一)")
        and has(r"(?:并列|相同|同额).{0,10}(?:都要|全部|全保留|均保留|都保留)")
        and not has(r"只取|只选|不保留|不要|不含并列|最低")
    ):
        return LayerPlan(top_totals=True)
    if (
        has(r"同一.{1,8}(?:中|内).{0,4}至少(?:有)?(?:两|二|[2-9]\d*)[笔条次]")
        and has(r"人数|客户数|用户数|会员数")
        and has(r"所有|全部")
        and has(r"合计|总额")
        and not has(r"跨|不分|未达到|不要求|不足")
    ):
        return LayerPlan(qualified_entities=True)
    if (
        has(r"指标.{0,6}重复(?:展示|显示|出现)")
        and has(r"(?:只|仅)(?:输出|显示|保留|列出|返回)一行")
        and not has(r"不去重|不要|每组取|最新|最早|任意一行")
    ):
        return LayerPlan(repeated_metrics=True)
    return LayerPlan()
