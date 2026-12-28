"""支付订单与退款流水的不同观察单位。按订单计数前折叠流水，按事件日期统计时保留每笔。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .candidate_plan import Catalog, Relation
from .relational import Join, Layer, conditional, over, number
from .warehouse_composition import Columns
from .warehouse_layers import RAW, _N, orders_source, refunds_source, shared_key
from .warehouse_steps_scope import (
    AMOUNT,
    BUYER,
    CMP,
    DAY,
    ITEM_KEY,
    OPS,
    PAY,
    PRODUCT,
    RATIO,
    REFUND,
    REFUNDS,
    USER_KEY,
    Scope,
    grain,
    keyed,
    labels,
    link,
    lookup,
    numeric,
    project,
    ratio,
    require,
)

_HAS_REFUND = r"(?:发生过?|有过?)退款|退过款"
_ORDERS = r"(?:订单|单)(?:总)?(?:数|量|笔数)"
_REFUNDED = rf"(?:(?:{_HAS_REFUND})的?|退款){_ORDERS}"
_TOTAL_PAY = rf"(?:所有|全部)?订单的?(?:(?:支付|实付|付款)总额|{PAY}(?:合计|之和|总和))"
_PROFILE = rf"{BUYER}(?:档案|资料|信息)"
_REGION = r"城市(?:档案|资料|信息)"
_SPLIT = r"(?:多笔|多次|分次|拆分)退款"
_PAYMENT_DAY = r"(?:下单|订单创建)(?:当[天日]|同日)"
_SAME_DAY = r"(?:当日|当天|同日|下单当天|下单当日)"


@dataclass(frozen=True)
class Events:
    orders: Relation
    refunds: Relation

    @classmethod
    def bind(cls, cat, *fields):
        orders = orders_source(cat, *fields)
        refunds = refunds_source(cat)
        grain(orders, "order_id")
        grain(refunds, "refund_id")
        if "pay_amount" in fields:
            numeric(orders, "pay_amount")
        numeric(refunds, "refund_amount")
        require(orders.name.lower() != refunds.name.lower())
        return cls(orders, refunds)

    def by_order(self, cat, *, keep_all: bool, with_value=False):
        """退款明细先按订单折叠，左连接时保留无退款订单，不必按支付金额去重。"""
        link(cat, self.orders, self.refunds, "order_id")
        key = self.refunds["order_id"]
        columns = {"purchase_key": key}
        if with_value:
            columns.update(parts="COUNT(*)", amount=f"SUM({self.refunds['refund_amount']})")
        per_order = Layer(
            self.refunds,
            columns,
            group=(key,),
            label="按订单合并退款流水，关联后每单最多一行",
        )
        return Join(per_order, "r", "o.order_id=r.purchase_key", left=keep_all)


def _repeat(cols: Columns, scope: Scope, cat: Catalog):
    names = labels(
        cols,
        {
            "goods_id": ITEM_KEY,
            "user_id": USER_KEY,
            "orders": rf"下单次数|总?{_ORDERS}",
            "refunded": _REFUNDED,
            "total_paid": _TOTAL_PAY,
        },
        "goods_id",
        "user_id",
        "orders",
        "refunded",
    )
    refunded = scope.take(rf"(?:({CMP})({_N})(?:次|单))?(?:{_HAS_REFUND})")
    op, m = (OPS[refunded[1]], number(refunded[2])) if refunded[1] else (">", 0)
    repeated = r"(?:反复|重复|多次)(?:购买|买过?|下单)了?|复购"
    if scope.take(repeated, optional=True):
        count_op, n = ">=", 2
    else:
        count_op, n = scope.frequency(r"(?:次|单)", r"")
    scope.finish(BUYER, PRODUCT, r"订过|买过|购买|下单|其|同一|组合|这些订单|订单|配合|有")
    if cols.tail:
        require(
            re.fullmatch(
                r"(?:一(?:个|次|张)?订单|同一单)(?:可能)?(?:分几笔退款|分多笔退款|退几次|多次退款),?(?:仍|都|也)?只(?:算|按|计)一单(?:处理)?",
                cols.tail,
            )
        )
    facts = Events.bind(cat, "goods_id", "pay_amount")
    product, buyer = "o.goods_id", "o.user_id"
    return Layer(
        keyed(facts.orders, "order_id", "user_id", "goods_id", "pay_amount"),
        project(
            names,
            {
                "goods_id": product,
                "user_id": buyer,
                "orders": "COUNT(*)",
                "refunded": "COUNT(r.purchase_key)",
                "total_paid": "SUM(o.pay_amount)",
            },
        ),
        alias="o",
        joins=(facts.by_order(cat, keep_all=True),),
        group=(product, buyer),
        having=(f"COUNT(*) {count_op} {n}", f"COUNT(r.purchase_key) {op} {m}"),
        label="按商品与买家分别核验订单数和退款订单数，支付额保留全部订单",
    )


def _same_day(cols, scope, cat):
    require(not cols.tail)
    scope.take(_PAYMENT_DAY)
    scope.take(r"(?:各自的?|分别的?)?dt")
    scope.take(rf"(?:按|每个)(?:订单(?:里|中)的?)?{PRODUCT}(?:ID|编号)?")
    scope.finish(r"只列|仅列|这种|退款|就拿到|收到", BUYER, PRODUCT)
    names = labels(
        cols,
        {
            "goods_id": ITEM_KEY,
            "orders": rf"{_SAME_DAY}就?退款的?(?:不同|去重)的?{_ORDERS}",
            "parts": rf"{_SAME_DAY}退款的?(?:流水)?(?:次数|笔数)",
            "amount": rf"(?:这批|这些|{_SAME_DAY})退款(?:流水)?的?(?:总额|金额(?:合计|之和|总和))",
        },
        "goods_id",
        "orders",
    )
    facts = Events.bind(cat, "goods_id", "dt")
    orders, refunds = facts.orders, facts.refunds
    link(cat, orders, refunds, "order_id")
    shared_key(orders, refunds, "dt")
    condition = f"o.order_id=r.{refunds['order_id']} AND o.dt=r.{refunds['dt']}"
    product = "o.goods_id"
    return Layer(
        keyed(orders, "order_id", "goods_id", "dt"),
        project(
            names,
            {
                "goods_id": product,
                "orders": "COUNT(DISTINCT o.order_id)",
                "parts": "COUNT(*)",
                "amount": f"SUM(r.{refunds['refund_amount']})",
            },
        ),
        alias="o",
        joins=(Join(refunds, "r", condition),),
        group=(product,),
        label="按订单号和事件日期同时匹配，去重计订单，逐笔统计退款次数及金额",
    )


def _regional(cols, scope, cat):
    province = bool(re.search(r"省份?", scope.text))
    area = r"省份?" if province else r"城市"
    level = "province_code" if province else "city_code"
    scope.take(_PROFILE)
    if province:
        scope.take(_REGION)
    scope.take(rf"按{area}")
    op, n = scope.frequency(r"(?:笔|次)", rf"(?:{REFUNDS}|退款)")
    scope.take(REFUNDS)
    require(op in (">", ">=") and (n > 1 or op == ">"))
    scope.finish(_SPLIT, area, r"由|确定|城市|把|订单|对上|同|来自|拆成|算|退款")
    threshold = re.fullmatch(
        rf"(?:只列|仅列|只保留|仅保留){REFUND}({CMP})({AMOUNT})的?{area}", cols.tail
    )
    require(threshold)
    names = labels(
        cols,
        {
            level: rf"{area}(?:编码|代码)",
            "refunded": _REFUNDED,
            "split_count": rf"(?:其中)?{_SPLIT}的?{_ORDERS}",
            "split_share": rf"{_SPLIT}订单的?{REFUND}占(?:本|全|该){area}(?:全部|所有)?{REFUND}的?{RATIO}",
        },
        level,
        "split_share",
    )
    facts = Events.bind(cat)
    profiles = cat.table(
        "user_id", "city_code", exclude=("order_id", "total_order_cnt"), layer="ods"
    )
    users = lookup(cat, facts.orders, profiles, "user_id", "city_code")
    joins = [
        facts.by_order(cat, keep_all=False, with_value=True),
        Join(users, "u", "o.user_id=u.user_id"),
    ]
    region = "u.city_code"
    if province:
        source = cat.table(
            "city_code", "province_code", exclude=("user_id", "order_id"), layer="ods"
        )
        cities = lookup(cat, profiles, source, "city_code", "province_code")
        joins.append(Join(cities, "c", "u.city_code=c.city_code"))
        region = "c.province_code"
    selected = f"r.parts {op} {n}"
    total = "SUM(r.amount)"
    return Layer(
        keyed(facts.orders, "order_id", "user_id"),
        project(
            names,
            {
                level: region,
                "refunded": "COUNT(*)",
                "split_count": f"SUM({conditional(selected)})",
                "split_share": ratio(f"SUM({conditional(selected, 'r.amount')})", total),
            },
        ),
        alias="o",
        joins=tuple(joins),
        group=(region,),
        having=(total + OPS[threshold[1]] + threshold[2].replace("零", "0"),),
        label="经订单买家的档案定位区域，分次退款只限制分子，区域退款合计限定分组",
    )


class _FullJoin(Join):
    """两端已各自按相同键归并，连接时保留任一端独有的键。"""

    def sql(self):
        require(not self.left)
        return " FULL OUTER" + super().sql()


def _daily_sum(rows, amount):
    return Layer(
        rows,
        {"event_day": rows["dt"], "amount": f"SUM({rows[amount]})"},
        group=(rows["dt"],),
        label="按支付日合计支付" if amount == "pay_amount" else "按退款发生日合计退款",
    )


def _cash_flow(cols, scope, cat):
    require(not cols.tail)
    scope.take(r"订单(?:自身|自己)?的?dt(?:来)?计支付")
    scope.take(r"(?:各自|自身|自己)的?dt(?:来)?计退款")
    scope.take(r"(?:任一(?:种|项)|任意一项)(?:发生|有记录)(?:都|也)要?(?:出一行|列出|保留)")
    scope.take(r"(?:另一项)?缺失(?:按|记作|补|填)[零0](?:处理)?")
    sort = scope.take(r"(?:依|按)(?:日期|dt)(升序|降序|从早到晚|从晚到早)")
    scope.finish(r"财务|需要|逐日|每天|每日|收支|滚动|结余|退款|各笔|每笔|哪天")
    names = labels(
        cols,
        {
            "dt": DAY,
            "daily_pay": r"(?:当日|当天)(?:支付|实付|付款)(?:(?:金额|额)?合计|总额)",
            "daily_refund": r"(?:当日|当天)退款(?:(?:金额|额)?合计|总额)",
            "balance": r"(?:截至(?:该日|当天|当日))?(?:从(?:第一天|首日)起的?)?(?:累计支付(?:额|金额)?减去?累计退款(?:额|金额)?|累计净收入|累计结余)",
        },
        "dt",
        "balance",
    )
    facts = Events.bind(cat, "dt", "pay_amount")
    orders, refunds = facts.orders, facts.refunds
    shared_key(orders, refunds, "dt")
    daily = Layer(
        _daily_sum(orders, "pay_amount"),
        {
            "dt": "COALESCE(p.event_day,r.event_day)",
            "daily_pay": "COALESCE(p.amount,0)",
            "daily_refund": "COALESCE(r.amount,0)",
        },
        alias="p",
        joins=(_FullJoin(_daily_sum(refunds, "refund_amount"), "r", "p.event_day=r.event_day"),),
        label="保留有支付或退款的日期，缺少的一侧按零处理",
    )
    cumulative = over(
        "SUM(d.daily_pay-d.daily_refund)",
        order=("d.dt",),
        frame="ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW",
    )
    return Layer(
        daily,
        project(names, {**{k: "d." + k for k in daily.columns}, "balance": cumulative}),
        alias="d",
        order=("d.dt" + (" DESC" if sort[1] in ("降序", "从晚到早") else ""),),
        label="按时间正序累计每日净额，再按要求排列日期",
    )


def refunds(cols: Columns, cat: Catalog):
    scope = Scope(cols.scope)
    scope.take(RAW)
    if re.search(_PROFILE, scope.text):
        return _regional(cols, scope, cat)
    scope.take(REFUNDS)
    if re.search(_PAYMENT_DAY, scope.text):
        return _same_day(cols, scope, cat)
    if re.search("dt", scope.text, re.I):
        return _cash_flow(cols, scope, cat)
    return _repeat(cols, scope, cat)
