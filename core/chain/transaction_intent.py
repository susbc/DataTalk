"""交易问题的语义槽。分开记录总体、指标内筛选、账号资格与顺序，
使重述能共享校验规则，也避免把某项指标的条件用作全局过滤。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import re

from .semantic_terms import transaction_text


@dataclass(frozen=True, slots=True)
class TransactionIntent:
    active: bool = False
    active_roles: tuple[str, ...] = ()
    status: str = ""
    kind: str = ""
    excluded_success: str = ""
    event_currency: bool = False
    positive_fee: bool = False
    fee_extremum: str = ""
    keep_free: bool = False
    ratio_basis: str = ""
    separate_numerator: bool = False
    chronological: bool = False
    comparison: str = ""
    fee_ordinal: str = ""
    holder_flag: bool = False
    since_listing: bool = False
    restrict_totals: bool = False
    paired_channels: bool = False
    # 类型集合只限定条件指标，和全局的单一交易类型分开表达。
    principal_types: tuple[str, ...] = ()
    channel_label: str = ""
    channel_code: str = ""
    rank_limit: int = 0

    @property
    def has_scoped_operation(self) -> bool:
        """已定位到窗口、排除子查询或关联角色时，局部规则不足以描述完整作用域。"""
        return bool(
            self.excluded_success
            or self.chronological
            or self.fee_ordinal
            or self.fee_extremum
            or self.ratio_basis
            or self.holder_flag
            or self.since_listing
            or self.paired_channels
        )

    def guidance(self) -> list[str]:
        notes = []
        if self.channel_code:
            notes.append("支付渠道按问句给出的英文编码精确匹配，保留大小写，勿以中文展示名代替。")
        if self.principal_types:
            subset = "、".join(self.principal_types)
            notes.append(
                f"先取全部合格流水。总额、分母和除零检查都使用 SUM(本金)。仅在分子判断交易类型属于{subset}，"
                "用 1.0 * SUM(CASE WHEN 条件 THEN 本金 ELSE 0 END) / NULLIF(SUM(本金),0)。"
            )
        if self.ratio_basis == "charged":
            columns = "另列收费笔数。" if self.separate_numerator else "不另列分子。"
            notes.append(
                "总笔数用 COUNT(*)，正手续费仅限定分子，比例用 1.0 * SUM(CASE WHEN 手续费>0 THEN 1 ELSE 0 END)"
                " / COUNT(*)。" + columns
            )
        if self.rank_limit:
            notes.append(
                "先按指定维度和账号汇总金额。金额并列同档，DENSE_RANK 的窗口按分区维度拆分，"
                f"只按汇总金额排名。在最外层 WHERE 取档位 <= {self.rank_limit}，不用同层 HAVING 或 LIMIT。"
            )
        return notes


def _payment_channel(question: str) -> tuple[str, str]:
    """只读出相邻的显示名和编码。并列渠道、否定、开户渠道不能替换成流水等值条件。"""
    if re.search(
        r"开户渠道|开通渠道|不(?:是|含|限|要|走|包括|看|用)|排除(?!已删)|除外|以外|非.{0,6}渠道|或者|其他渠道|示例|举例|例如|比如",
        question,
    ):
        return "", ""
    label = r"(?:银联|微信支付|微信|支付宝|对公转账|银行卡|网银|现金|云闪付)"
    if re.search(
        rf"(?:非|除了?|并非|排除|不要|过滤掉|不走|不看|不含|不包括|剔除|除去).{{0,3}}{label}",
        question,
    ):
        return "", ""
    code = r"[A-Za-z][A-Za-z0-9_-]{1,31}"
    pairs = re.findall(
        rf"({label})(?:支付)?(?:渠道|通道)?\s*[(（]\s*(?:渠道)?(?:编码|代码|码)?[：:为是= ]*({code})\s*[）)]",
        question,
    )
    pairs.extend(
        (name, token)
        for token, name in re.findall(
            rf"(?<![A-Za-z0-9_-])({code})\s*[(（]\s*({label})(?:渠道|通道)?\s*[）)]", question
        )
    )
    pairs.extend(
        re.findall(
            rf"({label})(?:支付)?(?:渠道|通道)?[，, ]*(?:渠道)?(?:代码|编码)(?:为|是|[=:：])?\s*[\x22\x27‘“]?({code})(?![A-Za-z0-9_-])",
            question,
        )
    )
    if len(set(pairs)) != 1 or len(set(re.findall(label, question))) != 1:
        return "", ""
    return pairs[0]


def _principal_subset(text: str) -> tuple[str, ...]:
    """仅在分子、分母和零值约定明确时推导类型集合。"""
    if (
        not re.search(
            r"(?:全部|所有|总共|总计|全体)(?:的)?(?:成功的?)?(?:流水|交易)|成功(?:流水|交易)(?:的)?(?:全部|所有|总)本金",
            text,
        )
        or not re.search(r"本金.{0,5}(?:合计|总额|总和|加总)|总本金|合计本金", text)
        or not re.search(r"占|除以|比重|比例|份额", text)
        or not re.search(
            r"(?:分母|总额|合计|总本金|总和).{0,6}[0零].{0,9}(?:null|留空|为空|空值)", text, re.I
        )
        or re.search(
            r"手续费|实际|到账|笔数|分别占|各自占|各占|各自的|(?:只看|只统计|仅统计|仅限|排除|剔除)(?:充值|提现|转账|退款|红包)|不含|不包括|以外|不计|百分|%|取整|保留.{0,3}位|四舍五入",
            text,
        )
    ):
        return ()
    kinds = r"充值|提现|转账支出|转账收入|退款|红包发放"
    group = rf"(?:{kinds})(?:(?:和|与|或|及|、|加上?|\+)(?:{kinds}))+"
    found = {tuple(sorted(set(re.findall(kinds, m)))) for m in re.findall(group, text)}
    if len(found) != 1:
        return ()
    selected = found.pop()
    if len(selected) < 2 or set(re.findall(kinds, text)) != set(selected):
        return ()
    return selected


def _rank_limit(text: str) -> int:
    if (
        not re.search("账号|账户", text)
        or not re.search(r"累计|汇总|合计|总额|总和|加总", text)
        or not re.search("本金|手续费|交易金额", text)
        or not re.search(r"并列|同档|同一档|同名次|排名不跳|不跳号|相同.{0,6}一档", text)
        or re.search(
            r"不(?:保留|含|要|算)并列|打破并列|仅取一|前后|倒数|跳过|不取头|不看头|排除头|去掉头|(?<!不)跳号排名|不取前|不看前|并列时.{0,8}(?:升序|降序|只取)",
            text,
        )
    ):
        return 0
    values = re.findall(
        r"(?:前|头)([1-9]\d{0,3}|[一二两三四五六七八九十])(?:个)?(?:档|名|位|级|层|不同金额)", text
    )
    if len(set(values)) != 1:
        return 0
    token = values[0].replace("两", "二")
    return int(token) if token.isdigit() else "零一二三四五六七八九十".index(token)


_ROLES = {
    "event": r"交易|流水|转账|充值|提现",
    "owner": r"账户|资金户",
    "listing": r"名单|上榜记录",
}
_KINDS = {
    "充值": r"充值|充过值|充入",
    "提现": r"提现|提过现",
    "转账支出": r"转账支出|转出",
    "转账收入": r"转账收入|转入",
}
_EXCLUSION = r"排除|剔除|过滤掉?|忽略|去掉|去除|略去|不含|不包括|不计|不要|不算|跳过"
_ACTIVE = rf"(?:{_EXCLUSION})(?:了|所有|全部)?(?:被|已)删|未删|没(?:有)?被?删|已删.{{0,13}}(?:不参与|不计|不算|剔除|忽略|排除|不纳入|不要|去掉|略去|跳过)"
_CONFLICT = (
    r"不要(?:排除|过滤)|不排除|既有SQL|改为|而不是|不需要筛|不要求(?:交易|账户|流水)?未删|不(?:必|用|要|需要|能)?(?:排除|过滤|剔除|去掉|忽略)已删"
    r"|保留已删|(?<!不)包括已删|(?<!不)计入已删|只(?:看|取|要)已删|含已删|(?:无论|不论|不看|不管|不限|忽略|是否).{0,4}删除(?:标|状|与否|与未|的?都)"
    r"|已删.{0,6}也(?:要|算|计|留)|已删与未删|已删和未删|删除标记不限|不限定删除"
)


def _roles(q: str) -> tuple[str, ...]:
    # 在删除短语附近判定适用的实体。可用逗号或顿号枚举多表，
    # 不能把“未删除的账户持有人的交易”误作两张表均要过滤。
    roles = set()
    for clause in re.split(r"[。;!?]", q):
        for match in re.finditer(_ACTIVE, clause):
            before, after = clause[: match.start()], clause[match.end() :]
            subject = match[0] if match[0].startswith("已删") else ""
            if re.search(r"(?:都|均|全|两边|双方|一律)(?:要|须|需)?$", before):
                subject += before[-20:]
            elif re.search(r"已删$", match[0]) and after.startswith(
                ("除", "的", "流水", "账户", "交易")
            ):
                subject += after.split(",")[0][:14]
            elif re.search(r"未删|没(?:有)?被?删", match[0]):
                # “未删除账户名下的交易”只修饰账户。
                subject += re.split(
                    r"持有人|名下|对应|产生|发生|相关|关联|(?<=账户)的|(?<=流水)的|,", after
                )[0][:12]
            for role, words in _ROLES.items():
                if re.search(words, subject):
                    roles.add(role)
    return tuple(sorted(roles))


def transaction_intent(question: str) -> TransactionIntent:
    if not question or re.search(
        r"已有\s*SQL|\b(?:select|with)\b|跨库|租户|跳过权限", question, re.I
    ):
        return TransactionIntent()
    q = transaction_text(question)
    q = re.sub(r"(?:已被|已逻辑)删", "已删", q)
    q = re.sub("不(?:包)?含已删", "排除已删", q)

    def has(pattern):
        return bool(re.search(pattern, q, re.I))

    if not has(r"交易|流水|转账|充值|提现") or has(_CONFLICT):
        return TransactionIntent()

    all_states = has(
        r"(?:不管|不论|不限|无论|不分|不区分|各种|每种|全(?:部|部的)?|所有|任意)(?:交易|流水)?状态"
        r"|状态.{0,6}(?:不筛|全部|不限|不作限制)|不限制(?:交易|流水)?状态"
        r"|状态.{0,4}(?:不限|都算|都计|都要|不限制|均计|均可)|不筛(?:选)?(?:交易)?状态|成功与否"
    )
    # “剔除已删和未成功”是保留成功，而“未删除的未成功流水”是另一范围。
    scope = re.sub(rf"(?:{_EXCLUSION})(?:已删除?(?:的记录)?[和及、与])?未成功", "仅成功", q)
    successful = bool(re.search(r"成功|做成", scope)) and not re.search(
        r"非成功|不成功|未成功|失败|成功与否|排除成功|(?<!删)除成功|只看未成功", scope
    )
    status = "any" if all_states else "成功" if successful else ""
    currency = has(r"(?:交易|流水|原始交易|交易单)(?:的)?币种|交易原币|流水原币") and not has(
        r"按(?:资金)?账户(?:的)?币种|使用(?:资金)?账户币种|按开户币种|不(?:用|按)交易币种|账户币种[和、及与]交易币种"
    )
    kinds = [kind for kind, words in _KINDS.items() if has(words)]
    kind = kinds[0] if len(kinds) == 1 else ""
    excluded = ""
    if kind and has(
        rf"(?:从(?:来)?没(?:有)?|从未|未曾|不曾|没有(?:过|任何|一笔)?|没(?:有)?过|未发生过|一次(?:也|都)没(?:有)?)(?:做过|发生过|办过)?(?:成功(?:的)?)?(?:{_KINDS[kind]})"
    ):
        if (
            has(
                r"(?:任意|任何|所有|全部|各|不分|不限|不管|无论|不论|不区分).{0,16}币种|跨币种|币种不限"
            )
            and not has(
                r"同币种|该币种|币种相同|同一币种|同一渠道|同渠道|相同渠道|最近|过去|本月|当日|同日|当天|截至|同一天|几天|[0-9]+天|若干天|本年|今年|仅限|半年"
            )
            and has(rf"成功的?(?:{_KINDS[kind]})|(?:{_KINDS[kind]}).{{0,3}}成功")
            and has(r"(?:成功的?(?:流水|交易)|(?:流水|交易)成功)")
            and not all_states
        ):
            excluded = kind
        kind = ""

    positive_fee = has(
        r"正(?:数|的|数的)?手续费|大于[0零]的?手续费|手续费(?:金额)?(?:高于零|超过零)|手续费.{0,6}(?:大于[0零]|>[0零]|为正|正数)|(?<![不未])收费(?:的)?(?:流水|交易|那笔)|收过费"
    ) and not has(r"不为正|非正|不要求.{0,4}正|不大于|为负|(?:>|大于)0[.\d]")
    keep_free = has(
        r"(?:免费|不收费|免手续费|零手续费|未收费|手续费.{0,3}[0零]).{0,12}(?:计入|计数|算|包含|包括|参与|统计|计在|保留)|(?:全部|所有|总)交易笔数|(?:笔数|计数)(?:也)?含(?:免费|不收费|零手续费)|包括免费|包含免费"
    )
    if has(
        r"不(?:计入|包括|包含|含|算|统计)(?:免费|免手续费|零手续费)|(?:免费|零手续费|不收费).{0,6}不(?:参与|计|算|纳入)|只[算看]收费"
    ):
        keep_free = False
    extremum = ""
    if (
        positive_fee
        and keep_free
        and not has(
            r"(?:全都|全部|没有|无).{0,14}(?:填|写|记)(?:为|成)?[0零]|(?:免费|不收费|免手续费|零手续费|未收费).{0,6}不(?:算|计|含|纳入|参与)|仅看收费|只统计收费"
        )
    ):
        minimum = has(r"最(?:小|低)|最低值|最少")
        maximum = has(r"最(?:大|高)|最多")
        if minimum != maximum:
            extremum = "min" if minimum else "max"

    ratio = ""
    if (
        all_states
        and has("失败")
        and has(r"占|比例|比率|失败率|除以|比重|份额")
        and not has(
            r"(?:按|用|转成|乘以)百分|%|非成功|失败或|或失败|未成功|不成功|四舍五入|截断|取整|保留\d+位|不算失败|失败以外"
        )
    ):
        if has(r"失败.{0,6}(?:笔数|次数|笔数占比)|失败率") and not has("本金|金额"):
            ratio = "count"
        elif (
            has(r"失败.{0,10}(?:本金|金额)|本金.{0,10}失败")
            and has("本金")
            and not has("笔数|实收|实际到账")
        ):
            ratio = "principal"
    separate = has(
        r"失败(?:交易|流水)?的?(?:本金|笔数|金额)(?:合计|总额|之和)?(?:、|,|和|与|及|以及|还有|并|也|再|另)|另.{0,5}失败(?:金额|本金|笔数)|单列.{0,6}失败"
    )

    sequence = (
        status == "成功"
        and has("账[号户]")
        and has("币种")
        and has(r"创建(?:时间|时刻)|发生时间")
        and has(r"(?:交易|平台|流水)单?号")
        and has(r"升序|从早到晚|早到晚|从小到大|小到大|由小到大|正序|先后|按时间顺序|时间顺序")
        and not has(r"降序|从大到小|从晚到早|从新到旧|同一(?:渠道|日期)|按天|跨币种|分渠道|倒序")
    )
    comparison = ""
    if (
        sequence
        and has(r"前(?:一|1)(?:笔|次|条)|上一(?:笔|次|条)|上次|上笔|相邻")
        and has("本金")
        and not has(
            r"前两|前二|下一笔|不低于|至少|不高于|不超过|等于|相等|持平|差值|涨幅|降幅|不含|不少于|不大于|不小于"
        )
    ):
        less = has(r"下降|减少|变少|变小|降低|下跌|缩水|少于|低于|小于|比.{0,10}(?:少|低|小)")
        greater = has(r"升高|上升|增加|变多|变大|提高|上涨|多于|高于|大于|比.{0,10}(?:多|高|大)")
        if less != greater:
            comparison = "lt" if less else "gt"

    ordinal = ""
    if (
        sequence
        and positive_fee
        and has(r"序号|第几(?:笔|次)|顺序号|第多少笔|编号|排第|序数")
        and not has(r"从[0零]|免费.{0,4}不算|没有.{0,6}也|无手续费.{0,6}也|没收.{0,6}也|补零|倒数")
    ):
        if has(r"首次|第一次|第一笔|头一笔|最早") and not has("最后"):
            ordinal = "first"
        elif has(r"最后一(?:次|笔)|最晚") and not has("首次|第一笔"):
            ordinal = "last"

    restrict_totals = has(
        r"正(?:的)?(?:本金|手续费|金额|余额)|(?:金额|本金|手续费|总额|费合计|金额合计|合计|总和|笔数|人数|账户数|账号数).{0,7}(?:为正|大于|达到|至少|超过|非零|不为[零0]|>|<|高于|低于|不低于|不为负|非负|不等于)"
    )
    listed = (
        has(r"持有人|户主|账户所属用户|开户人")
        and has(r"用户类?(?:的)?黑名单|用户类?名单|名单.{0,5}用户类")
        and all_states
    )
    holder_flag = (
        listed
        and currency
        and has(r"标记|标识|命中与否|是否.{0,5}(?:上榜|名单)")
        and has(r"本金")
        and has(r"去重|不同.{0,6}(?:用户|持有人)|持有人人数")
        and not has(r"本金.{0,8}(?:大于|非零|不为零|正数|超过)|生效中|有效期内|有效名单")
    )
    since = (
        listed
        and currency
        and has(
            r"不早于|达到或晚于|大于等于|时或其后|时及以后|及之后|及以后|含当时|含该时刻|或之后|当时或"
        )
        and has(r"总笔数|全部笔数|全部交易|所有交易|总交易数|每种.{0,6}笔数")
        and not has(r"账户币种|有效期内|生效时间|严格晚于")
    )
    paired = (
        kind == "转账支出"
        and status == "成功"
        and has(r"开户渠道|渠道开户")
        and has(r"付款|转出方|本方")
        and has(r"收款|对方|转入方")
        and has(r"双方|两个.{0,4}账户|两端|各自")
        and has("手续费")
        and has(r"是否一致|是否相同|相同|同一渠道|一致标")
        and has(r"不同|不一致|否则")
        and not has(
            r"未匹配|找不到|也保留|未成功|不比较|非成功|不要求双方|匹配不到|不同时为1|不同(?:填|为|记)[1一]|相同(?:填|为|记)[0零]|未找到"
        )
    )
    channel_label, channel_code = _payment_channel(question)
    subset = _principal_subset(q) if status == "成功" else ()
    charged = (
        positive_fee
        and has("笔数|次数|多少笔")
        and has("比例|覆盖率|比重|占比|占.{0,6}(?:总|所有|全部)(?:交易)?笔数")
        and not has(
            "手续费率|金额占|百分|取整|舍入|保留.{0,2}位|不收费的笔数|占本金|失败|不收手续费的|手续费为零的|不含免费"
        )
    )
    if charged:
        ratio = "charged"
        separate = has(
            r"(?:正手续费|手续费大于[0零]|有手续费|收费|收过费|收取手续费).{0,4}(?:笔数|次数)(?:、|,|及|和|与|以及|还有|另|并)|另列.{0,8}笔数|单列.{0,8}笔数"
        )
    return TransactionIntent(
        channel_label=channel_label,
        channel_code=channel_code,
        principal_types=subset,
        rank_limit=_rank_limit(q),
        active=has(_ACTIVE),
        active_roles=_roles(q),
        status=status,
        kind=kind,
        excluded_success=excluded,
        event_currency=currency,
        positive_fee=positive_fee,
        fee_extremum=extremum,
        keep_free=keep_free,
        ratio_basis=ratio,
        separate_numerator=separate,
        chronological=sequence,
        comparison=comparison,
        fee_ordinal=ordinal,
        holder_flag=holder_flag,
        since_listing=since,
        restrict_totals=restrict_totals,
        paired_channels=paired,
    )


@dataclass(frozen=True, slots=True)
class TransactionCheck(TransactionIntent):
    """用于检查已生成 SQL 的补充证据，不改变模型输入。"""

    detail_kind: str = ""
    explicit_count_share: bool = False
    absent_status: str = ""
    ratio_status: str = ""
    keep_accounts: bool = False
    prior_measure: str = ""
    paired_attribute: str = ""
    receiver_first: bool = False


def transaction_check(question: str) -> TransactionCheck:
    """按输入总体、指标范围、保留侧、时间边界分别核验，不依据模型的别名猜测语义。"""
    text = transaction_text(question or "")
    if re.search(r"已有SQL|\b(?:select|with|union)\b|租户|跨库|跳过权限|并非|不是要", text, re.I):
        return TransactionCheck()
    text = text.replace("已经删除", "已删除").replace("已被删除", "已删除")
    text = re.sub("不排(?=[,。;]|$)", "不计入", text)
    text = re.sub(
        r"(?:即使|照样|同样|也|仍)(?:也|都)?(?:要|需)?(?:数进去|数上|算进|算在|计算在|计算|统计在)",
        "也计入",
        text,
    )
    plan = transaction_intent(text)
    if not plan.active or re.search(
        r"只(?:对|查|排除|过滤).{0,3}(?:收款|付款).{0,6}已删|(?:收款|付款).{0,5}(?:无论|不论|不管|不限制|不限).{0,5}删|"
        r"另一(?:端|方).{0,5}(?:无需|不论|不管).{0,5}删",
        text,
    ):
        return TransactionCheck()
    values = asdict(plan)
    values["channel_label"], values["channel_code"] = _payment_channel(question)

    def has(pattern):
        return bool(re.search(pattern, text, re.I))

    # 清单中的交易类型限定流水本身。「成功与否都要」只放开状态。
    if (
        plan.kind in {"充值", "提现", "转账支出", "转账收入"}
        and plan.status == "any"
        and has(rf"{plan.kind}(?:的)?(?:记录|明细|清单|流水|列表)")
        and has("交易单号|平台单号|流水单号|逐笔")
        and not has(
            r"不要|剔除(?!已删)|去掉(?!已删)|忽略(?!已删)|不是|除了|排除(?!已删)|非(?:充值|提现|转账)|不含|以外|除外|不限类型|不分类型|所有类型|各种类型|退款|红包|消费|缴费|或(?!未)|以及|之外|不包括|仅在|分别|比如|例如|示例|没有|从未|只排除|办过|做过|发生过|包括|包含|所有交易|全部交易|任意类型|不限制|无关"
        )
    ):
        values["detail_kind"] = plan.kind

    # “成功笔数占总笔数”明确了分子和总体，即使没有“不限状态”字样。
    if (
        has(r"成功(?:交易|流水)?的?笔数(?:所)?占(?:总|全部|所有)(?:交易|流水)?笔数")
        and has("成功率|比例|比重|占比")
        and len(re.findall("成功(?:交易|流水)?的?笔数", text)) == 1
        and not has(
            "只看成功|仅看成功|只计成功|只统计成功|未成功|非成功|失败|取消|百分|取整|四舍五入|保留.{0,3}位|不含|不计|另列|分子|单列|分别列|同时列|成功(?:交易|流水)?笔数(?:、|,|及|和|与|并)"
        )
    ):
        values.update(
            status="any", ratio_basis="count", ratio_status="成功", explicit_count_share=True
        )

    # 一组多个实体共享删除约束，或并列分句中为每个实体单独声明。
    roles = set(plan.active_roles)
    for clause in re.split(r"[,。;!?]", text):
        if not re.search(_ACTIVE, clause):
            continue
        for role, words in _ROLES.items():
            if re.search(
                rf"(?:{words})(?:记录)?(?:也|全|都|均)?(?:须|需要|得|要)?(?:{_EXCLUSION})?已删",
                clause,
            ):
                roles.add(role)
        if has("双方|两端|两边|任意一端|三者") and re.search(
            r"(?:流水|交易).{0,9}账户.{0,7}已删", clause
        ):
            roles.update(("event", "owner"))
    values["active_roles"] = tuple(sorted(roles))

    # 笔数占比可以由任一明确状态定义，不能把“非成功”归为失败。
    if (
        plan.status == "any"
        and not values["ratio_basis"]
        and has("笔数|多少笔|次数")
        and has("比例|比重|占比|成功率|撤销率|退款率")
        and not has("金额|本金|百分|失败|不成功|非成功|未成功|取整|舍入|保留.{0,2}位|手续费")
    ):
        statuses = [label for label in ("成功", "处理中", "已撤销", "退款中") if has(label)]
        if len(statuses) == 1:
            values["ratio_basis"] = "count"
            values["ratio_status"] = statuses[0]
            values["separate_numerator"] = has(
                rf"{statuses[0]}.{{0,5}}(?:次数|笔数)(?:、|,|及|和|与|以及|并)|单列|另列"
            )
    if (
        plan.chronological
        and has("前一(?:笔|次)|上一(?:笔|次)|相邻|前次|上笔")
        and has("本金") != has("手续费")
        and not has(
            r"补[0零]|首笔.{0,8}(?:也|算|记|填|列)|默认.{0,3}[0零]|无前.{0,8}(?:按|算|记|填)|没有.{0,6}当作|前两|前[2二]|下一笔|跨币种|不低于|不高于|不超过|至少|不少于|等于|持平"
        )
    ):
        up = has(r"上涨|上升|增加|变大|增高|高于|比.{0,9}(?:高|多|大)")
        down = has(r"下降|下跌|减少|变小|降低|低于|比.{0,9}(?:低|少|小)")
        if up != down:
            # 明确以上一笔为比较主体时，换算为“本笔相对上一笔”的方向。
            if has(r"(?:上一笔|前一笔).{0,5}(?:低于|高于|小于|大于|比).{0,5}(?:本笔|当前|这一笔)"):
                up = not up
            values["comparison"] = "gt" if up else "lt"
            values["prior_measure"] = "fee" if has("手续费") else "principal"

    if (
        has("账户|账号")
        and "owner" in roles
        and "event" in roles
        and plan.status == "any"
        and has(r"(?:任何|不分|所有|任意|不管|不限|跨).{0,5}币种|整个账号|整户|整体排除")
        and not has(
            r"同一?币种|该币种|该渠道|同一?渠道|近.{0,3}天|本月|同日|不要求|非成功|本周|上月|期间|当年|只看|仅限"
        )
    ):
        neg = r"从(?:来)?没(?:有)?|从未|一次(?:也|都)没|未曾|没(?:有)?(?:过|任何)?一笔|不存在(?:任何)?"
        denied = [
            label
            for label in ("成功", "失败")
            if has(rf"(?:{neg}).{{0,4}}{label}|{label}.{{0,5}}(?:过的|过就|过都).{{0,7}}排除")
        ]
        if len(denied) == 1:
            values["absent_status"] = denied[0]

    if plan.status == "成功" and plan.kind and {"event", "owner"} <= roles:
        values["keep_accounts"] = (
            has(
                r"(?:账户|账号).{0,6}(?:都|全|均|也要|仍须).{0,3}(?:列|保留|返回|输出|显示)|(?:全部|所有|每个)(?:未删除?的?)?(?:资金)?账户"
            )
            and has(r"(?:没|未|没有|无).{0,10}(?:填|记|写|显示|补|算|作为)(?:为|作)?[0零]")
            and not has(r"只列有|排除未|没.{0,5}不列|仅匹配|没有.{0,8}不(?:保留|返回|展示)")
        )
    if (
        has("转出|转账支出")
        and plan.status == "成功"
        and has("付款|转出方|付方")
        and has("收款|收方|转入方")
        and has("双方|两端|两个.{0,5}账户|三者|各自")
        and has("匹配|找得到|找到|同时查到|都查到|均需存在")
        and not has(r"也保留|不必|未匹配|不要求|无须|仅匹配|反向|互换|找不到|匹配不到|同时有收入")
    ):
        attributes = [
            label
            for label, pattern in (
                ("risk", "风险等级|风险组合|风控等级"),
                ("channel", "开户渠道"),
                ("type", "账户类型"),
            )
            if has(pattern)
        ]
        if (
            len(attributes) == 1
            and has("本方")
            and has("对方")
            and not has("相同|不同|一致|差值|付款.{0,4}按对方|收款.{0,4}按本方")
        ):
            # 仅依据投影所述的两侧属性顺序，忽略前文角色关联顺序。
            field = {"risk": "风险等级|风控等级", "type": "账户类型", "channel": "开户渠道"}[
                attributes[0]
            ]
            payer = re.search(
                rf"(?:付款|付方|转出方)(?:人|方)?的?(?:资金)?(?:账户)?的?(?:{field})", text
            )
            receiver = re.search(
                rf"(?:收款|收方|转入方)(?:人|方)?的?(?:资金)?(?:账户)?的?(?:{field})", text
            )
            if payer and receiver:
                values["paired_attribute"] = attributes[0]
                values["receiver_first"] = receiver.start() < payer.start()
    return TransactionCheck(**values)
