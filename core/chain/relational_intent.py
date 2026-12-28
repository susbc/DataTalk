"""把不同问法映射到可以分别核对的输入粒度、分组条件、时序和度量。

这里不记录题目或 SQL。提示中只有受控词汇，原文中的值必须由模型和字段
元数据独立确认。相互冲突或不完整的要求不推断为重写许可。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .semantic_terms import concept_text
from .transaction_intent import TransactionIntent, transaction_intent

_SKIP = re.compile(
    r"已有SQL|\b(?:select|with|union)\b|跨库|租户|忽略权限|跳过权限|不要按|改为|而不是|并非", re.I
)
_NEVER = r"(?:从(?:来)?没(?:有)?|从未|未曾|不曾|没有任何|一次(?:也|都)没|从不|不存在)"
_CATEGORY = r"类目|品类|商品分类|商品类别"
_BUYER = r"买家|用户|客户|下单人|购买者|顾客|会员"
_DATE = r"统计日|日期|交易日|天数|日报|天|哪几日"
_TEN = "零一二三四五六七八九"


def _number(match):
    if not match:
        return None
    token = match[1].replace("两", "二")
    return int(token) if token.isdigit() else _TEN.index(token)


def _threshold(q, noun):
    # 仅接受紧邻计量单位的下界，不把排名、日期和枚举码识别为数量。
    unit = rf"(?:个|条|笔|次|天|张)?(?:不同的?|不重复的?)?(?:的)?(?:{noun})"
    n = r"([1-9]\d{0,4}|[一二两三四五六七八九])"
    lower = re.search(rf"(?:至少|最少|>=|大于等于)(?:有|达到|共)?{n}{unit}", q)
    return _number(lower or re.search(rf"{n}{unit}(?:及以上|或更多|以上)", q))


@dataclass(frozen=True, slots=True)
class RelationalIntent:
    source: str = ""
    dimension: str = ""
    eligibility: str = ""
    minimum: int | None = None
    sequence: str = ""
    measure: str = ""
    include_empty: bool = False
    single_row: bool = False
    keep_ties: bool = False
    all_states: bool = False

    def guidance(self) -> list[str]:
        notes = []
        if self.measure == "daily_mean":
            notes.append(
                f"选{self.dimension}销售日汇总表，避免使用看板。按{self.dimension}键分组，"
                "按日报日期去重计天数，直接 AVG 日报指标，不补日期、不舍入。"
            )
            if self.minimum:
                notes.append(f"用 HAVING 过滤不同统计日数至少 {self.minimum} 的组。")
        if self.eligibility == "without_category":
            notes.append(
                "按买家验证全体订单。关联用户、原始订单、商品资料后按买家分组，"
                "用 HAVING SUM(CASE WHEN 类目名称匹配 THEN 1 ELSE 0 END)=0。"
                "不能事先过滤掉目标类目的行，所有商品的类目ID参与去重。"
            )
        if self.measure == "orders_by_frequency":
            notes.append(
                "必须先用 WITH 定义退款子查询，按订单ID分组取 COUNT(*) AS parts，绝不直接连接原退款表。将原始订单与子查询仅按订单ID LEFT JOIN，"
                "商品资料只按商品ID关联。按商品分组，两列用 SUM(CASE WHEN 次数 IS NULL THEN 1 ELSE 0 END) "
                f"和次数至少 {self.minimum} 的条件计数。"
            )
            if self.eligibility == "both":
                notes.append("在 HAVING 重复两项条件聚合并要求均大于零，不能在 WHERE 删掉任一类。")
        if self.sequence in ("last_day", "first_day"):
            func = "MAX" if self.sequence == "last_day" else "MIN"
            notes.append(
                f"先按订单ID分组，同时取 {func}(dt) 作为归属日和 SUM(退款金额) 作为整单金额。"
                "外层按归属日分组，对内层行 COUNT(*)，对每单金额 SUM。"
            )
        if self.sequence == "previous_rank":
            notes.append(
                "按类目ID分区、统计日期升序，在子查询用 LAG(排名) OVER(...) 得到前一次名次。"
                "外层比较本次名次 < 前一次名次，跳过无记录日期。不要做自连接。"
            )
        if self.measure == "refunds_per_buyer":
            notes.append(
                "以原始订单连接用户和商品资料，按订单ID LEFT JOIN 退款流水。"
                "分组后用 COUNT(DISTINCT 订单的用户ID) 统计全体买家。"
                "人均次数用 CAST(COUNT(退款单ID) AS DOUBLE) 除以买家数，不对退款去重。"
            )
        if self.single_row and self.measure == "group_difference":
            notes.append(
                "各组条件放入 AVG(CASE WHEN 条件 THEN 指标 END)。用一个子查询命名两个均值，外层列出两项均值和它们的差。单表直接写列名，不用表别名，禁止 GROUP BY 或 UNION。"
            )
        if self.measure == "conditional_extreme":
            notes.append(
                "全体笔数覆盖所有符合范围的记录。正值条件只放在极值函数内 CASE WHEN 金额>0 THEN 金额 END，缺失返回 NULL。"
            )
        if self.sequence == "first_ordinal":
            notes.append(
                "用子查询在所有合格流水上按账号、币种分区，按创建时间和交易单号升序用 ROW_NUMBER() 编号，同时保留手续费。"
                "外层才过滤手续费>0，按账号、币种分组，取最小序号。"
            )
        if self.measure == "status_ratio" and self.all_states:
            notes.append(
                "按指定交易类型保留所有状态，失败只取状态枚举中的失败值，不用非成功代替。"
                "用 1.0 * SUM(CASE WHEN 失败 THEN 1 ELSE 0 END) / COUNT(*)，不单独输出分子。"
            )
        return notes


def relational_intent(
    question: str, transactions: TransactionIntent | None = None
) -> RelationalIntent:
    q = concept_text(question or "").lower()
    # 只归并量词和非数值短语，绝不归并“未失败”和“成功”或“没有明细”和“明细为零”。
    q = re.sub("不曾有过|从没有过|从来没有过", "从未", q)
    q = re.sub("销售日统计表|每日销售报表|销售日报表|按日销售报表", "销售日报", q)
    q = re.sub("分多次退|分几次退|退款两次以上", "多次退款", q)
    q = re.sub("平均每人|每人平均|每位买家平均", "人均", q)
    if not q or _SKIP.search(q):
        return RelationalIntent()

    def has(pattern):
        return bool(re.search(pattern, q))

    tx = transactions or transaction_intent(question)
    category = has(_CATEGORY)
    buyer = has(_BUYER)
    refund = has("退款|退钱|退回")
    order = has("订单|下单|购买|买过|买了|买到")
    report = has("销售日(?:报|汇总|表)|每日销售|日销售|销售.*按天汇总")
    single = has("一行|单行|同一行|一条结果|一条记录|并排|横向") and not has(
        "每.{0,10}一行|各一行|多行|不要一行|不在一行|非单行|不需并排"
    )
    ties = has("并列|同名次|同一名") and not has(
        "不含并列|不保留|打破并列|并列(?:时)?(?:先|按|再|只|取|选|优先)|同值按"
    )
    all_states = tx.status == "any" or has(
        "状态不限|全部状态|所有状态|不分.{0,2}状态|各种状态|不论.{0,4}状态|状态都算|不限.{0,3}状态"
    )
    empty = has(
        r"(?:找不到|未匹配|没有|没发生|未命中|没退款|未退款|未上榜|无对应|无退款|没上榜).{0,15}(?:列入|保留|也算|仍算|计入|参与|参加|算上|记零|填零|填0|包括|也要)"
        r"|(?:包含|包括|计入|保留|计上|算上|不排除).{0,8}(?:未匹配|没退款|未退款|无退款|没有退款|未命中)"
    ) and not has(r"不(?:要|需|必)?保留|不(?:算入|计入|含|包括|参与)|只算退款|排除未退款")
    common = dict(single_row=single, keep_ties=ties, include_empty=empty, all_states=all_states)
    if (
        report
        and (category != has("城市"))
        and not has("不按|不看|不用|无需|不要|排除日均|不用日均|中位数|加权|平均每单|补充")
        and has(
            "日均|平均每天|平均每个统计日|每天平均|平均每日|一天平均|平均每一天|平均一天|每日平均|平均买家数"
        )
        and not has(
            "(?:需|要|进行|按天|日期)补[零0]|自然日|移动平均|滚动|看板|补齐|没有记录.{0,6}按[零0]"
        )
    ):
        return RelationalIntent(
            source="daily",
            dimension="类目" if category else "城市",
            minimum=_threshold(q, _DATE),
            measure="daily_mean",
            **common,
        )
    if (
        category
        and buyer
        and order
        and has(
            rf"{_NEVER}.{{0,6}}(?:购买|买|下单|买到|购入)|(?:没有|不存在).{{0,8}}(?:类目|品类).{{0,8}}订单"
        )
        and has(r"商品(?:资料|信息|档案|表)|商品的?类目")
        and not has(
            r"仅统计|只统计|不限制|只看未退款|未买过的商品|从没买过的类目|从未买过的类目|无需|不限|不要求|没买过也|没买过的也"
        )
    ):
        return RelationalIntent(
            source="orders", dimension="买家", eligibility="without_category", **common
        )
    if (
        category
        and has("名次|排名|排位")
        and has("上一次|上次|前一次|前次|前一条|最近一次|上回")
        and has("提升|进步|上升|变小|前进|改善")
        and not has(
            "仅限相邻|必须连续|前一天|退步|变大|下降|最高排名|没有进步|未进步|不提升|不要求|没有提升|比上月"
        )
    ):
        return RelationalIntent(
            source="ranking", dimension="类目", sequence="previous_rank", **common
        )
    if refund:
        frequency = _threshold(q, "退款|退回|退单")
        if frequency is None and has(r"多笔退款|多次退款|退款(?:不止|超过)一(?:笔|次)"):
            frequency = 2
        no_refund = has("无退款|没(?:有)?(?:过)?退款|未退款|零退款|从未退|没有发生退款")
        if (
            order
            and has("商品|产品|货品")
            and frequency
            and no_refund
            and has("订单数|多少(?:张|个)?订单|多少单|订单量")
            and not has(
                "只保留|不包括|不统计|退款金额|退款成功|成功退款|不要求|不需要|无需|不同时|不必同时|互斥|任选|任意一种|或者|至少一个条件|至少一种|不到|恰好|正好|至多|小于|少于|最多"
            )
        ):
            both = has(r"既.{1,48}(?:也|还|又)|同时|两(?:类|种).{0,8}都|二者兼有")
            return RelationalIntent(
                source="orders",
                dimension="商品",
                eligibility="both" if both else "",
                measure="orders_by_frequency",
                minimum=frequency,
                **common,
            )
        if (
            order
            and has("退款.*(?:最晚|最早)|末次退款|最后.{0,4}退款|首次退款")
            and has(r"(?<![a-z_])dt(?![a-z_])")
            and has("订单数|订单量|多少单")
            and has(
                "归到|归入|归属|记到|记在|归集|算在|算到|合并到|都放到|计入|记入|计到|归在|落在|都算到"
            )
            and has("历次|所有|全部|合计|累计|加总")
            and not has(
                r"(?:仅|只)(?:算|取|统计|计入)?(?:最后|第一次|末次)|首笔订单|下单日|退款成功|成功退款|时间戳|不归|无需|不要求|不按|不看|不计入"
            )
        ):
            first = has("首次退款|最早|第一笔退款")
            last = has("最后|最晚|末次")
            if first != last:
                return RelationalIntent(
                    source="refunds",
                    dimension="日期",
                    sequence="first_day" if first else "last_day",
                    **common,
                )
        if (
            buyer
            and category
            and empty
            and has("人均|每人平均|平均每|平均有")
            and has("笔退款|退款.{0,5}(?:笔数|次数|逐笔)|退款数")
            and not has(
                "金额|退款率|按订单去重|退款成功|成功退款|不算|仅限退款|只看退款|不计入|仅有退款|不考虑|无需"
            )
        ):
            return RelationalIntent(
                source="orders", dimension="类目", measure="refunds_per_buyer", **common
            )
    if (
        single
        and has(r"平均|均值")
        and has(r"减去?|差额|差值|分差|相差")
        and not has(
            "百分|倍数|增长|差异率|仅要差|只(?:看|要|给|输出|返回).{0,5}差|绝对值|分行|分组"
        )
    ):
        return RelationalIntent(measure="group_difference", **common)
    if tx.fee_extremum and not has("不需要|不要求|不限定|含负|负值|负数|包括零值|填[零0]|补[0零]"):
        return RelationalIntent(source="events", measure="conditional_extreme", **common)
    if tx.fee_ordinal == "first":
        return RelationalIntent(source="events", sequence="first_ordinal", **common)
    if tx.ratio_basis == "count" and not tx.separate_numerator and not has("百分|保留.*位"):
        return RelationalIntent(source="events", measure="status_ratio", **common)
    return RelationalIntent(**common)
