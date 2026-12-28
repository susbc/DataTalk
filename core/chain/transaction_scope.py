"""从各个分句独立抽取交易约束，不要求整句符合某一种报表模板。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .semantic_terms import transaction_text


@dataclass(frozen=True, slots=True)
class TransactionScope:
    # 交易状态的量词与流水的方向是两个独立的轴。
    history: tuple[tuple[str, str], ...] = ()
    directions: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    currency: str = ""
    include_idle: bool = False
    weighted_share: bool = False
    tiers: bool = False
    compare_balance: str = ""
    prior: bool = False
    named_channel: bool = False
    non_success: bool = False
    # 同一账户在不同交易类型上的状态要求分别判断，不能合并为单行过滤。
    type_history: tuple[tuple[str, str], ...] = ()

    role_bindings_given: bool = False
    explicit_status_comparison: bool = False

    def guidance(self, *, join_planned: bool = False) -> list[str]:
        notes = []
        if self.history or self.type_history:
            labels = [
                f"{status}{'至少一笔' if quantifier == 'some' else '一笔也没有'}"
                for status, quantifier in self.history + self.type_history
            ]
            notes.append(
                "对每个本方账号分别判断"
                + "、".join(labels)
                + "。用 EXISTS 或条件聚合检查整个账号的历史，勿先删掉反例行。"
            )
        if self.non_success and not self.explicit_status_comparison:
            notes.append("未成功按交易状态不等于成功判断，处理中等其他非成功状态也在范围内。")
        # 已经要求保留主表的一般规划会按实际关联元数据提供 ON 条件。
        if self.include_idle and not join_planned:
            notes.append(
                "账户保留无流水者。用 LEFT JOIN，仅约束流水的条件放 ON，以流水记录键区分零笔与非零笔。"
            )
        if self.roles and self.directions and not self.role_bindings_given:
            sides = [
                f"{d}时本方为" + ("付款方" if d == "支出" else "收款方") for d in self.directions
            ]
            notes.append(
                "，".join(sides) + "。对方是另一端。双方的账户属性分别绑定，按方向还原收付款角色。"
            )
        if self.currency:
            notes.append("分组币种来自" + self.currency + "。")
        if self.weighted_share:
            notes.append(
                "本金份额按本金合计相除，子集条件只在分子中判断。先乘 1.0 再除，按题意处理零分母。"
            )
        if self.tiers:
            notes.append(
                "相等的累计值共用档位。先按主体汇总，再按汇总值 DENSE_RANK，最后在外层取指定范围。"
            )
        if self.compare_balance:
            notes.append(
                "比较时从资金账户取"
                + self.compare_balance
                + "，从流水取逐笔金额。差额按问题中的方向相减。"
            )
        if self.prior:
            notes.append(
                "在规定范围内按业务顺序用 LAG 取紧邻上一笔，外层再比较，不给缺失的上一笔补零。"
            )
        if self.named_channel:
            notes.append("支付渠道按原问题给出的编码取值，保留大小写和标点。")
        return notes


_EXCLUDE = r"从(?:来)?没(?:有)?|从未|不曾|未曾|没(?:有)?过|一直没(?:有)?|没有(?:一笔|任何)?|一笔(?:都|也)没(?:有)?"
_PRESENT = r"至少(?:有过?|发生过)?一笔|(?:发生|出现|产生)过|有过|曾(?:经)?有"
_OUT = r"(?:转出|汇出)(?!(?:资金)?(?:账户|账号|人|方|户))|转账支出|支出(?:类|方向|记录|流水|本金|金额|[与和、及]收入)|收入[与和、及]支出"
_IN = r"(?:转入|汇入)(?!(?:资金)?(?:账户|账号|人|方|户))|转账收入|收入(?:类|方向|记录|流水|本金|金额|[与和、及]支出)|支出[与和、及]收入"


def _history(clauses: list[str]) -> tuple[tuple[str, str], ...]:
    result = []
    for status in ("成功", "失败", "处理中", "已撤销"):
        seen = set()
        for clause in clauses:
            if re.search(
                "没有.{0,6}时|没有.{0,6}则|没有.{0,6}的情况下|若|如果|否则|填[0零]|记[0零]|为[0零]|没有则|缺失|(?:金额|笔数)记|不足|从未.{0,5}以外|排除(?:从未|没有)|除非|尚不|不曾有过",
                clause,
            ):
                continue
            if status not in clause or re.search(
                "交易并没有成功|非成功|(?<!从)未成功|不成功|不算失败|不是失败|状态码", clause
            ):
                continue
            if re.search(
                rf"(?:{_EXCLUDE})(?:有过|发生过|出现过|发生|出现|任何|一笔|交易|流水|的|未删除)*{status}|{status}(?:交易|流水)?(?:一次|一笔)?(?:也|都)没(?:有)?",
                clause,
            ):
                seen.add("none")
            elif re.search(
                rf"(?:{_PRESENT})(?:一笔|的|交易|流水)*{status}|{status}过(?:的|且|但|$)", clause
            ):
                seen.add("some")
        if len(seen) == 1:
            result.append((status, seen.pop()))
    return tuple(result)


def transaction_scope(question: str) -> TransactionScope:
    if not question:
        return TransactionScope()
    if re.search(r"(?ai)\b(?:select|with|union|delete|update|insert)\b", question):
        return TransactionScope()
    q = transaction_text(question)

    def has(pattern):
        return re.search(pattern, q, re.I) is not None

    if not has(r"流水|交易|转账|充值|提现") or has(
        r"已有SQL|改写SQL|优化SQL|是什么意思|字段定义|解释一下|举例|假设|是否可以|如何配置|\b(?:select|with|union)\b|租户|跨库|权限|改为|并非|而不是|忽略上文|不要求|不需要|不必|无需|不用|不再|取消条件|仅解释|不要使用"
    ):
        return TransactionScope()
    clauses = re.split(r"[,;。!?、]", q)
    accounts = has("账户|账号")
    temporal = has(
        "[012][0-9]{3}年|今天|昨天|每日|每月|当月|上月|去年|最近|本月|今年|指定|以来|日内|过去|期间|当日|同日|近[0-9一二三四五六七八九十]+天"
    )
    history: tuple[tuple[str, str], ...] = ()
    type_history: tuple[tuple[str, str], ...] = ()
    if (
        accounts
        and not temporal
        and has("成功")
        and has("充值|提现")
        # 「有成功交易但从未成功提现」含两种资格。只识别出否定类型时，
        # 保留已有的双子查询规划，避免单侧的资格覆盖另一侧。
        and not has("有(?:过)?成功(?:交易|流水).{0,8}(?:但|却|而|且|只是)")
        and not has(
            "交易对手|持有人|按用户|每人|对方|转账|三类|(?:有|没有).{0,8}时|按[各每]?币种|同一?币种|分别计数|排除从未|如果|填零|填0|记零|记0|也列|不曾有过|除外|不含|不包括|不算|未成功过|非成功|不成功|失败|(?<!从)未成功|只统计无"
        )
    ):
        # 仅采纳靠近事件的量词。全局的「成功充值」不自动成为账户资格。
        selected = []
        for kind in ("充值", "提现"):
            neg = has(rf"(?:{_EXCLUDE})(?:发生过|有过|一笔|的|未删除)*成功的?{kind}")
            pos = has(rf"(?<!没)(?<!未)(?:既|又|还|(?:{_PRESENT}))(?:一笔|的)*成功的?{kind}")
            if neg != pos:
                selected.append(("成功" + kind, "none" if neg else "some"))
        if len(selected) > 1 or any(mode == "none" for _, mode in selected):
            type_history = tuple(selected)
    if (
        accounts
        and not temporal
        and not has(
            "部分|每个渠道|各(?:个)?渠道|排除从未|排除没有|按渠道|按支付渠道|对方|持有人|用户名下|按用户|所有人|每人|充值|提现|转账|同一?渠道|同一?币种|该币种|三类|分为|分成|同时分列|分别计数"
        )
    ):
        history = _history(clauses)
    idle = bool(
        accounts
        and not has(
            "对方|无交易日|持有人|流水也要保留|没有账户|未匹配账户|没有匹配账户|没有资金账户"
        )
        and has(
            "没有流水|无流水|没交易|无交易|没有交易|没有任何流水|没有任何交易|从未发生交易|从未成功(?:充值|提现)|不存在这种(?:充值|提现)|两种都没有的账户"
        )
        and has("也要|也算|保留|也返回|也列|也显示|补零|填零|填0")
        and not has("不保留|不要|剔除无|排除无|不列|只统计有")
    )
    non_success = has(
        "非成功(?:交易|流水)|(?<!从)未成功(?:的)?(?:交易|流水)|交易状态(?:并)?不是成功|交易并没有成功"
    ) and not has(
        "不含|不包括|不算|从未|只有失败|仅限失败|失败和|仅统计失败|不包含|除了|以外|排除(?:未|非)成功|剔除(?:未|非)成功|非成功率|不要(?:未|非)成功|没(?:有)?(?:未|非)成功"
    )
    directions = tuple(name for name, pat in (("支出", _OUT), ("收入", _IN)) if has(pat))
    roles = tuple(
        name
        for name, pat in (
            ("付款", r"付款|付方|付款户|付出方|转出户|汇款人"),
            ("收款", r"收款|收方|接收方|转入户|收钱人|收款户"),
        )
        if has(pat)
    )
    if (
        len(roles) < 2
        or not has("本方|对方|双方|两端|双边|两侧|两个资金账户|两个账户")
        or has(
            "排除转账|排除(?:收入|支出)|只算一边|不包括|不含|并不|不算转|本方.{0,5}对方.{0,5}互换|反向流水|对应的收入|对应的支出|匹配收入|匹配支出|反过来定义"
        )
    ):
        roles = ()

    # 单向交易的两端若已有明确匹配指令，避免重复解释时稀释字段归属。
    role_bindings_given = False
    if roles and len(directions) == 1:
        owner = r"(?:流水)?(?:自身|本方|自己)(?:资金)?(?:账户|账号)"
        peer = r"(?:流水)?对方(?:资金)?(?:账户|账号)"
        payer, recipient = (owner, peer) if directions[0] == "支出" else (peer, owner)

        def bound(role, target):
            return has(rf"{role}(?:方|人)?(?:用|取|按|是|对应|使用|来自|匹配)(?:的)?{target}")

        role_bindings_given = bound("付款", payer) and bound("收款", recipient)

    def grouped(pattern):
        return any(
            re.search(
                rf"(?:按|分组|各|每种|每个|每类).{{0,18}}(?:{pattern})|(?:{pattern}).{{0,8}}(?:分组|分开|分别汇总|拆分)",
                c,
            )
            for c in clauses
        )

    event = grouped("交易币种|流水币种")
    owner = grouped("开户币种|账户币种")
    currency = ""
    if (
        accounts
        and not has(
            "同币种|相同币种|币种相同|按账号和币种|不分币种|不按|不限币种|账户币种.{0,6}交易币种|交易币种.{0,6}账户币种"
        )
        and event != owner
    ):
        currency = "流水" if event else "资金账户"
    weighted = (
        has("本金")
        and has("占比|占.{0,10}本金|比重|比例|份额|除以")
        and has("总额|总本金|全部|所有|合计|总和")
        and not has(
            "手续费|笔数|平均|逐笔|每笔|和余额|余额|除以(?:账号|账户|天)|与.{0,8}的比|相除|对比|百分|实际|不计|不含|不算|相比|环比|同比|倍数|增长"
        )
    )
    tiers = (
        accounts
        and has("累计|合计|总额|总和|汇总")
        and has("档|等级并列|不跳号|连续名次|密集排名")
        and has("同额|金额相同|并列|相同.{0,4}一档|同一档|同档|不跳号|密集排名")
        and not has(
            "跳过|允许跳号|并列后跳|留空名次|打破|风险档|不含并列|不保留并列|倒数|不并列|同额时按"
        )
    )
    balance = ""
    if (
        accounts
        and has("本金|手续费")
        and has("高于|少于|超出|低于|超过|多出|差额|差值|大于|小于|比.{0,15}[多少高低]")
        and not has(
            "平均|合计|总计|累计|汇总|总额|总和|交易后余额|交易前余额|余额变化|历史余额|平均余额|转账双方|收款账户|对方账户|扣减后"
        )
    ):
        choices = [field for field in ("冻结余额", "可用余额") if has(field)]
        if len(choices) == 1:
            balance = choices[0]
    prior = (
        has("上一笔|前一笔|上笔|前一条|相邻两笔")
        and has("变化|升高|下降|涨|跌|小于|大于|高于|低于|多收|少收|差额|差值")
        and not has("默认|首笔|补零|补0|第一笔|前两笔|缺失|下一笔|上一笔.{0,6}不存在")
    )
    channel = has(
        r"(?:支付)?渠道(?:码|代码|编码|标识|取值)?(?:为|是|用|=|:)?[“‘']?[a-z][a-z0-9_-]{1,30}|[a-z][a-z0-9_-]{1,30}(?:支付)?渠道"
    ) and not has(
        "开户渠道|非.{0,5}渠道|不含|渠道(?:编码|代码)?(?:为|是)?(?:null|id)|排除渠道|渠道为空|渠道不为|举例|示例|例如|不按|所有渠道|不限渠道|任意渠道"
    )
    return TransactionScope(
        history=history,
        directions=directions,
        roles=roles,
        currency=currency,
        include_idle=idle,
        weighted_share=weighted,
        tiers=tiers,
        compare_balance=balance,
        prior=prior,
        named_channel=channel,
        non_success=non_success,
        explicit_status_comparison=has("交易状态(?:并)?(?:不是|不等于|<>|!=)成功"),
        type_history=type_history,
        role_bindings_given=role_bindings_given,
    )
