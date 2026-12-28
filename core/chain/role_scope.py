"""识别问句中要求分开绑定的实体角色，不依赖具体数据库对象。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .semantic_terms import semantic_text


@dataclass(frozen=True, slots=True)
class RolePlan:
    optional_holder: bool = False
    paired_events: bool = False
    outgoing_recipient: bool = False
    repeat_on_refund: bool = False

    def guidance(self) -> list[str]:
        notes = []
        if self.optional_holder:
            notes.append(
                "保留未匹配的对象记录。对象类型只按问句指定的编码限定，不能在关联中另加冲突的类型。"
                "用对象ID左连接账户的资金账号，右侧未删除条件放在 ON，持有人用户ID取账户一侧。"
            )
        if self.paired_events:
            notes.append(
                "外层只输出题目指定的交易，另一类交易用相关 EXISTS 验证同一账号、同币种和同一自然日。"
                "两侧分别限定成功与未删除，子查询别名只在子查询内使用，每笔外层流水只返回一次。"
            )
        if self.outgoing_recipient:
            notes.append(
                "转账支出流水自身账号是付款方，对方账号关联收款账户。风险等级取收款账户，"
                "交易币种、去重付款账号和本金均取支出流水。分组与排序也要使用对应来源。"
            )
        if self.repeat_on_refund:
            notes.append(
                "订单表需要两个独立别名。先用退款关联的订单号找到原订单及买家，再找同一买家的其他订单。"
                "比较其他订单日期和退款日期，要求两订单号不同。输出原订单号，买家从原订单读取，组合去重。"
            )
        return notes


def role_plan(question: str) -> RolePlan:
    if not question or re.search(r"已有\s*SQL|\b(?:select|with)\b", question, re.I):
        return RolePlan()
    q = semantic_text(question).casefold()

    def has(pattern):
        return bool(re.search(pattern, q))

    deleted = has(r"未删除|未删|没有删除|排除已删|剔除已删")
    return RolePlan(
        optional_holder=(
            deleted
            and has(r"对象类型(?:编码)?(?:为|是|=|只选|仅取|只取|限定为)?\d+")
            and has(r"对象id|对象编号")
            and has(r"资金账号|账户号")
            and has(r"持有人|持有者|户主")
            and has(r"找不到|查不到|未匹配|匹配不到|没有匹配|未找到")
            and has(r"留空|为?null|空值")
            and not has(r"只保留匹配|排除未匹配|不保留|无需关联|不要关联")
        ),
        paired_events=(
            deleted
            and has(r"成功")
            and has(r"充值|充过值")
            and has(r"非充值|其他类型|其它类型")
            and has(r"同(?:一|个|一个)?(?:自然)?[日天]|当[天日]")
            and has(r"(?:相同|同(?:一|个|一个)?)(?:交易)?币种|币种相同")
            and has(r"(?:同(?:一|个|一个)?|本|某个)(?:资金)?账[号户]")
            and has(r"只给一次|只列一次|一次|不重复|去重|别重复")
            and not has(r"不同币种|跨币种|不同账号|未成功|失败|不去重|没有充值|不存在|不要求")
        ),
        outgoing_recipient=(
            has(r"转账支出|转出")
            and has(r"收款方|收款人|收款(?:资金)?账户")
            and has(r"对方账[号户]")
            and has(r"付款(?:方)?账[号户]")
            and has(r"不同|去重")
            and has(r"风险等级")
            and has(r"交易币种|流水币种")
            and has(r"本金")
            and not has(r"转账收入|到账金额|不去重|不按|无需关联")
        ),
        repeat_on_refund=(
            has(r"退款(?:当[天日]|同[天日]|的?那[天日])|(?:同[天日]|当[天日]).{0,8}退款")
            and has(r"买家|用户|购买者")
            and has(r"(?:其他|其它|别的|另外|另一笔|新下的|新)订?单")
            and has(r"订单号|订单id")
            and has(r"不同|不等|不是同一|不能相同|不得相同")
            and has(r"不重复|去重|唯一组合|只列一次|仅列一次")
            and not has(r"没有其他|未下单|不去重|不需要其他|不要求|不同买家|不同用户")
        ),
    )
