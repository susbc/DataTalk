"""把分析类问法还原成可检验的顺序、分组资格、比较方向与度量单位。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .query_contract import query_contract
from .reporting_intent import _minimum, reporting_intent
from .semantic_terms import concept_text


@dataclass(frozen=True, slots=True)
class AnalyticalIntent:
    comparison: str = ""
    ordered_balance: bool = False
    amount_share: bool = False
    raw_group: bool = False
    day_change: str = ""
    daily_dimension: str = ""
    daily_measure: str = ""
    minimum_days: int = 0
    refund_orders: bool = False

    def guidance(self) -> list[str]:
        notes = []
        if self.comparison:
            relation = (
                "严格大于本户的余额中取 MIN"
                if self.comparison == "higher"
                else "严格小于本户的余额中取 MAX"
            )
            notes.append(
                f"保留全部主体，用 LEFT JOIN 匹配同开户渠道同币种的另一账户，在{relation}。比较与右表条件放 ON，空集保留 NULL。"
            )
        if self.ordered_balance:
            notes.append(
                "余额按币种分区，窗口内优先按开户创建时间升序，同一时刻再按资金账号升序，逐行累计到本户。"
            )
        if self.amount_share:
            notes.append(
                "金额占比的分子在 SUM 内判断条件，先乘 1.0 再除以全部合格金额。分母不能只包含分子命中的行。"
            )
        if self.raw_group:
            notes.append("分组和输出都使用流失标记原值，无需另补文字分组列。")
        if self.day_change:
            diff = "前次减本次" if self.day_change == "decrease" else "本次减前次"
            notes.append(
                f"先在用户日汇总中过滤当日订单数大于零，再按用户分区和日期升序用 LAG 取上个下单日的支付额。外层比较，差额用{diff}。"
            )
        if self.daily_dimension:
            notes.append(
                f"从{self.daily_dimension}销售日汇总取每天的{self.daily_measure}，不用全局看板。以不同的日报日期计天数，"
                f"用 HAVING 要求天数至少 {self.minimum_days} 天，日均值和每日极值用同一指标。"
            )
        if self.refund_orders:
            notes.append(
                "买家取自原始订单。按订单号 LEFT JOIN 退款，分子去重统计有退款的订单，分母去重统计全部订单。"
            )
        return notes


def normalize_report(question: str) -> str:
    """只统一比率问法，同单退多笔的计数要求仍须单独判断。"""
    text = concept_text(question)
    text = re.sub(r"占([^,。;?]{0,10}?)的?几成", r"占\1的比例", text)
    return re.sub(r"比值|比重|份额", "比例", text)


def _daily_coverage(q: str) -> int:
    # “不要剔除”与“不要列出”作用相反，先检查保留和否定排除的要求。
    if re.search(
        r"(?:不(?:要|用|应|必|能|得)?|别|勿)(?:再|直接|单独|一并)?(?:(?:把|将)[^,。;?]{1,16})?(?:剔除|去掉|排除|过滤)"
        r"|(?:仅有|只有|仅覆盖|只覆盖)[一1]个?(?:日报日期|统计日期|日期|天|日).{0,8}(?:也|仍)(?:要|需)?(?:保留|列|展示|计入)",
        q,
    ):
        return 0
    explicit = _minimum(q, r"天|日|个?日报日期|个?统计日期")
    single = re.search(
        r"(?:仅有|只有|仅覆盖|只覆盖)[一1]个?(?:日报日期|统计日期|日期|天|日).{0,8}(?:不列|不用列|不展示|剔除|去掉|排除|不要(?:列|展示|统计|显示|计入|返回|(?=[,。;?]|$)))"
        r"|(?:不列|排除|剔除|去掉).{0,6}(?:仅有|只有|只覆盖)[一1]个?(?:日报日期|统计日期|日期|天|日)",
        q,
    )
    if single:
        return 2 if explicit in (0, 2) else 0
    return explicit


def _balance_tier(q: str) -> str:
    """余额同值同档且越界保留空值时，相邻一档就是严格的邻近余额。"""
    if not re.search(r"(?:余额相等|余额相同|同额|等额).{0,5}(?:同档|同一档)", q) or re.search(
        r"不同档|不算|不计|不填|不要|不留|跳过|排除最高|排除最低|分段|区间|风险档|另算|算两档|仅匹配|不保留|只保留匹配",
        q,
    ):
        return ""
    directions = re.findall(r"(?:再|更|往)?([高低])[一1]档的?(?:可用)?余额", q)
    if len(directions) != 1:
        return ""
    direction = directions[0]
    if re.search(rf"最{direction}档[^,。;?]{{0,10}}(?:填|记|留|为|置)(?:为)?(?:空值?|null)", q):
        return "higher" if direction == "高" else "lower"
    return ""


def analytical_intent(question: str) -> AnalyticalIntent:
    if not question:
        return AnalyticalIntent()
    q = concept_text(question).lower()
    # “下单日不必相邻”限定日历间隔，不否定相邻两次有效事件的比较。
    q = re.sub(
        r"下单日(?:期)?(?:之间)?(?:不必|不要求|无需|不需要)(?:相邻|连续)(?=$|[,。;?!])",
        "下单日可间隔",
        q,
    )
    q = re.sub(r"(?:上|前)一?次有下单的(?:那天|日子|日期)", "上次下单日", q)

    def has(pattern):
        return re.search(pattern, q) is not None

    if has(
        r"已有sql|\b(?:select|with|union|alter|update)\b|跨库|租户|权限|不必|并非|而不是|改为|不要求|不需要|不按|无需"
    ):
        return AnalyticalIntent()
    if has("余额") and has("账户|账号|本户|开户") and not has("流水|交易|按天|逐日|冻结余额"):
        tier = _balance_tier(q)
        if (
            has("开户渠道")
            and has("币种")
            and has(r"同(?:一|个)?开户渠道|开户渠道.{0,5}(?:相同|一样)")
            and has(r"同(?:一|个)?币种|同(?:一|个)?开户渠道(?:和|、|及)币种|币种也?(?:相同|一样)")
            and (query_contract(question).preserve or tier)
            and not has(
                "含本|包含本|以上|以下|等于|至少|不超过|不同|不相同|同用户|同一用户|不同用户|相差"
            )
        ):
            high = has(
                r"(?:严格)?(?:高于|大于|多于)(?:本户|本账户|该户|本账号|当前账户|自己的?|本身)"
            ) and has("最小|最低")
            low = has(
                r"(?:严格)?(?:低于|小于|少于)(?:本户|本账户|该户|本账号|当前账户|自己的?|本身)"
            ) and has("最大|最高")
            high = high or tier == "higher"
            low = low or tier == "lower"
            if high != low:
                return AnalyticalIntent(comparison="higher" if high else "lower")
        if (
            has("累计|累积|累加|逐户加总")
            and has("币种")
            and has("先开户|开户.{0,6}(?:先后|升序|从早到晚)|创建时间升序|最早开户")
            and has("同一时刻|同时开户|同一时间|时间相同|并列|同秒")
            and has(r"账号.{0,3}(?:升序|从小到大|正序)")
            and not has("降序|逆序|从大到小|不含|之前|截至上|滚动|最近|跨币种")
        ):
            return AnalyticalIntent(ordered_balance=True)
    if (
        has("流失(?:标记|标志|编码|代码|状态码|原值)")
        and has("每组|分组|按.{0,8}流失")
        and has("人数|用户数|客户数")
        and not has(
            "标签|文字|中文|显示名|名称|组名|描述|文案|解释|转换|排序|升序|降序|先列|先排|不要标记"
            r"""|["'“‘「『](?:已|未|非)?流失(?:组|用户)?["'”’」』]"""
        )
    ):
        return AnalyticalIntent(raw_group=True)
    if (
        has("用户|客户|买家")
        and has("日汇总|日表|每日订单|每日下单|日订单")
        and has("上一个下单日|上次下单日|前一次下单日|上个下单日|上一次下单日|前一个下单日")
        and has("支付|实付|付款|花费|花的钱")
        and has("金额|差额|减少了多少|增加了多少|[少多]花了?多少")
        and not has(
            # 明确给了减法顺序或缺少上次记录时的默认值，不能按涨跌方向重解释。
            r"自然日|前一天|昨天|连续|必须相邻|只查相邻|环比率|百分|比率|增长率|变化率|降幅|涨幅|负数|补零|补0|不跳过"
            r"|减(?!少)|(?<!\d)[−-](?!\d)|(?:首日|首笔|首次|第一天|没有上|没有前|无上|无前|缺失).{0,12}(?:按|记|填|算|视为|取|默认为)[零0]"
        )
    ):
        down, up = has("下降|减少|下滑|降低|少了|少花"), has("上升|增加|增长|提高|多了|多花")
        if down != up:
            return AnalyticalIntent(day_change="decrease" if down else "increase")
    if (
        has("销售日报|销售日表|每日销售|销售日汇总|日销售")
        and has("城市") != has("类目|品类")
        and has("平均|日均")
        and has("最多|最少一天|最大|最高|最低|最小|峰值")
        and has("天数|统计日数|日期数|多少天")
        and not has(
            "看板|补齐|补零|补0|自然日|滚动|最近|只列一天|仅列一天|不足|恰好|仅保留|不超过|按周|分区"
        )
    ):
        orders, buyers = has("订单量|订单数|下单量"), has("买家数|购买人数|购买用户数")
        days = _daily_coverage(q)
        if days and orders != buyers:
            return AnalyticalIntent(
                daily_dimension="城市" if has("城市") else "类目",
                daily_measure="订单数" if orders else "买家数",
                minimum_days=days,
            )
    if has("退款") and has("订单") and has("比值|比重|几成|份额"):
        if reporting_intent(normalize_report(question)).rate_entity == "order":
            return AnalyticalIntent(refund_orders=True)
    if (
        has("余额|金额|支付额|销售额")
        and has("风险|这部分|其中|满足条件|来自|命中")
        and not has("交易|流水|本金|最高|最低|最大|最小")
        and has("总额|合计|总金额|全部|所有|总和")
        and has("比例|占比|比重|比值|几成|份额")
        and not has("取整|整数|百分|截断|保留.{0,4}位|舍入|不要小数|不含小数|不算比例")
    ):
        return AnalyticalIntent(amount_share=True)
    return AnalyticalIntent()
