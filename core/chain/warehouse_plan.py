"""从问句区分观察单位、资格判断单位、日期归属和汇总层次。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .entity_plan import entity_plan
from .layer_plan import layer_plan
from .semantic_terms import concept_text


@dataclass(frozen=True, slots=True)
class WarehousePlan:
    # 结果粒度与中间层分别保存，避免日期、买家等关联键误入最终分组。
    grain: str = ""
    event_scope: str = ""
    threshold: int | None = None
    date_field: str = ""

    def guidance(self) -> list[str]:
        if self.grain == "item_pair":
            return [
                "原始订单用两个别名自连接，限定同一买家且同日，只取左商品ID小于右商品ID。"
                "仅按两个商品ID分组并原样输出这两列，对买家ID跨日期去重计数。日期只用于关联，不对商品ID取最大最小值。"
            ]
        if self.event_scope == "all_at_last":
            return [
                "先按订单号对全部退款流水分组，同时取退款日期的最大值和退款金额之和。"
                "外层按这个最大日期分组，统计订单行数并累计各订单小计。不要筛出最后一天的流水，也不要再关联退款表。"
            ]
        if self.event_scope == "after_first":
            return [
                "按汇总表已有的首次日期分组。首日归属人数直接对整组用户ID去重，不要求存在首日那一行。"
                "回购人数单独对日标记严格晚于首次日期的用户ID去重，不按订单笔数判断。"
            ]
        if self.event_scope == "previous_record":
            return [
                "内层用 LAG(名次列) OVER (PARTITION BY 类目ID ORDER BY 统计日期) 取上一次有记录的名次。"
                "外层仅保留当次名次小于上次名次的记录，输出上次和本次名次。不要按日历减一天或保留首次记录。"
            ]
        if self.event_scope == "rows_per_buyer":
            return [
                "从购买明细按买家和商品关联各自资料，再按订单号左连接退款流水。"
                "按用户性别和商品类目分组。分子 COUNT(退款流水自身的非空业务键) 逐笔计，分母 COUNT(DISTINCT 买家ID) 含未退款买家。"
                "用浮点数相除，不累加退款金额，不计空的右侧行。"
            ]
        if self.threshold is not None:
            return [
                f"先在同一明细表按类目ID与买家ID共同分组，按该买家在该类目的订单数至少 {self.threshold} 判断资格，同时汇总其全部净销售额。"
                "外层只按类目ID统计入选人数并累计金额小计。门槛针对订单数，不针对买家人数。"
            ]
        if self.event_scope == "refund_date":
            return [
                "从每笔退款经订单号找原订单，再以买家ID关联用户档案，以档案的城市编码关联城市资料取得省份编码。"
                "按退款日期和城市资料的省份编码分组。两项条件求和分别判断退款日期等于和晚于下单日，未命中给零，不对齐城市资料的分区日期。"
            ]
        return []


def warehouse_plan(question: str) -> WarehousePlan:
    if not question or re.search(r"已有\s*SQL|\b(?:select|with)\b", question, re.I):
        return WarehousePlan()
    text = concept_text(question)
    text = re.sub(r"(省份?(?:编码|代码)?)(?:不要求|无需)非空", r"\1可以缺失", text)

    def has(pattern):
        return bool(re.search(pattern, text, re.I))

    if has(r"不要|无须|并非|而非|跨库|租户|不需要|不按|无需|不要求|不必|不是|禁止|取消"):
        return WarehousePlan()
    dates = set(re.findall(r"(?<![a-z0-9_])(?:dt|ds)(?![a-z0-9_])", text.lower()))
    if len(dates) > 1:
        return WarehousePlan()
    day = next(iter(dates), "")
    buyer = has(r"用户|买家|客户|购买者|会员")
    if (
        buyer
        and has(r"同(?:一个?|个)?(?:用户|买家|会员|购买者)")
        and has(r"同(?:一|个|一个)?(?:自然)?[日天]")
        and has(r"商品(?:对|搭配|组合|配对)|两两搭配")
        and has(r"字典序|较小的?商品")
        and has(r"原始订单|订单原表")
        and has(r"不同(?:的)?(?:买家|用户)|买家.{0,10}(?:只算|去重)|去重买家")
        and not has(
            r"区分先后|同款也算|不去重|不限制日期|(?:每日|每天|按天|按日(?:期)?)(?:分别|分组|单独|列出|返回|统计)"
        )
    ):
        return WarehousePlan("item_pair", "buyer_day", date_field=day)
    if (
        has(r"订单")
        and has(r"最后(?:一笔|一次|一天)?退款|末次退款|最近一次退款")
        and has(r"(?:所有|全部|历次|累计|每笔)(?:的)?退款")
        and has(r"归到|归入|归属|记到|记在")
        and has(r"订单数|订单量|订单笔数")
        and has(r"每天|按日|每日|按日期")
        and not has(r"(?:仅|只)(?:算|取|统计|包括)?(?:最后|末次)|首笔退款|第一次退款|按下单")
    ):
        return WarehousePlan("day", "all_at_last", date_field=day)
    if (
        buyer
        and has(r"首(?:个|次)?下单日|首单日")
        and has(r"每日订单|订单日汇总|用户日汇总")
        and has(r"分组|分群|按首")
        and has(r"回购|复购")
        and has(r"更晚|跨日|晚于|另一天")
        and has(r"人数|用户数|买家数")
        and not has(
            r"次日留存|只看次日|仅次日|按首日记录|必须有首日|首日(?:有记录|分区|必须)|要求首日"
        )
    ):
        return WarehousePlan("first_day", "after_first")
    if (
        has(r"类目")
        and has(r"名次|排名")
        and has(r"上(?:一)?次|上一条|前一条")
        and has(r"有记录|跳过|缺日期|跳空")
        and has(r"提升|上升|前进|改善")
        and has(r"越小|变小|数字小")
        and not has(r"必须连续|严格前一天|下降|越大越好")
    ):
        return WarehousePlan("category_date", "previous_record")
    if (
        buyer
        and has(r"性别")
        and has(r"类目")
        and has(r"人均|平均每")
        and has(r"退款(?:流水)?(?:次数|笔数)|逐笔计")
        and has(r"(?:没|没有|未|无)退款.{0,12}(?:也|包含|参与)")
        and not has(
            r"退款金额|退款率|只算退款|不参与|排除未退款|不含未退款|不(?:算|计|包括|参加)|按订单去重"
        )
    ):
        return WarehousePlan("buyer_category", "rows_per_buyer")
    match = re.search(r"至少(?:有)?(\d{1,5}|[两二三四五六七八九])(?:单|笔订单)", text)
    if (
        match
        and buyer
        and has(r"类目内|本类目|每个类目|同一类目")
        and has(r"订单明细")
        and has(r"人数|买家数|用户数")
        and has(r"净销售额")
        and has(r"总和|合计|总额|汇总")
        and has(r"第一单|首单|所有|全部")
        and not has(r"跨类目|排除|不含|不算|不计|同一商品")
        and not layer_plan(question).guidance()
    ):
        n = match[1]
        threshold = int(n) if n.isdigit() else "零一二三四五六七八九".index(n.replace("两", "二"))
        if threshold >= 2:
            return WarehousePlan("category", "buyer_category", threshold)
    if (
        has(r"退款日期|退款日")
        and has(r"当天买当天退|下单当天|同日退款|当日退款")
        and has(r"下单日之后|下单后|以前下单")
        and has(r"逐笔|每笔|每条")
        and has(r"金额")
        and has(r"注册城市|档案.{0,5}城市")
        and has(r"省份?编码")
        and has(r"填0|补0|为0|补零")
        and not has(
            r"快照|历史|按订单去重|只算当天|只统计当天|排除当天|去重退款|分区(?:对齐|必须|一致)"
        )
        and not entity_plan(question).guidance()
    ):
        return WarehousePlan("region_day", "refund_date", date_field=day)
    return WarehousePlan()
