"""从问句的局部修饰语区分展示格式、指标单位和外连接的保留方向。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .semantic_terms import semantic_text

# 只消费否定词及其紧邻的目标。不能让「不含已删除」一类条件影响金额的表示。
_FORMAT = re.compile(
    r"(?P<negative>不要|不用|无需|不需要|不必|禁止|不能|不|别|而非|而不是|非)?"
    r"(?:(?:再|进行|将其)?(?:换算|转换|表示|输出|返回|展示|保留|转|显示|使用|按|以|用)(?:为|成|作)?)?"
    r"(?P<unit>百分(?:数|比|制|形式)|%|小数(?:形式|值)?|取整)"
)


def decimal_requested(text: str) -> bool:
    """需要肯定的小数要求，且不得同时要求百分数或整数。"""
    positive = set()
    for match in _FORMAT.finditer(text):
        unit = match["unit"]
        if match["negative"]:
            if unit.startswith("小数"):
                return False
            continue
        positive.add("decimal" if unit.startswith("小数") else "other")
    return positive == {"decimal"} and not re.search(
        r"舍入|保留[零一二两三四五六七八九十\d]+位|整数形式", text
    )


@dataclass(frozen=True, slots=True)
class OutputPlan:
    numeric_flag: bool = False
    per_row_rate: bool = False
    keep_zero: bool = False
    only_absent: bool = False
    mirror: bool = False

    def guidance(self) -> list[str]:
        notes = []
        if self.numeric_flag:
            notes.append(
                "0 和 1 是数值标记，CASE 的 THEN、ELSE 返回不加引号的整数。按标记分组也使用相同的数值表达式。"
                "原字段的 NULL 和空字符串都要按题意判断。"
            )
        if self.per_row_rate:
            notes.append(
                "逐笔用 1.0 * 手续费金额 / 交易本金计算小数比率，阈值与输出使用相同比率，千分之 N 按 N/1000.0 换算。"
                "本方账号与币种同时关联其持有人账户。只需这一条关联，不关联对方账户，不限交易类型。"
                "成功、正本金和两表未删除条件都需满足，使用英文列别名。"
            )
        if self.keep_zero:
            notes.append(
                "保留所有左侧分组。不同命中角色分别 LEFT JOIN，每个右表各自的有效性、类型条件全部写到对应 ON。"
                "WHERE 只筛选左表。每项用 COUNT(DISTINCT CASE WHEN 对应右表键 IS NOT NULL THEN 左表对象键 END)，无命中为零。"
            )
        if self.only_absent:
            notes.append(
                "只要没有匹配的主体，用相关 NOT EXISTS。把右侧所有匹配条件、状态和有效性限制放入子查询，"
                "外层 WHERE 只检查本方条件和 NOT EXISTS。"
                + (
                    "双方是同一流水表的两个别名。支出在外层、收入在内层，双方各自成功且未删除。"
                    "本方和对方账号交叉相等，币种和本金各自相等，不比较时间。"
                    if self.mirror
                    else ""
                )
            )
        return notes


def output_plan(question: str) -> OutputPlan:
    if not question or re.search(r"已有\s*SQL|\b(?:select|with)\b", question, re.I):
        return OutputPlan()
    text = semantic_text(question).casefold()

    def has(pattern):
        return bool(re.search(pattern, text))

    labels = set(
        re.findall(r"(?:记为|标为|标记为|设为|返回|赋值为|取值为|用)([01])(?![.\d])", text)
    )
    flag = (
        labels == {"0", "1"}
        and has(r"标记|标志|有无|两类|是否")
        and not has(r"不是|不需要标|无需标|不要记|不应记|不使用|不设为|不返回|不输出|不标为")
        and not has(
            r"(?:返回|输出|展示|作为|用)(?:文本|字符)|字符串(?:类型|格式)|引号|文本标记|字符型|不记为|不要标"
        )
    )
    rate = (
        decimal_requested(text)
        and has(r"逐笔|单笔|每笔")
        and has(r"手续费")
        and has(r"本金(?:为正|大于0|>0)")
        and has(r"比例|比率|费率|千分之")
        and has(r"同(?:一)?币种|币种(?:相同|一致)")
        and has(r"成功")
        and has(r"持有人|户主|持有者")
        and has(r"(?:双方|两边|两表|两侧).{0,6}(?:未删|排除已删|忽略已删)")
        and not has(r"对方|付款方|收款方|充值|提现|转账|交易类型|不成功|非成功|失败|不要求|不限于")
    )
    zero = (
        has(
            r"(?:未命中|没有命中|无匹配|未匹配|没有匹配)(?:时|的)?(?:也)?(?:记|补|填|算|显示|返回)为?[0零]"
        )
        and has(r"命中|匹配")
        and has(r"不同|去重")
        and has(r"两类|两种|分别")
        and not has(r"排除未|去掉未|不保留|必须匹配|至少命中|不去重|不填")
    )
    absent = has(
        r"(?:仅|只)(?:返回|列出?|要|给出|查|看|保留)(?:没(?:有)?匹配|没有对应|未匹配|未命中|找不到|不存在)"
    ) and not has(r"不只|不仅|并非|不要|不必|排除未|不保留|无需|不要求|不匹配的也|或者")
    mirror = (
        absent
        and has(r"转账支出|转出")
        and has(r"转账收入|转入")
        and has(r"成功")
        and has(r"互换|对调|互为对方")
        and has(r"币种相同|同币种")
        and has(r"本金相等|本金相同|同额")
        and has(r"不限时间|不限定日期")
        and has(r"双方|两边")
        and has(r"未删|忽略已删|排除已删")
        and not has(r"失败|不成功|非成功|含已删")
    )
    return OutputPlan(
        numeric_flag=flag,
        per_row_rate=rate,
        keep_zero=zero and not absent,
        only_absent=absent and not zero,
        mirror=mirror and not zero,
    )
