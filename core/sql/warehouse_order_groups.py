"""订单维度的归属、存在性和组内排名。只编译完整绑定到已知来源的查询。"""

from __future__ import annotations

from datetime import date
import re

from ..chain.query_plan import QueryPlan
from .candidate_plan import Catalog
from .relational import Join, Layer, number, over
from .warehouse_layers import RAW, orders_source, shared_key
from .warehouse_metrics import GROSS
from .warehouse_steps_refunds import Events
from .warehouse_steps_scope import (
    BUYER,
    BUYERS,
    PAY,
    PRODUCT,
    REFUNDS,
    USER_KEY,
    Scope,
    fact,
    grain,
    keyed,
    labels,
    numeric,
    parse_columns,
    project,
    require,
)

_CATEGORY = r"(?:商品)?(?:类目|品类|类别)"
_CATEGORY_KEY = _CATEGORY + r"(?:ID|编号)"
_PROVINCE = r"省(?:份)?"
_PROVINCE_KEY = _PROVINCE + r"(?:编码|代码)"
_ITEMS = rf"(?:不同|去重){PRODUCT}(?:款|种|种类)?数|{PRODUCT}(?:款|种|种类)数"
_TOTAL = rf"(?:(?:支付|实付|付款)总额|{PAY}(?:之和|合计|总和))"
_PAID = rf"(?:(?:所有|全部)?订单的?)?{_TOTAL}"
_PRICE = rf"{PRODUCT}(?:目录)?(?:标价|原价|定价)"
_CITIES = rf"(?:{BUYER}的?)?注册城市"
_TIES = rf"并列(?:第一|第1|者)?(?:的?{_CATEGORY}|的?{BUYER})?(?:全部|都|均|一起)?(?:保留|列出|算)"
_NONE = r"(?:(?:从来)?没有|无|从未有?|未有)(?:过|任何)?(?:订单)?退款(?:记录|流水)?"


def _bind(cat, rows, key, *attrs):
    dim = cat.table(key, *attrs, exclude=("order_id",), layer="ods")
    shared_key(rows, dim, key)
    cat.check_join_keys(rows, dim, {(rows[key], dim[key])})
    return dim


def _orders(cat, *attrs, refunds=False):
    rows = orders_source(cat, *attrs)
    if "pay_amount" in attrs:
        numeric(rows, "pay_amount")
    facts = keyed(rows, "order_id", "user_id", *attrs)
    joins = []
    if refunds:
        events = cat.table("refund_id", "order_id", layer="ods")
        grain(events, "refund_id")
        cat.check_join_keys(rows, events, {(rows["order_id"], events["order_id"])})
        joins.append(Events(rows, events).by_order(cat, keep_all=True))
    return rows, facts, joins


def _first(groups, partition, measure, names, order=()):
    ranked = Layer(
        groups,
        {
            **{k: k for k in groups.columns},
            "position_no": over("DENSE_RANK()", (partition,), (measure + " DESC",)),
        },
        alias="m",
        label="按组内汇总指标降序排名",
    )
    return Layer(
        ranked,
        project(names, {k: k for k in groups.columns}),
        alias="s",
        where=("position_no=1",),
        order=order,
        label="保留全部并列第一",
    )


def _month(cols, scope, cat):
    scope.take(r"订单明细(?:表)?")
    scope.take(rf"(?:按|每个|各){_CATEGORY}(?:分组)?")
    period = scope.take(r"([1-9][0-9]{3})年([01]?\d)月")
    year, month = map(int, period.groups())
    start = date(year, month, 1)
    end = date(year + (month == 12), month % 12 + 1, 1)
    scope.take(r"净销售额(?:为正(?:数)?|(?:严格)?(?:大于|高于|>)[0零])")
    vocab = {
        "category_id": _CATEGORY_KEY,
        "item_count": _ITEMS,
        "buyer_count": rf"(?:不同|去重){BUYERS}",
        "total_paid": _PAID,
    }
    reference = re.fullmatch(r"(?:这|上述|以上)([二两三23])项", cols.items[-1])
    if reference:
        require(len(cols.items) == 2)
        require(re.fullmatch(_CATEGORY_KEY, cols.items[0], re.I))
        measures = {
            "item_count": rf"多少(?:款|种|个)不同{PRODUCT}",
            "buyer_count": rf"多少(?:名|位|个)不同{BUYER}",
            "total_paid": _PAID,
        }
        positions = {
            k: match.start() for k, p in measures.items() if (match := re.search(p, scope.text))
        }
        require(len(positions) == number(reference[1]))
        names = ("category_id", *sorted(positions, key=positions.get))
        for k in positions:
            scope.take(measures[k])
    else:
        names = labels(cols, vocab, "category_id")
    scope.finish(
        rf"(?:只列|只看|仅统计)有(?:这类|此类|符合条件的)?订单的{_CATEGORY}",
        r"成交情况|涉及|这些|订单|另计",
    )
    keys = {"item_count": "goods_id", "buyer_count": "user_id", "total_paid": "pay_amount"}
    rows = fact(
        cat,
        "dwd",
        ("order_id",),
        "category_id",
        "dt",
        "net_sales_amount",
        *(keys[k] for k in names if k in keys),
    )
    dt = rows["dt"]
    field = rows.field("dt")
    kind = re.fullmatch(r"STRING|DATE|(?:VAR)?CHAR\((\d+)\)", str(field.get("column_type")), re.I)
    require(kind and (not kind[1] or int(kind[1]) >= 10))
    require(
        not re.search(
            r"yyyymm|年[月日]|yyyy/",
            " ".join(str(field.get(k) or "") for k in ("description", "column_comment", "comment")),
            re.I,
        )
    )
    expressions = {"category_id": rows["category_id"]}
    for k in names:
        if k in keys:
            field_name = rows[keys[k]]
            expressions[k] = (
                f"SUM({field_name})" if k == "total_paid" else f"COUNT(DISTINCT {field_name})"
            )
    return Layer(
        rows,
        project(names, expressions),
        group=(rows["category_id"],),
        where=(f"{dt}>='{start}'", f"{dt}<'{end}'", f"{rows['net_sales_amount']}>0"),
        label="按自然月筛选净销售额为正的明细，再按类目汇总指定指标",
    )


def _unrefunded_members(cols, scope, cat):
    scope.take(_NONE)
    scope.take(rf"注册{BUYER}")
    scope.take(r"(?:没(?:有)?|未)下过?单(?:也|的也)(?:算|计入|包括)")
    scope.take(rf"(?:所有|全部|每个|各){_PROVINCE}(?:都要|都保留|全部保留)")
    scope.take(r"(?:没(?:有)?符合条件的?(?:人|用户)|无人|零人)(?:填|补|显示|记为)[零0]")
    scope.take(rf"{_CITIES}(?:归省|所属省份|所在省份)")
    scope.finish(rf"{_PROVINCE}|城市(?:信息)?|{BUYER}(?:档案|资料|按ID计数)|{RAW}|{REFUNDS}")
    names = labels(
        cols,
        {
            "province_code": _PROVINCE_KEY,
            "province_name": rf"{_PROVINCE}名称?|名称",
            "people": rf"人数|(?:注册)?{BUYERS}",
        },
        "province_code",
        "people",
    )
    rows, facts, joins = _orders(cat, refunds=True)
    users = _bind(cat, rows, "user_id", "city_code")
    attrs = ("province_code", "province_name") if "province_name" in names else ("province_code",)
    cities = _bind(cat, users, "city_code", *attrs)
    refunded = Layer(
        facts,
        {"user_id": "o.user_id"},
        alias="o",
        joins=joins,
        where=("r.purchase_key IS NOT NULL",),
        distinct=True,
        label="先确定有退款订单的用户集合",
    )
    dimensions = {k: "c." + k for k in attrs}
    return Layer(
        keyed(cities, "city_code", *attrs),
        project(
            names,
            {
                **dimensions,
                "people": "COUNT(DISTINCT CASE WHEN f.user_id IS NULL THEN u.user_id END)",
            },
        ),
        alias="c",
        joins=(
            Join(keyed(users, "user_id", "city_code"), "u", "c.city_code=u.city_code", left=True),
            Join(refunded, "f", "u.user_id=f.user_id", left=True),
        ),
        group=tuple(dimensions.values()),
        label="保留全部省份，只计没有退款的用户，包括未下单用户",
    )


def _buyers(cols, scope, cat):
    scope.take(rf"{BUYER}(?:购买过?|买过?)")
    op, n = scope.frequency(r"(?:种|款|个)", rf"不同{PRODUCT}")
    scope.take(r"(?:至少)?有(?:一|1)(?:单|笔订单)(?:发生过?|有过?)?退款")
    scope.finish(
        r"而且|同时|(?:未|没有)退款(?:的)?订单也(?:计入|算入)(?:总额|支付总额)",
        GROSS,
        r"(?:拆分|多笔|多次)退款(?:不得|不能)让订单重复(?:计算|计数)",
    )
    names = labels(
        cols,
        {
            "user_id": USER_KEY,
            "user_name": BUYER + r"名(?:称)?",
            "item_count": rf"(?:(?:购买过?|买过)的)?(?:{_ITEMS})",
            "total_paid": rf"(?:所有|全部)订单的?{_TOTAL}",
        },
        "user_id",
        "item_count",
        "total_paid",
    )
    rows, facts, joins = _orders(cat, "goods_id", "pay_amount", refunds=True)
    dims = {"user_id": "o.user_id"}
    if "user_name" in names:
        users = _bind(cat, rows, "user_id", "user_name")
        joins.append(Join(keyed(users, "user_id", "user_name"), "u", "o.user_id=u.user_id"))
        dims["user_name"] = "u.user_name"
    count = "COUNT(DISTINCT o.goods_id)"
    return Layer(
        facts,
        project(names, {**dims, "item_count": count, "total_paid": "SUM(o.pay_amount)"}),
        alias="o",
        joins=joins,
        group=tuple(dims.values()),
        having=(f"{count}{op}{n}", "COUNT(r.purchase_key)>0"),
        label="在全部订单上筛选购买种类数及有过退款的买家，不因拆分退款重复计款",
    )


def _category_orders(cols, scope, cat, *, rank):
    if rank:
        scope.take(_CITIES)
        scope.take(rf"(?:{_ITEMS})(?:最多|最高)")
        scope.take(_TIES)
        scope.take(_CATEGORY)
        scope.finish(r"(?:只|仅)(?:看|统计|保留)有订单的组合|城市|实际|下单|买到|购买")
        attrs = ("category_id", "category_name")
        key = "city_code"
        dims = {
            key: "u.city_code",
            "category_id": "g.category_id",
            "category_name": "g.category_name",
        }
        names = labels(
            cols,
            {
                key: "城市(?:代码|编码)",
                "category_id": _CATEGORY_KEY,
                "category_name": _CATEGORY + r"名(?:称)?",
                "item_count": _ITEMS,
            },
            key,
            "category_id",
            "item_count",
        )
        if "category_name" not in names:
            attrs = ("category_id",)
            dims.pop("category_name")
        metrics = {"item_count": "COUNT(DISTINCT o.goods_id)"}
        where = ()
    else:
        scope.take(rf"{PAY}(?:低于|小于|<){_PRICE}")
        scope.take(_NONE)
        gender = rf"(?:{BUYER})?性别"
        by = scope.take(
            rf"按照?(?:({gender})[和与、]{_CATEGORY_KEY}|{_CATEGORY_KEY}[和与、]{gender})(?:分组)?"
        )
        scope.finish(r"只看|仅看|并且|订单")
        attrs = ("category_id", "price")
        key = "gender"
        dims = {key: "u.gender", "category_id": "g.category_id"}
        names = labels(
            cols,
            {
                "gender": gender,
                "category_id": _CATEGORY_KEY,
                "buyer_count": rf"(?:去重|不同){BUYERS}",
                "order_count": r"订单(?:笔数|量|数)",
                "total_paid": _PAID,
            },
        )
        if dims.keys().isdisjoint(names):
            grouping = tuple(dims) if by[1] else tuple(reversed(dims))
            names = (*grouping, *names)
        require(dims.keys() < set(names))
        metrics = {
            "buyer_count": "COUNT(DISTINCT o.user_id)",
            "order_count": "COUNT(*)",
            "total_paid": "SUM(o.pay_amount)",
        }
        where = ("o.pay_amount<g.price", "r.purchase_key IS NULL")
    rows, facts, joins = _orders(
        cat, "goods_id", *(() if rank else ("pay_amount",)), refunds=not rank
    )
    users = _bind(cat, rows, "user_id", key)
    goods = _bind(cat, rows, "goods_id", *attrs)
    if not rank:
        numeric(goods, "price")
    joins.extend(
        (
            Join(keyed(users, "user_id", key), "u", "o.user_id=u.user_id"),
            Join(keyed(goods, "goods_id", *attrs), "g", "o.goods_id=g.goods_id"),
        )
    )
    groups = Layer(
        facts,
        project(names, {**dims, **metrics}),
        alias="o",
        joins=joins,
        group=tuple(dims.values()),
        where=where,
        label="按注册城市和类目去重商品" if rank else "按性别和类目只汇总低于标价且无退款的订单",
    )
    return _first(groups, key, "item_count", names) if rank else groups


def _savings(cols, scope, cat):
    scope.take(rf"{_CITIES}(?:所属|所在|归属){_PROVINCE}")
    scope.take(rf"(?:累计|总)优惠(?:额|金额)?(?:最多|最高)的?{BUYER}")
    scope.take(_TIES)
    scope.take(rf"(?:每单|每笔订单)优惠(?:金额|额)?(?:用|为|等于){_PRICE}减去?(?:订单)?{PAY}")
    scope.take(GROSS)
    order = ()
    if scope.take(rf"按{_PROVINCE_KEY}[、和]{USER_KEY}(?:依次)?升序(?:排列|排序)?", optional=True):
        order = ("province_code ASC", "user_id ASC")
    scope.finish()
    names = labels(
        cols,
        {
            "province_code": rf"(?:有{BUYER}的)?{_PROVINCE_KEY}",
            "user_id": USER_KEY,
            "savings": r"优惠总额|累计优惠(?:额|金额)?",
        },
        "province_code",
        "user_id",
        "savings",
    )
    rows, facts, joins = _orders(cat, "goods_id", "pay_amount")
    users = _bind(cat, rows, "user_id", "city_code")
    cities = _bind(cat, users, "city_code", "province_code")
    goods = _bind(cat, rows, "goods_id", "price")
    numeric(goods, "price")
    joins.extend(
        (
            Join(keyed(users, "user_id", "city_code"), "u", "o.user_id=u.user_id"),
            Join(keyed(cities, "city_code", "province_code"), "c", "u.city_code=c.city_code"),
            Join(keyed(goods, "goods_id", "price"), "g", "o.goods_id=g.goods_id"),
        )
    )
    savings = Layer(
        facts,
        {
            "province_code": "c.province_code",
            "user_id": "o.user_id",
            "order_id": "o.order_id",
            "saved": "MIN(g.price)-MIN(o.pay_amount)",
        },
        alias="o",
        joins=joins,
        group=("c.province_code", "o.user_id", "o.order_id"),
        label="按订单计算标价与支付金额之差",
    )
    groups = Layer(
        savings,
        {"province_code": "province_code", "user_id": "user_id", "savings": "SUM(saved)"},
        alias="d",
        group=("province_code", "user_id"),
        label="按省份和买家累计优惠",
    )
    return _first(groups, "province_code", "savings", names, order)


def order_groups(plan: QueryPlan, cat: Catalog) -> Layer | None:
    """限定单一事实来源，完整解析投影和尾部限制后才绑定元数据。"""
    text = plan.text
    if not re.search(r"净销售额|退款|并列", text):
        return
    try:
        if "净销售额" in text:
            text = text.replace("另给出", "另计")
        if re.search(_PRICE, text) and "退款" in text:
            text = re.sub(
                r"[,。](?:只有|仅有)符合条件的(?:组合|分组)才(?:输出|列出|展示)[。!?]?$", "", text
            )
        cols = parse_columns(text)
        if not cols:
            return
        scope = Scope(cols.scope + "," + cols.tail)
        if "净销售额" in text:
            return _month(cols, scope, cat)
        if "优惠" in text:
            return _savings(cols, scope, cat)
        if "省" in text:
            return _unrefunded_members(cols, scope, cat)
        if re.search(_PRICE, text):
            return _category_orders(cols, scope, cat, rank=False)
        if "并列" in text:
            return _category_orders(cols, scope, cat, rank=True)
        if "退款" in text:
            return _buyers(cols, scope, cat)
    except (KeyError, ValueError):
        return None
