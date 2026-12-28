"""区分组的入选条件与入选后指标的统计范围。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .semantic_terms import semantic_text


@dataclass(frozen=True, slots=True)
class GroupPlan:
    qualify_all: bool = False
    multiple: bool = False
    constant: bool = False
    direct: bool = False
    active_only: bool = False

    def guidance(self) -> list[str]:
        if self.constant and self.direct:
            return [
                "主表与明细表直接 INNER JOIN，WHERE 排除要求忽略的记录。GROUP BY 仅列主体标识和主表属性，"
                "唯一性用 HAVING COUNT(DISTINCT 明细属性)=1 判断。SELECT 用 MIN(明细属性) 和 COUNT(*)，不用子查询或 LIMIT。"
            ]
        if self.constant:
            return [
                "先在明细子查询中按主体键汇总。仅输出主体键、MIN(待检验字段) 作为唯一值、COUNT(*) 作为笔数。"
                "用 HAVING COUNT(DISTINCT 待检验字段) = 1 限制分组资格。"
                "如需持有人等属性，在最外层按主体键连接主表，直接返回各组结果，外层不分组，不用 LIMIT。"
            ]
        if not self.qualify_all:
            return []
        if self.multiple and self.direct:
            return [
                (
                    "先写 WHERE 过滤已删除记录，必须保留删除标志为 0 的条件，再 GROUP BY。"
                    if self.active_only
                    else ""
                )
                + "‘既有又有’是组的两个独立资格。两个资格条件只能写在 HAVING，"
                "不能同时放进 WHERE。每个资格用 SUM(CASE WHEN 条件 THEN 1 ELSE 0 END)>0，两个计数以 AND 连接。"
                "总条数和极值直接用 COUNT(*) 与原字段的 MIN 或 MAX。"
            ]
        qualification = (
            "各个存在条件分别做条件计数，用 AND 连接；每项独立检查，允许同一行命中多项。"
            if self.multiple
            else "子集笔数单独用相同的条件计数，不能替代总笔数。"
        )
        return [
            "先保留组内所有有效记录，WHERE 仅限全局条件。出现过某类明细是整组的入选资格，"
            "只在 HAVING 中检查 SUM(CASE WHEN 条件 THEN 1 ELSE 0 END)>0，不在 WHERE 过滤该类明细。"
            + qualification
            + "总数用 COUNT(*)，全部记录的极值和合计直接对原列取 MIN、MAX 或 SUM。"
        ]


def group_plan(question: str) -> GroupPlan:
    if not question or re.search(r"已有\s*SQL|\b(?:select|with)\b", question, re.I):
        return GroupPlan()
    q = semantic_text(question)
    if re.search(
        r"不(?:是|要求|必|需要|用)|无需|不限制|未出现过|从未出现|没有出现|仅统计命中|只统计符合", q
    ):
        return GroupPlan()
    if (
        re.search(
            r"(?:全都|全部|均|都)[^,。;]{0,8}(?:同一个|同一种|相同)|始终只(?:用|有|使用)一[种个]", q
        )
        and re.search(r"唯一|只用|仅用|只有一种|只使用", q)
        and re.search(r"笔数|条数|记录数|次数", q)
    ):
        return GroupPlan(constant=True, direct=bool(re.search(r"始终只(?:用|有|使用)一[种个]", q)))
    all_rows = re.search(
        r"(?:全部|所有|全体)[^,。;]{0,12}(?:笔数|条数|次数|记录数|总数|合计|总额|最高|最低|最大|最小|平均)",
        q,
    )
    if not all_rows or re.search(r"或者|二选一|任一条件|至少(?:两|二|[2-9])", q):
        return GroupPlan()
    multiple = bool(
        re.search(
            r"至少一[^。;]{1,25}至少(?:有)?一|过[^。;]{1,20}(?:并且|同时|也|又)[^。;]{0,8}过", q
        )
    )
    if multiple or re.search(
        r"(?:只看|只列|仅看|仅列|筛选|找出|限于)(?:有|发生|出现|存在)[^,。;]{0,8}过", q
    ):
        direct = bool(re.search(r"既[^。;]{1,30}又", q))
        return GroupPlan(
            qualify_all=True,
            multiple=multiple,
            direct=direct,
            active_only=direct
            and bool(re.search(r"(?:忽略|排除|过滤)已删除", q))
            and not re.search(r"不(?:用|必|要)?(?:忽略|排除|过滤)|无需", q),
        )
    return GroupPlan()
