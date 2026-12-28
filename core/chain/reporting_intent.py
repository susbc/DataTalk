"""从报表问题提取极值与时间的依赖关系、计数主体和统计粒度。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .relational_intent import relational_intent
from .semantic_terms import concept_text


@dataclass(frozen=True, slots=True)
class ReportingIntent:
    # 极值指标的方向、取对应日期的规则各自独立。
    extreme: str = ""
    occurrence: str = ""
    event_relation: str = ""
    rate_entity: str = ""
    day_dimension: str = ""
    daily_measure: str = ""
    repeat_days: int = 0
    date_key: str = ""


_NUM = r"([1-9]\d{0,4}|[一二两三四五六七八九])"


def _minimum(text, unit):
    matches = re.findall(
        rf"(?:至少|最少|不低于|不小于|不少于|大于等于|>=)(?:有|购买过|买过|达到)?{_NUM}(?:个)?(?:不同的?)?(?:{unit})",
        text,
    )
    counts = {
        int(v) if v.isdigit() else "零一二三四五六七八九".index(v.replace("两", "二"))
        for v in matches
    }
    return counts.pop() if len(counts) == 1 else 0


def reporting_intent(question: str) -> ReportingIntent:
    q = concept_text(question or "").lower()

    def has(pattern):
        return bool(re.search(pattern, q))

    if not q or has(
        r"已有sql|\b(?:with|select|union)\b|跨库|租户|权限|不要按|并非|而不是|无需|不要求|不需要|无关|不必|不要用|不用原始|不使用|"
        r"快照|拉链|分区对齐|相同分区|订单状态|退款状态|支付状态|退款成功|成功退款|已支付|排除退款|只看退款|仅退款|仅限|仅统计|仅考虑"
    ):
        return ReportingIntent()
    if has(r"达到|取得|拿到|创下|出现|实现|获得|登上") and has("日期|哪天|哪一日|哪一天|时间|时刻"):
        first = has("首次|第一次|最早|头一次")
        last = has("末次|最后一次|最晚|最近一次")
        ranked = has("名次|排名|排位")
        low = has("最小值|最低值|最小的|最低的|越小越好") or ranked and has("最好|最佳|最靠前")
        high = has("最高值|最大|峰值|越大越好") or ranked and has("最差|最靠后")
        if low != high and first != last and not has("第二次|次日|前一天|后一天|之前|之后|并列都"):
            return ReportingIntent(
                extreme="min" if low else "max",
                occurrence="first" if first else "last",
                event_relation="at_extreme",
            )
    summary = relational_intent(question)
    if summary.measure == "daily_mean" and not has("保留.{0,4}位|四舍五入|取整|截断|舍入"):
        buyers = has("买家|人数|购买用户")
        orders = has("订单数|订单量|多少(?:笔|个|张)?订单")
        if buyers != orders:
            return ReportingIntent(
                day_dimension=summary.dimension, daily_measure="buyers" if buyers else "orders"
            )
    if not has(r"原始订单|订单原表|原始下单|原订单|订单原始"):
        return ReportingIntent()
    item = has("商品|产品|货品")
    buyer = has("用户|买家|购买人|会员|客户|顾客")
    refund = has("退款|退单")
    if buyer and refund and has("首次退款|第一次退款|最早.{0,4}退款"):
        if (
            has(r"严格晚于|晚于|之后的?首|之后的?第[一1]|之后的?下|以后的?下")
            and has("创建时间|创建时刻|下单时间|下单时刻")
            and has("下一|第一|最近|最早.{0,4}下单")
            and has(r"没.{0,5}下单.{0,8}(?:不列|不用|不含|排除)|只列.{0,10}下过单")
            and not has(
                "次日|隔天|不早于|当天及之后|含当天|按天|最后一笔|不晚于|不得晚于|包括同一时刻"
            )
        ):
            return ReportingIntent(extreme="min", occurrence="first", event_relation="after_refund")
    if (
        buyer
        and refund
        and has("退款率|订单.{0,6}(?:占比|比例)")
        and has("订单总数|总订单数|全部订单|所有订单")
    ):
        if (
            has("退款.{0,6}订单数|退款订单|退过款.{0,4}订单")
            and has("只算一|只计一|算一单|去重|不重复|仅算一|只记一|按订单计")
            and has("未退|没有退|没退|无退")
            and has("保留|也要|仍要|也列|也计入|包括")
            and not has(
                "金额|百分|保留.{0,4}位|多次分别|分开计|不保留|不包括|不含未|每笔退款|按次|去掉未|只列退款|排除未退|不去重|不要去重"
            )
        ):
            return ReportingIntent(rate_entity="order")
    if item and not has(r"最多|不超过|恰好|正好|不足|少于|低于|仅有|不计"):
        if (
            buyer
            and has(r"(?<![a-z_])dt(?![a-z_])|下单日期|订单日期")
            and has(r"复购|再次购买|重复购买|又买|跨日购买")
        ):
            days = _minimum(q, "天|日|次")
            if (
                days >= 2
                and has("跨日|不同日期|不同.{0,3}天|跨天|不同.{0,3}日|隔天或更晚")
                and has("人数|多少人|买家数|用户数")
                and has("记[为作]?[0零]|填[0零]|算[0零]|为[0零]|仍保留|也保留")
                and not has(
                    "仅隔天|必须隔天|相邻|连续|最近|每次|购买次数|退款|不保留|不填|不记|不按|不同产品|不同商品"
                )
            ):
                return ReportingIntent(
                    repeat_days=days,
                    date_key="dt" if has(r"(?<![a-z_])dt(?![a-z_])") else "下单日期",
                )
    return ReportingIntent()
