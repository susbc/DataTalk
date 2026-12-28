"""只在问句明确说明实体关系、保留范围和结果粒度时提供关联建议。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .semantic_terms import semantic_text


@dataclass(frozen=True, slots=True)
class EntityPlan:
    account_pairs: bool = False
    subject_activity: bool = False
    refund_buckets: bool = False

    def guidance(self) -> list[str]:
        notes = []
        if self.account_pairs:
            notes.append(
                "账户表用两个别名自连接。用左侧资金账号小于右侧资金账号同时保证字典序和每对只出现一次。"
                "渠道与币种各自相等，账户类型不等，双方均未删除。逐对输出，不按账户类型分组，不比较内部主键大小。"
            )
        if self.subject_activity:
            notes.append(
                "从用户类型名单出发，按对象ID与账户的用户ID左连接全部名下账户，再按资金账号左连接流水。"
                "用户类型只限制名单，不限制账户类型。名单未删除写在 WHERE，账户及流水未删除放各自 ON。"
                "只按名单对象ID和名单风险等级分组，跨账户统计全部流水的去重支付渠道数，仅失败笔数用失败状态码条件计数；无匹配时两项为零。"
            )
        if self.refund_buckets:
            notes.append(
                "每条退款经原订单找到买家，再由买家档案的城市编码关联城市资料取得省份编码。"
                "按退款日期和城市资料的省份编码分组。仅在两项条件求和中比较退款日等于、晚于订单日，累加退款金额，否则计零；不对齐档案分区日期。"
            )
        return notes


def entity_plan(question: str) -> EntityPlan:
    if not question or re.search(r"已有\s*SQL|\b(?:select|with)\b", question, re.I):
        return EntityPlan()
    q = semantic_text(question).casefold()

    def has(pattern):
        return bool(re.search(pattern, q))

    deleted = has(r"未删|没有删除|排除已删|剔除已删")
    return EntityPlan(
        account_pairs=(
            deleted
            and has(r"账户类型(?:不相同|不同)|不同(?:的)?账户类型")
            and has(r"开户渠道(?:也)?(?:相同|一致)|同(?:一)?开户渠道")
            and has(r"币种(?:也)?(?:相同|一致)|同(?:一)?币种")
            and has(r"每对|配对|两两")
            and has(r"仅?一次|不重复|去重")
            and has(r"字典序|按账号升序")
            and has(r"资金账号|账户号")
            and not has(r"跨币种|不同币种|不要求|不按|不去重|无需")
        ),
        subject_activity=(
            deleted
            and has(r"用户(?:类|类型|型)?(?:的)?黑名单")
            and has(r"名下(?:资金)?账户")
            and has(r"(?:不同|去重)(?:的)?支付渠道")
            and has(r"失败(?:的)?交易笔数|失败笔数")
            and has(r"风险等级")
            and has(r"没有账户|无账户|未开户")
            and has(r"没有流水|无流水|没有交易")
            and has(r"保留|也列出|也显示")
            and has(r"0|零")
            and not has(r"只保留|不保留|仅统计失败|按账户分组|每个账号")
        ),
        refund_buckets=(
            has(r"退款(?:日期|日)")
            and has(r"订单表|下单日")
            and has(r"(?:买家|用户)(?:注册|档案.{0,3})城市")
            and has(r"省份?编码")
            and has(r"下单(?:当天|当日)|当天下单")
            and has(r"下单(?:日|日期)?(?:之)?后")
            and has(r"每笔退款|逐笔退款")
            and has(r"金额")
            and has(r"补0|补零|计0|为0")
            and not has(r"只算当天|只统计当天|快照|历史|排除当天|去重退款|不计")
        ),
    )
