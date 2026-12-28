"""账户历史与转账方向的语义。保留账号、持有人、账户币种和流水币种的区别。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .semantic_terms import transaction_text
from .transaction_intent import transaction_check


@dataclass(frozen=True, slots=True)
class LedgerIntent:
    # 资格先在账号内判断，再按报表维度投影，不能对不同币种重复判定。
    partition_status: str = ""
    excluded_status: str = ""
    preserve_accounts: bool = False
    event_currency: bool = False
    direction: str = ""
    party_attribute: str = ""
    receiver_first: bool = False
    positive_side: str = ""
    optional_party: str = ""

    def guidance(self) -> list[str]:
        if self.partition_status:
            return [
                f"先按本方账号汇总未删除流水，以 MAX(CASE WHEN 状态为{self.partition_status} THEN 1 ELSE 0 END) "
                "得到标志。未删除账户 LEFT JOIN 该汇总，仅按账号匹配。标志为1、为0、为NULL分别表示有过、"
                "有流水但未曾有过、无流水。对账户维度分组后分别条件计数，三类互斥。"
            ]
        if self.excluded_status:
            return [
                f"以相关 NOT EXISTS 剔除有未删除{self.excluded_status}流水的整个账号，子查询只关联本方账号，"
                "不关联币种。外层账户与流水内连接，各自未删除，全状态计笔数，按流水币种分组，账号去重。"
            ]
        if self.preserve_accounts:
            return [
                f"从未删除账户 LEFT JOIN 流水。未删除、成功、{self.direction}条件均放在 ON。"
                "COUNT(流水单号)统计笔数，空对方账号仅在 COUNT(DISTINCT NULLIF(对方账号,'')) 中忽略。"
            ]
        if self.optional_party:
            required = "付款" if self.optional_party == "收款" else "收款"
            own = (self.direction == "转账支出") == (required == "付款")
            left, right = ("本方", "对方") if own else ("对方", "本方")
            return [
                f"从未删除的成功{self.direction}流水 t 出发。用{left}账号 INNER JOIN {required}账户 a，"
                f"用{right}账号 LEFT JOIN {self.optional_party}账户 b，两边均在各自 ON 限定账户未删除。"
                "按 a 的开户渠道与 t 的币种分组，SUM(t.本金)计全部，"
                "SUM(CASE WHEN b.账号 IS NULL THEN t.本金 ELSE 0 END)计失配。WHERE 不筛 b。"
            ]
        if self.positive_side:
            return [
                "只写单层 SELECT，禁用 WITH、UNION、子查询和流水自连接。成功转账支出、收入共用流水 t，"
                "账户表 JOIN 两次，ON 中直接用 CASE WHEN 支出 THEN 本方账号 ELSE 对方账号 END 匹配付款账户，"
                "收款账户相反，三者均未删除。"
                f"只输出并按双方账户的{self.party_attribute}和交易币种分组，另输出 "
                f"SUM(CASE WHEN 类型为{self.positive_side} THEN 本金 ELSE -本金 END)。"
            ]
        if self.party_attribute:
            mapping = {
                "转账支出": "付款为本方，收款为对方",
                "转账收入": "收款为本方，付款为对方",
            }[self.direction]
            return [
                f"流水表只读一次，限成功{self.direction}。"
                f"{mapping}。两边分别 INNER JOIN 同一资金账户表，三者都排除已删。"
                f"按付款和收款各自账户的{self.party_attribute}及流水币种分组。对流水本金求和。"
            ]
        return []


# 只在交易语境中规范角色词形。不能把“本方”预先固定成付款人。
_WORDS = {
    "转入流水": "收入流水",
    "转出流水": "支出流水",
    "交易明细": "流水",
    "交易记录": "流水",
    "原币币种": "交易币种",
    "到账端": "收款方",
    "汇款人": "付款人",
    "风险档位": "风险等级",
    "用户标识": "用户ID",
    "持有人ID": "用户ID",
    "没成功过": "从未成功",
    "没失败过": "从未失败",
}
_FORMS = re.compile("|".join(sorted(_WORDS, key=len, reverse=True)))
_NEVER = r"从未|未曾|不曾|从来没(?:有)?|一直没(?:有)?过?|一次(?:也|都)没(?:有)?|没(?:有)?过|没有(?:任何|一笔)?"
_OUT = r"转账支出|转出|支出(?:流水|本金|金额|记录)?"
_IN = r"转账收入|转入|收入(?:流水|本金|金额|记录)?"
_PARTY = r"(付款|收款)(?:人|方)?的?(?:资金)?(?:账户)?的?(风险等级|开户渠道|类型|用户ID)"


def _optional_party(q: str, direction: str) -> str:
    """一端必须匹配、另一端失配也计入总额。仅在范围与维度均明确时提示。"""
    if direction not in ("转账支出", "转账收入") or not re.search("本金(?:总额|总和|合计|之和)", q):
        return ""
    if re.search("只算失配|只列失配|双方都必须|两端都必须|不计入|只统计失配|占比|比例|笔数", q):
        return ""
    missing = r"查不到|没查到|没有查到|找不到|未找到|未匹配|匹配不到|失配"
    for required, optional in (("付款", "收款"), ("收款", "付款")):
        own = (direction == "转账支出") == (required == "付款")
        left, right = ("本方", "对方") if own else ("对方", "本方")
        if all(
            re.search(pattern, q)
            for pattern in (
                rf"{required}(?:方|人)?(?:账户)?(?:按|用|取){left}账号.{{0,10}}(?:必须|务必|一定)(?:能)?(?:查到|找到|匹配)",
                rf"{optional}(?:方|人)?(?:账户)?(?:按|用|取){right}账号.{{0,6}}(?:{missing}).{{0,4}}(?:计入|保留|算)",
                rf"{required}(?:方|人)?(?:账户)?的?开户渠道",
                rf"(?:{missing})(?:的)?{optional}.{{0,8}}本金",
            )
        ):
            return optional
    return ""


def _parties(q: str) -> LedgerIntent:
    """先确定输出的双方属性，再决定每种交易方向对应的账号。"""
    fields = re.findall(_PARTY, q)
    if (
        len(fields) < 2
        or {role for role, _ in fields} != {"付款", "收款"}
        or len({a for _, a in fields}) != 1
    ):
        return LedgerIntent()
    if not all(
        re.search(p, q)
        for p in (
            "双方|两端|两边|两个(?:资金)?账户",
            "匹配|查询?得到|查到|找到|都存在|均存在|均需存在|找得到",
            "本方|自身账号|自己账号",
            "对方",
            "本金",
            "合计|汇总|总额|之和|总和|总计",
        )
    ) or re.search(
        r"不匹配|匹配不到|未匹配|找不到|没有匹配|查不到|不要求|同一账户|同一用户|同一人|自转|相同|一致|不同(?:的)?(?:账户|用户)"
        r"|互换|交易对|逐笔|只列.{0,6}(?:不平|不等|大于|小于)|笔数|差异非零|绝对值|未成功|失败|处理中|同一持有人|同名|同一客户|仅看一边|单边不|不含单边|排除单边|双方都有|都发生过",
        q,
    ):
        return LedgerIntent()
    out, incoming = bool(re.search(_OUT, q)), bool(re.search(_IN, q))
    if not out and not incoming:
        return LedgerIntent()
    direction = "转账支出" if out else "转账收入"
    positive = ""
    # 主动的给付表达也标出了方向。与流水定义冲突时不推断角色。
    if re.search(
        r"(?:支出|转出)[^,。;]{0,8}对方(?:账号)?(?:付给|转给|汇给)本方|(?:收入|转入)[^,。;]{0,8}本方(?:账号)?(?:付给|转给|汇给)对方",
        q,
    ):
        return LedgerIntent()
    if out and incoming:
        direction = "双向"
        if not re.search(
            r"单边|单侧|只有一边|只有一方|缺一边|缺的一边|一边没有|一边缺|只有收入|只有支出"
            r"|(?:仅|只)(?:能)?(?:查到|找到|存在|有|匹配到)一(?:边|侧|方)(?:的)?(?:流水|记录)?(?:的)?(?:也|仍)(?:要|须|需)?(?:算|计|列|保留|统计|展示)",
            q,
        ) or re.search(r"一[边侧方].{0,6}不(?:计|列|算|保留|统计)|只(?:查|算|看|列)两边", q):
            return LedgerIntent()
        sides = [
            kind
            for first, second, kind in ((_OUT, _IN, "转账支出"), (_IN, _OUT, "转账收入"))
            if re.search(
                rf"(?:{first})(?:流水|记录|的|本金|合计|总计|总额|总和|之和|金额)*[减扣-](?:去|除|掉)?(?:{second})",
                q,
            )
        ]
        if len(sides) != 1 or re.search("支出.{0,6}本方是收款|收入.{0,6}本方是付款", q):
            return LedgerIntent()
        positive = sides[0]
    else:
        payer, receiver = ("付款", "收款") if out else ("收款", "付款")
        if re.search(
            rf"{payer}.{{0,3}}(?:按|用|是|看)对方|{receiver}.{{0,3}}(?:按|用|是|看)本方|本方(?:资金)?账号(?:作为|是|指){receiver}|对方账号(?:作为|是|指){payer}",
            q,
        ):
            return LedgerIntent()
        if re.search("差额|减去|相减|差值", q):
            return LedgerIntent()
    return LedgerIntent(
        direction=direction,
        party_attribute=fields[-1][1],
        receiver_first=fields[-2][0] == "收款",
        positive_side=positive,
        event_currency=True,
    )


def ledger_intent(question: str) -> LedgerIntent:
    if not question:
        return LedgerIntent()
    q = _FORMS.sub(lambda m: _WORDS[m[0]], transaction_text(question))

    def has(pattern):
        return bool(re.search(pattern, q, re.I))

    if (
        not has("流水|交易|转账")
        or not has("账户|账号")
        or has(
            r"已有SQL|\b(?:select|with|union)\b|跨库|租户|权限|不限删除|不排除|保留已删|包括已删|不要求|无需|不必|并非"
            r"|人民币|美元|CNY|USD|EUR|近.{0,3}天|本月|当日|当天|同日|最近|过去|本周|期间|日期|指定|本年|去年|时间"
            r"|手续费|实际金额|充值|提现|退款|黑名单|高风险|低风险|中风险|正常账户|冻结账户|仅限|排序|升序|降序"
            r"|同一?币种|该币种|币种相同|按币种分别判断|不按交易币种|同一?渠道|金额大于|总额大于|仅统计.{0,4}成功过|排除初始|不包括初始化|排除处理中|排除失败流水|剔除失败流水"
        )
    ):
        return LedgerIntent()
    # “未删除的资金账号”与“对方账号”语义不同，后者不代表要求匹配账户表。
    status = transaction_check(q.replace("资金账号", "资金账户"))
    if not status.active or not {"owner", "event"} <= set(status.active_roles):
        return LedgerIntent()
    denied = [
        s
        for s in ("成功", "失败")
        if has(rf"(?:{_NEVER}).{{0,4}}{s}|{s}.{{0,3}}(?:过的|过就|过都).{{0,6}}(?:排除|剔除)")
    ]
    if (
        len(denied) == 1
        and has(
            "账号数|账户数|户数|多少个?(?:账号|账户)|账户数量|各有多少|多少户|几个(?:账号|账户)"
        )
        and has(
            r"(?:没有(?:过|任何)?|从未(?:发生过)?|无|从没(?:有)?|未发生过|没发生过|未产生过)(?:一笔|任何)?(?:交易|流水)"
        )
        and has(
            r"有(?:过)?(?:交易|流水)|发生过(?:交易|流水)|产生过(?:交易|流水)|至少一笔(?:流水|交易)"
        )
        and has(rf"(?:有|至少|曾经|发生过).{{0,6}}{denied[0]}|{denied[0]}过的")
        and has(r"三类|3类|三组|3组|三种|三档|分成|分为|分到|三项|三列|三种情况|三部分")
        and not has(
            r"对方|本金|交易类型|支付渠道|笔数|次数|总流水数|流水总数|只(?:统计|算|看)失败|全部失败|失败才算|初始不算"
        )
    ):
        return LedgerIntent(partition_status=denied[0])
    if (
        len(denied) == 1
        and status.status == "any"
        and status.event_currency
        and has(r"(?:跨|任何|任意|所有|任一|一个).{0,5}币种|整个账号|整户|整体排除|整个账户")
        and has(r"(?:有|发生过).{0,5}(?:流水|交易)")
        and has(r"去重(?:资金)?账[号户]|不同(?:资金)?账[号户]|账[户号](?:去重|不重复)")
        and has("笔数|多少笔|交易数|流水数")
        and not has(r"转账|交易类型|仅看|仅包含|无流水|没流水|没有流水|没有交易|本金|账[号户]币种")
    ):
        return LedgerIntent(excluded_status=denied[0], event_currency=True)
    if (
        has("成功")
        and has("对方")
        and has("空串|空字符串")
        and has("NULL")
        and has("去重|不同")
        and has("笔数|几笔|次数|多少笔")
        # 两项指标可能只共享账户范围。对方账号按更大范围去重时，
        # 不能将成功和转账方向提升为整个 JOIN 的公共条件。
        and status.status != "any"
        and not has(
            r"(?:所有|全部|全量|各种|任意|一切)(?:的)?(?:未删(?:除)?的?)?(?:流水|交易|状态|类型)"
            r"|(?:不限制?|不分|不区分|无论|不管|不看|不论).{0,8}(?:状态|类型|成功|方向)"
            r"|(?:状态|类型|方向).{0,6}(?:不限|都算|都计|均计|均算)"
        )
        and has(r"所有|全部|每个|每一|均列|都要列")
        and has(r"(?:填|记|写|补|算|显示|置)(?:为|作)?[0零]")
        and not has(
            "只列有|只看有|仅列有|只保留有|失败|排除未|未匹配不|没有.{0,6}不列|未成功的流水|未成功的交易|非成功|不成功|排除成功|仅看未成功"
        )
    ):
        kinds = [kind for word, kind in ((_OUT, "转账支出"), (_IN, "转账收入")) if has(word)]
        if len(kinds) == 1:
            return LedgerIntent(preserve_accounts=True, direction=kinds[0])
    if status.status == "成功" and status.event_currency:
        if optional := _optional_party(q, status.kind):
            return LedgerIntent(optional_party=optional, direction=status.kind, event_currency=True)
        return _parties(q)
    return LedgerIntent()
