"""按本轮问句提取业务约束。只归并同义表达，不改写用户文本、字面量或已有 SQL。"""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata


def _has(text: str, pattern: str) -> bool:
    return re.search(pattern, text, re.I) is not None


def _retained(text: str, missing: str) -> bool:
    """缺失分支和保留要求应出现在同一短句，避免把其他指标的补零当作外连接。"""
    add = r"(?:也|仍|依然|照常|都)?(?:要|需|应)?(?:保留|显示|展示|列出|列示|算入|纳入|计入|包含|包括|算上|算)"
    fill = r"(?:为|填|记作|按|算作|补|置)(?:为)?(?:0(?!\d)|零)"
    if _has(text, rf"(?:不(?:要|用|需)?|无需){add}.{{0,6}}{missing}|{missing}[^。;]{{0,8}}(?:(?:不(?:要|用|需)?|无需){add}|排除|剔除)"):
        return False
    return _has(text, rf"{missing}[^。;]{{0,14}}(?:{add}|{fill})|{add}(?:所有|全部)?{missing}")


@dataclass(frozen=True, slots=True)
class BusinessIntent:
    """生成提示与结构检查共享的口径。False 或空串表示没有足够的正面证据。"""
    net_refunds: bool = False
    keep_unmatched: bool = False
    include_unpaid: bool = False
    include_unrefunded: bool = False
    by_order_day: bool = False
    filter_deleted: bool = False
    same_currency: bool = False
    principal: bool = False
    keep_ties: bool = False
    highest: bool = False
    smallest_key: str = ""
    distinct_buyers: bool = False
    per_region: str = ""
    region_code: str = ""

    @classmethod
    def from_question(cls, question: str) -> BusinessIntent:
        if not question or _has(question, r"已有\s*SQL|\b(?:select|with)\b"):
            return cls()
        q = re.sub(r"\s+", "", unicodedata.normalize("NFKC", question))

        def has(pattern: str) -> bool:
            return _has(q, pattern)

        net = (has(r"支付|付款|实付|销售|成交") and has(r"退款|退货款")
               and has(r"(?:减去?|扣除|扣掉|扣减|抵扣|[-−])[^,。;]{0,12}(?:退款|退货款)|净(?:额|销售额|支付额|收入)")
               and not has(r"(?:不|免|无需|无须|未)(?:要|用|需|再)?(?:减|扣|抵)|不(?:要|含|计|算|考虑|统计)[^,。;]{0,6}退款"
                           r"|忽略退款|排除退款|退款(?:率|占比)|净额以外|退款[^,。;]{0,7}(?:减去?|扣除|扣掉|[-−])[^,。;]{0,7}(?:支付|付款|实付)"))
        unpaid = _retained(q, r"(?:没(?:有)?|未(?:曾)?|无|从未)(?:下(?:过)?单|订单|购买(?:过)?)")
        unrefunded = _retained(q, r"(?:没(?:有)?|未(?:曾)?|无|从未)(?:发生过?|进行过?)?退款")
        keep = (unpaid or unrefunded or _retained(q, r"(?:不存在|没有|从未|未匹配|无(?:匹配|记录|明细|流水))"))
        deleted = (has(r"未删|没(?:有)?删除|不能已删|(?:忽略|剔除|排除|过滤|不含|去掉)[^。;]{0,10}(?:已|逻辑)?删除|已删除[^。;]{0,12}不参与")
                   and not has(r"(?:不(?:要|用|需|必)?|无需)(?:排除|过滤|剔除|忽略)|(?<!不)含已删|保留已删|是否已删|删除与否|不限[^。;]{0,6}删除"))
        currency = (has(r"同(?:一|种)?币种|相同币种|币种(?:一致|相同)|该币种|本币种|账户对应币种")
                    and not has(r"不同币种|跨币种|不限币种|(?:不(?:要求|必|用|限|需|要)|无需).{0,6}(?:同[一种]?币种|币种[相一])"))
        principal = has(r"本金") and not has(r"实际|到账|扣减|(?:不含|排除|不计|不统计|非|不要|不汇总|不算|忽略|无需|无须|不必|不需|不包括).{0,8}本金|本金以外")
        ties = (has(r"(?:并列|同分|同价|同额|相同|一样)[^,。;]{0,10}(?:全部|全|都|均|一起)(?:要|保留|列出|返回|显示|展示|算)"
                    r"|(?:保留|列出|含|包括)(?:所有|全部)?并列")
                and not has(r"(?:不(?:要|用|需|必)?|无[需须])(?:全部|都|全)?(?:列出|保留|含|包括|展示|返回)|(?:只|仅)(?:选|取|要|留)(?:一|1)|并列.{0,5}取"))
        maximum = (has(r"最多|最大|最高|(?:并列|排名|名列|同额)第[一1]|居首")
                   and not has(r"最少|最低|倒数|最小值|从低到高|前[二三四五六七八九十2-9]"))
        tie = re.search(r"(?:并列|同分|同数|同额|相同)[^,。;]{0,8}?(?:选|取|按|用|优先)([一-鿿]{2,6}?)(?:ID|编码|编号|单号)(?:最小|较小|升序)", q, re.I)
        code = re.findall(r"(省份?|城市|地区|区域|区县)(?:的)?(?:编码|代码|代号)", q)
        group = re.findall(r"(?:每(?:个|一)?|各(?:个)?|分|按)(省份?|城市|地区|区域|区县)", q)

        def region(labels: list[str]) -> str:
            choices = {"省份" if name == "省" else name for name in labels}
            return next(iter(choices)) if len(choices) == 1 else ""

        return cls(
            net_refunds=net, keep_unmatched=keep, include_unpaid=unpaid, include_unrefunded=unrefunded,
            by_order_day=has(r"下单(?:日|日期|当天)|订单(?:创建|发生)?(?:日期|日|当天)|订单的?dt")
                         and not has(r"(?:不(?:要|用|需)?|无需)按(?:下单|订单)|非下单|以退款(?:日|时间)为准"),
            filter_deleted=deleted, same_currency=currency, principal=principal,
            keep_ties=ties, highest=maximum, smallest_key=tie[1] if tie and not ties and not has(r"(?:不(?:要|需|能|用)?|无需)(?:选|取|按|用|优先)") else "",
            distinct_buyers=has(r"下单人数|购买人数|买家人数|(?:去重|不同|不重复)(?:的)?(?:买家|购买者|下单用户|下单人)")
                            and not has(r"不去重|不(?:要|用)去重|按次数|按笔"),
            per_region=region(group), region_code=region(code) if not any(
                name + "名称" in q or name + "名字" in q for name in code) else "",
        )
