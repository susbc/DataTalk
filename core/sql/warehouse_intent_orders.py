"""按最终分组反推订单属性、退款的计量单位、买家资格和组内排名。"""

from __future__ import annotations

import re

from .relational import Join, Layer, conditional, number, over
from .warehouse_layers import RAW, ITEM_SOURCE, _N, _profiles, goods_source, orders_source
from .warehouse_metrics import GROSS, RankedRange
from .warehouse_steps_refunds import Events, _PROFILE, _REFUNDED, _REGION, _ORDERS
from .warehouse_steps_reports import _SEGMENTS, _TOTAL
from .warehouse_steps_scope import (
    AMOUNT,
    BUYER,
    BUYERS,
    CMP,
    ITEM_KEY,
    OPS,
    ORDER_KEY,
    PAY,
    RATIO,
    REFUND,
    REFUNDS,
    USER_KEY,
    keyed,
    labels,
    link,
    lookup,
    numeric,
    project,
    ratio,
    require,
)

_CATEGORY, _CAT_ID = _SEGMENTS["category_id"]
_NET = r"(?:净销售额|净额)"
_SPLIT = r"(?:分次|分笔|多笔|多次|拆分)退款?"
_CROSS = r"跨(?:日|天)退款"
_ORDER = r"(?:一笔订单|同一(?:张订单|单)|同一个订单|每张订单|每单)"
_ZERO = r"时?后两(?:项|列)(?:记|填|补|为)[零0]"
_TIE = r"(?:一样|相同|一致)"
_ENTITY = {
    "user_id": (BUYER, USER_KEY),
    "goods_id": (r"商品", ITEM_KEY),
    "city_code": _SEGMENTS["city_code"],
    "province_code": (r"省份?", r"省份?(?:代码|编码)"),
}


def _zero_tail(scope, names, empty, pair):
    if scope.take(rf"(?:没有|无){empty}{_ZERO}", optional=True):
        require(set(names[-2:]) == set(pair))


def _refund_groups(cols, scope, cat, key):
    entity, label = _ENTITY[key]
    by_day = any(re.search(_CROSS, item) for item in cols.items)
    tag = _CROSS if by_day else _SPLIT
    part = rf"(?:其中)?{tag}的?订单的?"
    numerator = rf"{part}(?:全部|所有)?{REFUND}"
    total = rf"(?:本|全|该){entity}(?:全部|所有)?{REFUND}"
    names = labels(
        cols,
        {
            key: label,
            "refunded": _REFUNDED,
            "selected": rf"(?:其中)?{tag}的?{_ORDERS}",
            "selected_payment": rf"{part}原?{PAY}{_TOTAL}?",
            "selected_refund": rf"{numerator}{_TOTAL}?",
            "refund_share": rf"{numerator}(?:除以|占){total}(?:得到)?的?{RATIO}",
        },
        key,
        "refunded",
    )
    require({"selected", "selected_payment", "selected_refund", "refund_share"}.intersection(names))
    scope.take(RAW)
    if by_day:
        scope.take(rf"{REFUNDS}的?dt(?:区分日期)?")
        op, n = scope.frequency("个?", r"不同(?:的)?(?:日期|退款日)退款?")
        scope.take(REFUNDS, optional=True)
        scope.take(r"(?:多笔|多次)退款时", optional=True)
        scope.take(r"(?:是否|会不会)会?跨(?:好几|多)天", optional=True)
        scope.take(rf"{_ORDER}的?(?:支付|{PAY})只(?:算|计)一次", optional=True)
    else:
        scope.take(REFUNDS)
        op, n = scope.frequency(r"(?:笔|次)", r"退款")
    require(op in (">", ">=") and (n > 1 or op == ">"))
    _zero_tail(
        scope,
        names,
        tag,
        ("selected", "selected_payment" if "selected_payment" in names else "selected_refund"),
    )
    regional = key in ("province_code", "city_code")
    if regional:
        scope.take(_PROFILE)
        if key == "province_code":
            scope.take(_REGION)
        scope.take(r"(?:注册|所在|归属)城市")
    cutoff = scope.take(
        rf"(?:{entity}内?|本{entity})(?:所有|全部)?(?:退款合计|{REFUND}{_TOTAL}?)(?:为正|({CMP})({AMOUNT})元?)",
        optional=True,
    )
    require(cutoff or "refund_share" not in names)
    # 从退款记录出发只能覆盖有退款的主体。全体买家或商品还需要保留零退款组。
    if not cutoff:
        require(not re.search(rf"(?:所有|全部|每[位个款座]?){entity}", scope.text))
    scope.finish(
        rf"(?:{tag}|跨日|跨天)指",
        _ORDER,
        tag,
        entity,
        r"有过?退款|发生过?退款",
        r"就算|算作|视为|关联|对上|把|在|去|取|来自|估|占的金额份额",
        BUYER if regional else entity,
    )
    # 同一计数框架可绑定不同观察单位。退款日去重不会影响逐笔相加的退款额。
    fields = ["user_id" if regional else key]
    need_payment = "selected_payment" in names
    if need_payment:
        fields.append("pay_amount")
    facts = Events.bind(cat, *(k for k in fields if k != "user_id"))
    orders, refunds = facts.orders, facts.refunds
    link(cat, orders, refunds, "order_id")
    counted = f"COUNT(DISTINCT {refunds['dt']})" if by_day else "COUNT(*)"
    amounts = "selected_refund" in names or "refund_share" in names or cutoff
    per_order = Layer(
        refunds,
        {
            "purchase_key": refunds["order_id"],
            "number_seen": counted,
            **({"amount": f"SUM({refunds['refund_amount']})"} if amounts else {}),
        },
        group=(refunds["order_id"],),
        label="按订单统计不同退款日" if by_day else "按订单汇总退款笔数和金额",
    )
    joins = [Join(per_order, "r", "o.order_id=r.purchase_key")]
    group = "o." + key
    if regional:
        profile = _profiles(cat)
        users = lookup(cat, orders, profile, "user_id", "city_code")
        joins.append(Join(users, "u", "o.user_id=u.user_id"))
        group = "u.city_code"
        if key == "province_code":
            cities = cat.table("city_code", key, exclude=("user_id", "order_id"), layer="ods")
            areas = lookup(cat, profile, cities, "city_code", key)
            joins.append(Join(areas, "c", "u.city_code=c.city_code"))
            group = "c." + key
    selected = f"r.number_seen {op} {n}"
    amount = f"SUM({conditional(selected, 'r.amount')})"
    refunded = "SUM(r.amount)"
    having = ()
    if cutoff:
        test = OPS[cutoff[1]] + cutoff[2].replace("零", "0") if cutoff[1] else ">0"
        having = (refunded + test,)
    return Layer(
        keyed(orders, "order_id", *fields),
        project(
            names,
            {
                key: group,
                "refunded": "COUNT(*)",
                "selected": f"SUM({conditional(selected)})",
                "selected_payment": f"SUM({conditional(selected, 'o.pay_amount')})",
                "selected_refund": amount,
                "refund_share": ratio(amount, refunded),
            },
        ),
        alias="o",
        joins=tuple(joins),
        group=(group,),
        having=having,
        label="保留全部发生退款的订单，按订单资格条件计数或累加金额，每张原订单只计一次",
    )


def _tie(scope, basis, key):
    order = scope.take(rf"(?:{basis})时?按?{key}(小的优先|大的优先|升序|降序|小的在前|大的在前)")
    return " DESC" if order[1].startswith(("大", "降")) else ""


def _classified(cat, orders, attributes):
    goods = goods_source(cat, orders)
    dimension = lookup(cat, orders, goods, "goods_id", "category_id")
    return keyed(orders, "order_id", "user_id", "goods_id", *attributes), Join(
        dimension, "g", "o.goods_id=g.goods_id"
    )


def _change(cols, scope, cat):
    # 由输出的第几单约束配对位置。首单之后的其他订单不参与人数和金额。
    later = rf"第({_N})(?:单|笔订单)"
    changed = rf"(?:更?换了?)(?:商品)?{_CATEGORY}"
    names = labels(
        cols,
        {
            "category_id": _CAT_ID,
            "population": rf"(?:这批|这些)?{BUYERS}",
            "changed": rf"{later}(?:{changed})的?(?:人数|{BUYERS})",
            "changed_pay": rf"(?:这批|这些)?(?:{changed})的?{BUYER}的?{later}的?{PAY}{_TOTAL}",
        },
        "category_id",
        "changed",
    )
    scope.take(RAW)
    scope.take(ITEM_SOURCE)
    scope.take(r"(?:创建时间|下单时间)(?:排先后|升序|从早到晚)")
    direction = _tie(scope, r"同一?(?:时刻|时间)|时间相同|同秒", ORDER_KEY)
    scope.take(rf"按(?:第[一1]单|首单)的?(?:商品)?{_CATEGORY}")
    count = scope.take(rf"(?:至少|不少于)(?:下过|有)?({_N})(?:单|笔订单)")
    position = number(count[1])
    indices = re.findall(rf"第({_N})(?:次下单|单|笔订单)", scope.text + "," + ",".join(cols.items))
    require(indices and all(number(idx) == position for idx in indices))
    _zero_tail(scope, names, rf"人(?:{changed})", ("changed", "changed_pay"))
    scope.finish(
        GROSS, rf"第{_N}次下单时?", changed, rf"(?:商品)?{_CATEGORY}", BUYER, r"吗|只看|仅看|人"
    )
    orders = orders_source(cat, "goods_id", "create_time", "pay_amount")
    numeric(orders, "pay_amount")
    base, dimension = _classified(cat, orders, ("create_time", "pay_amount"))
    classified = Layer(
        base,
        {**{k: "o." + k for k in base.columns if k != "goods_id"}, "category_id": "g.category_id"},
        alias="o",
        joins=(dimension,),
        label="按商品编号为订单绑定类目",
    )

    def at(index, field):
        return f"MAX({conditional(f's.position_no={index}', 's.' + field, 'NULL')})"

    pairs = RankedRange("user_id", position, ("d.create_time", "d.order_id" + direction)).aggregate(
        classified,
        {
            "first_category": at(1, "category_id"),
            "next_category": at(position, "category_id"),
            "amount": at(position, "pay_amount"),
        },
        "只保留达到指定单数的买家，配对首单与指定位置的订单",
    )
    selected = "b.first_category<>b.next_category"
    return Layer(
        pairs,
        project(
            names,
            {
                "category_id": "b.first_category",
                "population": "COUNT(*)",
                "changed": f"SUM({conditional(selected)})",
                "changed_pay": f"SUM({conditional(selected, 'b.amount')})",
            },
        ),
        alias="b",
        group=("b.first_category",),
        label="按首单类目汇总买家人数，条件统计换类目人数及对应订单的支付额",
    )


def _rank(cols, scope, cat):
    # 输出类目并不能证明每个类目都要单独排名。
    require(re.search(rf"(?:每个?|各个?|按)(?:商品)?{_CATEGORY}", scope.text))
    names = labels(
        cols,
        {
            "category_id": _CAT_ID,
            "user_id": USER_KEY,
            "orders": rf"(?:该{BUYER}在(?:这个|该|本){_CATEGORY}的?)?{_ORDERS}",
            "net": rf"(?:订单)?{_NET}{_TOTAL}",
            "position_no": "名次|排名",
        },
        "category_id",
        "user_id",
        "net",
    )
    scope.take(RAW)
    scope.take(ITEM_SOURCE)
    scope.take(rf"{PAY}(?:扣掉|扣除|减去)(?:该单|本单|每单)(?:每一?笔|全部|所有)退款(?:金额)?")
    scope.take(rf"(?:没有?|无)退款的?按(?:原金额算|{PAY}算)")
    scope.take(rf"(?:只排|只看|仅排|只保留){_NET}{_TOTAL}(?:为正|大于[零0])")
    direction = _tie(scope, rf"(?:金额|{_NET}){_TIE}|同额", USER_KEY)
    top = scope.take(rf"(?:排|取|排名|位列)?前({_N})(?:名|位|人)")
    n = number(top[1])
    fewer = scope.take(rf"不足({_N})人(?:照常|也)保留", optional=True)
    require(not fewer or number(fewer[1]) == n)
    scope.take(rf"(?:按|看)(?:订单)?{_NET}(?:看贡献|降序|从高到低)?")
    scope.finish(rf"(?:商品)?{_CATEGORY}", BUYER, r"归类|内|到|谁")
    facts = Events.bind(cat, "goods_id", "pay_amount")
    base, dimension = _classified(cat, facts.orders, ("pay_amount",))
    net = "SUM(o.pay_amount-COALESCE(r.amount,0))"
    buyers = Layer(
        base,
        {"category_id": "g.category_id", "user_id": "o.user_id", "orders": "COUNT(*)", "net": net},
        alias="o",
        joins=(facts.by_order(cat, keep_all=True, with_value=True), dimension),
        group=("g.category_id", "o.user_id"),
        having=(net + ">0",),
        label="按类目和买家汇总全部订单和扣除退款后的净额，再保留合计为正的买家",
    )
    ranked = Layer(
        buyers,
        {
            **{k: "b." + k for k in buyers.columns},
            "position_no": over(
                "ROW_NUMBER()", ("b.category_id",), ("b.net DESC", "b.user_id" + direction)
            ),
        },
        alias="b",
        label="在各类目内按净额降序排名，同额按买家编号决胜",
    )
    return ranked.filter_rows("s", names, f"s.position_no<={n}", label="在排名完成后按名次上限筛选")


def orders(cols, scope, cat, keys):
    if keys == {"category_id", "user_id"}:
        return _rank(cols, scope, cat)
    if keys == {"category_id"}:
        return _change(cols, scope, cat)
    if len(keys) == 1 and keys <= _ENTITY.keys():
        return _refund_groups(cols, scope, cat, next(iter(keys)))
