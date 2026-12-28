"""交易明细的主体、双方角色及指标口径。没有充分证据时沿用原规划。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .business_intent import BusinessIntent
from .semantic_terms import concept_text


@dataclass(frozen=True, slots=True)
class FlowPlan:
    peer_groups: bool = False
    absent_peer: bool = False
    weighted_failure: bool = False
    preceding: bool = False
    paired_channels: bool = False
    listed_holder: bool = False
    missing_reverse: bool = False
    no_incoming: bool = False

    def guidance(self) -> list[str]:
        if self.weighted_failure:
            return [
                "按支付渠道和交易币种分组，WHERE 仅排除已删流水。先输出这两个维度与 SUM(本金)，"
                "最后一列用 1.0 * SUM(CASE WHEN 失败 THEN 本金 ELSE 0 END) / SUM(本金)，"
                "分子不另列，不按笔数算。HAVING 对本金总和判正。"
            ]
        if self.absent_peer:
            return [
                "只读交易流水。WHERE 同时要求成功、未删除、实际金额等于本金，以及"
                "（对方账号 IS NULL OR 对方账号 = ''）。空串与 NULL 两种形式必须用括号和 OR。"
            ]
        if self.peer_groups:
            return [
                "一行代表一种有无对方账号的标记。第一列 CASE WHEN 对方账号 IS NULL OR 对方账号 = '' "
                "THEN 0 ELSE 1 END AS has_peer。GROUP BY has_peer，后两列直接 COUNT(*) 和 MAX(本金)，不要分列计数。"
            ]
        if self.preceding:
            return [
                "内层只选成功且未删除的交易，按本方账号及交易币种分区，创建时间、平台单号均升序。"
                "在内层计算 LAG(本金) OVER (...) AS prior_amount，无默认值。"
                "外层 WHERE 本金 < prior_amount，输出本笔单号、prior_amount 和本笔本金。"
            ]
        if self.paired_channels:
            return [
                "流水只出现一次，别名 t。只写两个 JOIN，均 INNER JOIN 同一资金账户表，分别起名 payer 和 recipient。"
                "t 的本方账号关联 payer 的资金账号，t 的对方账号关联 recipient 的资金账号，三者都要未删除。"
                "第二列用 CASE WHEN payer.开户渠道 = recipient.开户渠道 THEN 1 ELSE 0 END AS same_flag。"
                "按 t 的交易币种和 same_flag 分组，COUNT(*) 和 SUM(t.手续费)。严禁按账号是否相等分组或自连流水。"
            ]
        if self.listed_holder:
            return [
                "流水按本方资金账号 INNER JOIN 账户，双方仅排除已删除。由持有人用户ID LEFT JOIN 黑名单对象ID，"
                "用户类型编码、名单未删除均放在 ON。按流水的交易币种分组。总数用 COUNT(*)，"
                "子集用 SUM(CASE WHEN 流水创建时间 >= 名单创建时间 THEN 1 ELSE 0 END)，不筛交易状态或到期时间。"
            ]
        if self.no_incoming:
            return [
                "主查询用资金账户 INNER JOIN 成功转账支出，按账户账号、支出流水币种分组。"
                "WHERE NOT EXISTS 子查询只从另一份成功转账收入流水读取，唯一的关联是收入本方账号 = 外层账户账号，"
                "不关联币种或对方账号。账户、支出、收入各自在所属层过滤已删除。只统计支出的笔数和手续费合计。"
            ]
        if self.missing_reverse:
            return [
                "从成功转账支出逐笔取数，用相关 NOT EXISTS 查找成功转账收入。两侧各自过滤已删除。"
                "内层要求收入本方账号 = 支出对方账号、收入对方账号 = 支出本方账号，并同时匹配本金和交易币种。"
                "只输出支出流水字段，不连接账户表。"
            ]
        return []


def flow_plan(question: str) -> FlowPlan:
    if not question or re.search(r"已有\s*SQL|\b(?:select|with)\b", question, re.I):
        return FlowPlan()
    text = concept_text(question)

    def has(pattern):
        return bool(re.search(pattern, text, re.I))

    intent = BusinessIntent.from_question(text)
    if (
        not has("交易|流水|转账|转出")
        or not (intent.filter_deleted or has(r"已删的?[^,。;]{0,8}不参与"))
        or has(
            r"无需|不必|不要求|不需要|不用(?:排除|过滤)|保留已删|包含已删|只[看取]已删|忽略删除标记|非成功|未成功"
        )
    ):
        return FlowPlan()
    currency = has(r"(?:交易|流水)币种")
    success = has("成功") and not has("失败|状态不限|不限状态|不论状态")
    peer = has("对方账[号户]") and has("NULL") and has("空(?:字符)?串")
    outgoing = success and has("成功(?:的)?(?:转账支出|转出)")
    incoming = has("成功(?:的)?(?:转账收入|转入)")
    all_states = has(r"(?:全部|所有|不限|不分)(?:交易)?状态|(?:交易)?状态不限")
    if (
        has(r"失败(?:交易|流水)?的?本金(?:占比|比例|比重)")
        and all_states
        and currency
        and has("支付渠道")
        and has("小数")
        and has(r"本金(?:合计|总和|总额)(?:为正|大于[零0]|>[0])")
        and not has(r"按笔数|百分|未失败|不要|不算|排除失败")
    ):
        return FlowPlan(weighted_failure=True)
    if success and peer and has("本金"):
        if (
            has(r"(?:无|没有|未填)对方账[号户]")
            and has("实际(?:到账|金额|扣减)")
            and has("相等|相同|一致")
            and not has("不等|不相|不同|不一致|手续费")
        ):
            return FlowPlan(absent_peer=True)
        if (
            has(r"有无|两[组类]|两种")
            and has(r"没填|空(?:字符)?串")
            and has(r"用0表示|记为0|标为0")
            and has(r"用1表示|记为1|标为1")
            and has(r"最高|最大")
            and has("笔数")
            and not has("最小|最低|分列|两列|填了用0|没填用1|各占")
        ):
            # 先确定 0 表示缺失，避免相反标记。
            if has(r"(?:没填|空(?:字符)?串)[^,。;]{0,12}(?:用|记为|标为)0"):
                return FlowPlan(peer_groups=True)
    if (
        success
        and currency
        and has(r"资金账号|本方账号")
        and has(r"上一笔|前一笔")
        and has(r"本笔|当前")
        and has(r"本金.{0,9}(?:上一笔|前一笔).{0,4}(?:少|低|小)")
        and has("创建时间升序")
        and has(r"交易单号升序")
        and not has(r"降序|不少于|不低于|不小于|少于等于|下一笔|前两笔|等于|跨币种")
    ):
        return FlowPlan(preceding=True)
    if (
        outgoing
        and not incoming
        and currency
        and has("开户渠道")
        and has("对方账号")
        and has("本方账号")
        and has("付款")
        and has("收款")
        and has("双方.*匹配|两端.*匹配")
        and has("同为1|相同.*记为1")
        and has("不同为0|不同.*记为0")
        and has("手续费")
        and has("笔数")
        and not has("未匹配|不匹配|单方|不相同为1")
    ):
        return FlowPlan(paired_channels=True)
    if (
        currency
        and all_states
        and has("持有人")
        and has("用户类?黑名单")
        and has("创建时间")
        and has("达到或晚于|不早于|大于等于")
        and has("总笔数")
        and has(r"没有名单.{0,8}(?:计入|算入|也算)")
        and has("不考虑.*到期|忽略.*到期")
        and not has("生效|有效期内|早于名单|仅限名单")
    ):
        return FlowPlan(listed_holder=True)
    if outgoing and incoming and currency:
        if (
            has(r"本账号|本方账号")
            and has(r"(?:任何|任意|所有)币种.{0,6}(?:没有|不存在|无)成功")
            and has("资金账户")
            and has("笔数")
            and has("手续费")
            and not has("同币种|相同币种|对方账号|仅限")
        ):
            return FlowPlan(no_incoming=True)
        if (
            has(r"找不到|未匹配|没对上|没有匹配")
            and has(r"对方账号")
            and has("本方账号")
            and has(r"互换|本方账号.{0,8}对方账号[,。;]对方账号.{0,10}(?:转出|支出)")
            and has("本金")
            and has(r"(?:本金|币种).{0,6}(?:相同|相等)")
            and has("不限时间|不限制时间")
            and not has("不同币种|不相同|不等|金额不同|时间相同|只列匹配")
        ):
            return FlowPlan(missing_reverse=True)
    return FlowPlan()
