"""先解析请求的列与作用域，再把明细、分组、分区以及结果筛选组成独立查询层。"""

from __future__ import annotations

import re

from sqlglot import exp

from ..chain.query_plan import QueryPlan
from .candidate_plan import Candidate, Catalog
from .relational import Join, Layer, conditional, over
from .warehouse_composition import Columns, _DIRECTIONS, _DIR
from .warehouse_layers import ITEM_SOURCE, RAW, orders_source
from .warehouse_metrics import GROSS
from .warehouse_order_groups import order_groups
from .warehouse_steps_refunds import refunds
from .warehouse_steps_reports import reports
from .warehouse_steps_scope import (
    AMOUNT,
    BUYER,
    BUYERS,
    CMP,
    DAY,
    ITEM_KEY,
    OPS,
    ORDER_KEY,
    PAY,
    PRODUCT,
    RATIO,
    REFUND,
    REFUNDS,
    USER_KEY,
    Scope,
    fact,
    grain,
    labels,
    lookup,
    numeric,
    parse_columns,
    project,
    ratio,
    require,
)

_DETAIL = r"订单明细(?:表)?"
_ITEM_NAME = r"商品名(?:称)?"
_FIRST = r"(?:首次|第一次|头一次)(?:购买|买|买到)"
_ITEM = rf"(?:该|这|某|本|同一)?(?:款{PRODUCT}?|{PRODUCT})"
_TIE = r"(?:同一?(?:时间|时刻)|时间相同|同秒)"
_PREVIOUS = r"(?:上一|前一)(?:单|笔订单|张订单)"
_CURRENT = r"(?:本单|当前|这单|本次)"
_FULL = r"(?:全额退款|全退|全额退回)"
_POSITIVE = r"(?:正金额|正额|支付金额为正的?)订单"
_NO_DEDUCT = rf"{GROSS}|退款不(?:参与|扣除?|影响(?:判定|统计)?)"


def _extract(cols, cat, question):
    """明细条件只认显式编码、带界符的原名称和直接指向金额的数值边界。"""
    scope = Scope(cols.scope)
    scope.take(_DETAIL)
    names = labels(
        cols,
        {
            "order_id": ORDER_KEY,
            "user_id": USER_KEY,
            "goods_id": ITEM_KEY,
            "goods_name": _ITEM_NAME,
            "pay_amount": PAY,
            "refund_amount": REFUND,
            "category_name": r"(?:类目|品类)名(?:称)?",
        },
        "order_id",
    )
    if cols.tail:
        scope.text += "," + cols.tail
    sort = scope.take(rf"(?:按)?{ORDER_KEY}({_DIR})(?:排列|排序|排)?")
    gender = scope.take(rf"(?:([男女])性?{BUYER}\(([FM])\)|性别(?:为|是|取|等于)([FM]))")
    code = gender[2] or gender[3]
    require(code in ("M", "F") and (not gender[1] or (gender[1] == "女") == (code == "F")))
    attribute = scope.take(
        r"(?:类目|品类)名(?:称)?(?:用|是|取|为|等于)(?:“([一-鿿A-Za-z0-9]{1,32})”|「([一-鿿A-Za-z0-9]{1,32})」)"
    )
    value = attribute[1] or attribute[2]
    require(f"“{value}”" in question or f"「{value}」" in question)
    # 标题中的类目如与显式值不同，不能靠标题另猜一个条件。
    scope.take(rf"(?:购买|买)(?:了|的)?{re.escape(value)}(?:类目|品类)商品", optional=True)
    amount = scope.take(rf"{REFUND}({CMP})({AMOUNT})元?")
    scope.finish(r"导出|订单|单子|只列|筛选")
    rows = fact(cat, "dwd", ("order_id",), "category_name", "gender", "refund_amount", "pay_amount")
    where = [
        f"{rows[key]}={exp.Literal.string(v).sql(dialect='hive')}"
        for key, v in (("category_name", value), ("gender", code))
    ]
    where.append(rows["refund_amount"] + OPS[amount[1]] + amount[2].replace("零", "0"))
    return Layer(
        rows,
        {name: rows[name] for name in names},
        where=tuple(where),
        order=(rows["order_id"] + _DIRECTIONS[sort[1]],),
        label="在同一订单明细行核对类目、性别编码和退款额，按指定方向排列订单号",
    )


def _full_refunds(cols, cat):
    scope = Scope(cols.scope)
    scope.take(_DETAIL)
    scope.take(rf"{PAY}(?:大于[0零]|为正)")
    scope.take(rf"{REFUND}(?:等于{PAY}|与{PAY}相等)(?:才|时)?(?:算|视为){_FULL}")
    scope.finish(PRODUCT, _POSITIVE, _FULL, r"只算|只统计|只看|订单")
    require(
        not cols.tail
        or re.fullmatch(rf"(?:没有|无){_FULL}(?:订单)?的?{PRODUCT}也(?:要|列出|保留)", cols.tail)
    )
    names = labels(
        cols,
        {
            "goods_id": ITEM_KEY,
            "orders": rf"{_POSITIVE}(?:总)?数",
            "refunded": rf"{_FULL}订单数",
            "fraction": rf"{_FULL}订单数?占{_POSITIVE}数?的?{RATIO}|{_FULL}率",
        },
        "goods_id",
        "orders",
    )
    require("refunded" in names or "fraction" in names)
    rows = fact(cat, "dwd", ("order_id",), "goods_id", "pay_amount", "refund_amount")
    pay, refund = rows["pay_amount"], rows["refund_amount"]
    count = f"SUM({conditional(f'{refund}={pay}')})"
    return Layer(
        rows,
        project(
            names,
            {
                "goods_id": rows["goods_id"],
                "orders": "COUNT(*)",
                "refunded": count,
                "fraction": ratio(count, "COUNT(*)"),
            },
        ),
        where=(f"{pay}>0",),
        group=(rows["goods_id"],),
        label="在正支付订单内按退款额与支付额相等判断全退，保留全退数为零的商品",
    )


def _first_buyers(cols, scope, cat):
    scope.take(rf"{_FIRST}{_ITEM}")
    scope.take(r"(?:按|依)下单(?:日期|日)dt")
    scope.finish(BUYER, PRODUCT, r"每天|每日|逐日")
    if cols.tail:
        scope = Scope(cols.tail)
        scope.finish(
            _NO_DEDUCT,
            r"首日(?:买了多次|多单)也只算一(?:个新人|人|次)",
            r"(?:即使)?(?:这一天|当日|当天)全是老客也(?:要列|保留|列出)",
        )
    names = labels(
        cols,
        {
            "goods_id": ITEM_KEY,
            "dt": DAY,
            "buyers": rf"(?:当日|当天)?的?(?:去重|不同)的?{BUYERS}",
            "new_buyers": rf"(?:其中)?{_FIRST}{_ITEM}的?(?:人数|{BUYERS})",
        },
        "goods_id",
        "dt",
        "new_buyers",
    )
    rows = orders_source(cat, "goods_id", "dt")
    grain(rows, "order_id")
    seen = Layer(
        rows,
        {k: rows[k] for k in ("goods_id", "user_id", "dt")},
        distinct=True,
        label="按商品、买家和下单日去重，首日多单也只保留一人",
    )
    visits = Layer(
        seen,
        {
            "goods_id": "v.goods_id",
            "dt": "v.dt",
            "first_day": over("MIN(v.dt)", ("v.goods_id", "v.user_id")),
        },
        alias="v",
        label="在买家与商品的组合内取首次下单日",
    )
    return Layer(
        visits,
        project(
            names,
            {
                "goods_id": "d.goods_id",
                "dt": "d.dt",
                "buyers": "COUNT(*)",
                "new_buyers": f"SUM({conditional('d.dt=d.first_day')})",
            },
        ),
        alias="d",
        group=("d.goods_id", "d.dt"),
        label="逐商品逐日统计活跃买家和首次购买人数",
    )


def _previous(cols, scope, cat):
    require(not cols.tail or re.fullmatch(_NO_DEDUCT, cols.tail))
    scope.take(rf"(?:各|每位|每个|按){BUYER}")
    scope.take(r"(?:按|依)(?:订单)?(?:创建时间|下单时间)(?:先后|从早到晚|升序)(?:排|排序)?")
    tie = scope.take(rf"{_TIE}(?:按)?{ORDER_KEY}({_DIR})")
    comparison = scope.take(
        rf"(?:只列|只保留|仅列|只看){PAY}(上涨|增加|上升|下降|减少|降低)的?订单"
    )
    up = comparison[1] in ("上涨", "增加", "上升")
    change = r"多花|多付" if up else r"少花|少付"
    scope.take(_PREVIOUS)
    scope.finish(BUYER, PAY, rf"(?:{change})了?钱?", r"哪几次|下单|比较|比|紧挨着|紧邻")
    names = labels(
        cols,
        {
            "user_id": USER_KEY,
            "order_id": rf"{_CURRENT}?的?{ORDER_KEY}",
            "previous_order": rf"{_PREVIOUS}的?{ORDER_KEY}",
            "amount": rf"{_CURRENT}的?{PAY}",
            "previous_amount": rf"{_PREVIOUS}的?{PAY}",
            "change_amount": rf"{_CURRENT}?(?:{change})了?(?:多少钱|金额|额度)|(?:上涨|增加)额"
            if up
            else rf"{_CURRENT}?(?:{change})了?(?:多少钱|金额|额度)|(?:下降|减少)额",
        },
        "user_id",
        "order_id",
        "previous_order",
        "change_amount",
    )
    rows = orders_source(cat, "create_time", "pay_amount")
    grain(rows, "order_id")
    numeric(rows, "pay_amount")
    order = (rows["create_time"], rows["order_id"] + _DIRECTIONS[tie[1]])

    def previous(field):
        return over(f"LAG({rows[field]},1)", (rows["user_id"],), order)

    events = Layer(
        rows,
        {
            "user_id": rows["user_id"],
            "order_id": rows["order_id"],
            "amount": rows["pay_amount"],
            "previous_order": previous("order_id"),
            "previous_amount": previous("pay_amount"),
        },
        label="每位买家按创建时间和同刻订单编号的约定顺序取上单编号与金额",
    )
    bigger, smaller = ("e.amount", "e.previous_amount") if up else ("e.previous_amount", "e.amount")
    return Layer(
        events,
        project(
            names,
            {
                **{k: "e." + k for k in events.columns},
                "change_amount": f"{bigger}-{smaller}",
            },
        ),
        alias="e",
        where=(f"{bigger}>{smaller}",),
        label="外层过滤相邻支付额的变化并按要求方向计算差额",
    )


def _buyer_share(cols, scope, cat):
    require(not cols.tail)
    count_op, n = scope.frequency(
        r"(?:人|位|名)", rf"(?:人|{BUYER})?(?:买过|购买过|下过单)的{_ITEM}"
    )
    basis = rf"{_ITEM}(?:的)?(?:所有|全部)(?:人|{BUYER})的?{PAY}"
    cutoff = scope.rate(basis)
    scope.take(
        rf"(?:一个人|个人|每人|每位{BUYER})在{_ITEM}上(?:付的钱|{PAY})(?:加起来|合计|之和|累计)"
    )
    scope.finish(r"只有|大买家|才看|就算|达标|组合", BUYER, PRODUCT, _NO_DEDUCT)
    names = labels(
        cols,
        {
            "goods_id": ITEM_KEY,
            "user_id": USER_KEY,
            "goods_name": rf"(?:{ITEM_SOURCE})(?:里|中)?的?(?:商品)?名(?:称)?",
            "member_amount": rf"(?:该|这位)?{BUYER}(?:买|购买){_ITEM}(?:付了多少钱|的?{PAY})",
            "group_amount": rf"(?:所有|全部){BUYER}(?:买|购买){_ITEM}(?:共付了多少钱|的?{PAY})",
            "group_count": rf"(?:所有|全部)?{BUYERS}",
        },
        "goods_id",
        "user_id",
        "member_amount",
        "group_amount",
    )
    rows = orders_source(cat, "goods_id", "pay_amount")
    grain(rows, "order_id")
    numeric(rows, "pay_amount")
    members = Layer(
        rows,
        {
            "goods_id": rows["goods_id"],
            "user_id": rows["user_id"],
            "member_amount": f"SUM({rows['pay_amount']})",
        },
        group=(rows["goods_id"], rows["user_id"]),
        label="按商品和买家合并重复购买的支付额",
    )
    share = Layer(
        members,
        {
            **{k: "m." + k for k in members.columns},
            "group_amount": over("SUM(m.member_amount)", ("m.goods_id",)),
            "group_count": over("COUNT(*)", ("m.goods_id",)),
        },
        alias="m",
        label="在完整商品分区中计算总支付和购买人数",
    )
    expressions = {k: "s." + k for k in share.columns}
    joins = ()
    if "goods_name" in names:
        source = cat.table("goods_id", "goods_name", exclude=("order_id", "user_id"), layer="ods")
        goods = lookup(cat, rows, source, "goods_id", "goods_name")
        joins = (Join(goods, "g", "s.goods_id=g.goods_id"),)
        expressions["goods_name"] = "g.goods_name"
    return Layer(
        share,
        project(names, expressions),
        alias="s",
        joins=joins,
        where=(
            f"s.group_count {count_op} {n}",
            cutoff.compare("s.member_amount", "s.group_amount"),
        ),
        label="按商品购买人数和个人金额门槛筛选，再按需补充商品名",
    )


def _compile(cols: Columns, cat: Catalog, question: str) -> Layer | None:
    if re.search(_DETAIL, cols.scope):
        if re.search(_FULL, cols.scope):
            return _full_refunds(cols, cat)
        return _extract(cols, cat, question)
    if re.search(RAW, cols.scope):
        if re.search(REFUNDS, cols.scope):
            return refunds(cols, cat)
        scope = Scope(cols.scope)
        scope.take(RAW)
        if re.search(_FIRST, scope.text):
            return _first_buyers(cols, scope, cat)
        if re.search(_PREVIOUS, scope.text):
            return _previous(cols, scope, cat)
        if re.search(PRODUCT, scope.text):
            return _buyer_share(cols, scope, cat)
        return None
    return reports(cols, cat)


def build(plan: QueryPlan, cat: Catalog) -> Candidate | None:
    """仅在所有输出、关联键、来源和约束都有唯一解释时提交完整候选。"""
    if cat.dialect != "hive" or not plan.text or len(plan.question) > 2000:
        return None
    if layer := order_groups(plan, cat):
        return layer.candidate("，".join(layer.stages()) + "。")
    try:
        cols = parse_columns(plan.text)
        if cols and (layer := _compile(cols, cat, plan.question)):
            return layer.candidate("，".join(layer.stages()) + "。")
    except (KeyError, ValueError):
        return None
    return None
