"""从日报、订单和用户汇总提取基础粒度，再以独立关系层完成排名、分档和条件汇总。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re

from ..chain.query_plan import QueryPlan
from ..chain.semantic_ir import Condition
from .candidate_plan import Candidate, Catalog, Relation
from .series_repair import _label
from .relational import Join, Layer, conditional, number, over
from .warehouse_metrics import (
    GROSS as _GROSS,
    RankedRange,
    RefundTiming,
    OrderDifference,
    DailyComparison,
)

PAYMENT = r"支付|实付|付款|花费|花的钱"
RAW = r"原始订单|订单原表|订单流水|订单表"
ITEM_SOURCE = r"商品资料|商品目录|商品档案|商品信息"
ID_FIRST = r"订单(?:ID|号)[^,。;]{0,6}(?:最?小(?!数)|升序|正序)|(?:较小|最小)的?订单(?:ID|号)"
_BUYER_COUNT = r"(?:买家|客户|用户|顾客|会员)(?:人)?数|购买人数|下单人数"
_N = r"(?:[1-9][0-9]{0,4}|[一二两三四五六七八九]?十[一二两三四五六七八九]?|[一二两三四五六七八九])"
_ZERO = r"(?:填|记|补|写|按|算作|设为|显示)[0零]"
_AMOUNT = r"[0-9]{1,10}(?:[.][0-9]{1,4})?"
_RAW_REJECT = r"订单明细|净额|净销售|支付成功|已完成|未完成|状态|退货"
_EXTRAS = (
    r"新增|增加一|再给|另给|附加|带上|多列|只统计前|限定|限制在|不分组|顺序排列|排序"
    r"|百分比|比例|占比|环比|同比|最近|近[一二两三四五六七八九十]|季度|按周|过去|今年|去年|小时|分钟"
    r"|剔除|排除|去掉|忽略|不考虑并列|只限|仅统计|只统计|只取|不应|不要|不需要|不以|不采用|除外"
    r"|男性|女性|男女|性别|按省|省份|年龄|只算|金额区间|不展示|只选|只返回.{0,4}列"
    r"|不取|不按|不选|不算|不使用|并非|改用|含税|为空|留空|留null|保留空|null值"
    r"|至少还|同时列|再输出|加上.{0,8}(?:列|数)|保留.{0,3}小数|精确到|截止|不列出|不显示|不返回"
)


def shared_key(left: Relation, right: Relation, key: str) -> None:
    """同一语义键可以异名，但两端须具备相同的数据类型，不能借隐式转换关联。"""
    a, b = (str(t.field(key).get("column_type") or "").upper() for t in (left, right))
    if not a or a != b:
        raise ValueError("两端关联键类型不一致")


def orders_source(catalog: Catalog, *columns: str) -> Relation:
    return catalog.table("order_id", "user_id", *columns, exclude=("refund_amount",), layer="ods")


def refunds_source(catalog: Catalog) -> Relation:
    return catalog.table("refund_id", "order_id", "refund_amount", layer="ods")


def goods_source(catalog: Catalog, orders: Relation) -> Relation:
    items = catalog.table("goods_id", "category_id", exclude=("user_id", "order_id"), layer="ods")
    shared_key(orders, items, "goods_id")
    return items


def refund_totals(catalog: Catalog, orders: Relation, *, frequency: bool = False) -> Layer:
    refund = (
        catalog.table("refund_id", "order_id", layer="ods")
        if frequency
        else refunds_source(catalog)
    )
    shared_key(orders, refund, "order_id")
    key = refund["order_id"]
    return Layer(
        refund,
        {"purchase_key": key, "parts": "COUNT(*)"}
        if frequency
        else {"purchase_key": key, "returned_amount": f"SUM({refund['refund_amount']})"},
        group=(key,),
        label="按订单统计退款次数" if frequency else "按订单汇总全部退款记录",
    )


@dataclass(frozen=True)
class DailySeries:
    """销售日报由维度、统计日和一个可加度量唯一确定。"""

    source: Relation
    key: str
    value: str
    label: str


def daily_series(plan: QueryPlan, catalog: Catalog, *, ranking: bool = False) -> DailySeries | None:
    has = plan.has
    if not ranking and has("最大|最小|降序|名次"):
        return None
    identifiers = "类目ID|城市编码|品类ID"
    quantities = "订单量|订单数|下单量"
    if ranking:
        identifiers += "|城市代码|类目编号|品类编号"
        quantities += "|订单笔数"
    if not (
        has("销售日报|每日销售|销售日汇总|销售日表")
        and has(identifiers)
        and not has(
            "加权|占比|买家|省份|商品|补零|不超过|减去|低于等于|不低于|等于均值|不高于|城市名|类目名"
        )
    ):
        return None
    if has("城市") == has("类目|品类"):
        return None
    measures = [
        (attribute, label)
        for attribute, label, pat in (
            ("pay_amount", "支付额", PAYMENT),
            ("net_sales_amount", "净销售额", "净销售|净额"),
            ("refund_amount", "退款额", "退款"),
            ("order_cnt", "订单数", quantities),
        )
        if has(pat)
    ]
    if len(measures) != 1:
        return None
    metric, label = measures[0]
    dimension = "city_code" if has("城市") else "category_id"
    keys = dict.fromkeys((dimension, metric, "dt", "order_cnt"))
    fact = catalog.table(*keys, exclude=("user_id", "goods_id"))
    return DailySeries(fact, fact[dimension], fact[metric], label)


def _month(field: str) -> str:
    return f"SUBSTR({field}, 1, 7)"


def _field(source: Relation, key: str, label: str) -> str:
    """只允许由唯一物理列名或完整业务注释绑定的指标。"""
    matches = [
        name
        for name, attr in source.fields.items()
        if name == key or re.fullmatch(label, _label(attr))
    ]
    if len(matches) != 1:
        raise ValueError("度量字段缺失或歧义")
    return source[matches[0]]


def _report_key(plan: QueryPlan) -> str | None:
    city, category = plan.has("城市"), plan.has("类目|品类")
    if city != category:
        if city and plan.has("城市(?:编码|代码)"):
            return "city_code"
        if category and plan.has("(?:类目|品类)(?:ID|编号)"):
            return "category_id"
    return None


def _daily_totals(daily: Layer, group: str, key: str, label: str) -> Layer:
    return Layer(
        daily,
        {
            key: group,
            "observed_days": "COUNT(*)",
            "orders_total": "SUM(d.daily_orders)",
            "sales_total": "SUM(d.daily_net)",
        },
        alias="d",
        group=(group,),
        label=label,
    )


def site_months(catalog: Catalog) -> Layer:
    """重复全站指标必须先按统计日收敛，两个不同日期即使金额相同也独立计入。"""
    source = catalog.table("stat_date", "global_order_cnt", "global_net_sales")
    daily = Layer(
        source,
        {
            "day_key": source["stat_date"],
            "daily_orders": source["global_order_cnt"],
            "daily_net": source["global_net_sales"],
        },
        distinct=True,
        label="按统计日与全站指标去重",
    )
    return _daily_totals(
        daily, _month("d.day_key"), "month_key", "按自然月合计有记录的天数、订单数和净销售额"
    )


_ONCE = r"(?:只|仅)(?:取|算|计|保留)(?:一次|一遍|一行|一份|一条)"
_NET = r"净销售(?:总)?额|净额"
_TOTAL = r"合计|总和|累计|总额|之和|汇总|加总"
_PAYMENT_AMOUNT = r"(?:支付|付款|实付)(?:金额|总额|额)"
_OVERALL = r"全期|全部日期|所有日期|整个期间|整个周期|统计期(?:内|间)|全时段"


def dashboard_by_entity(plan: QueryPlan, catalog: Catalog) -> Layer | None:
    """大盘每个统计日×维度只算一份，按实体汇总时保留跨日同值。"""
    dim = _report_key(plan)
    if not dim or plan.ratio:
        return None
    city = dim == "city_code"
    scope, prefix = ("城市", "city") if city else ("(?:类目|品类)", "category")
    has = plan.has
    one_day = r"(?:同一天|同日|一天(?:里|内)|每[日天]|按日)"
    entity = rf"(?:相同|同一|每[座个种]?){scope}"
    if not (
        has("统计日")
        and has(_OVERALL)
        and has(rf"(?:各|每|逐)(?:个|座)?{scope}")
        and has(rf"{entity}的?{one_day}|{one_day}的?{entity}")
        and has(_ONCE + "|去重")
        and has(rf"{scope}订单(?:总)?(?:数|量|笔数)")
        and has(rf"{scope}(?:{_NET})")
        and has("天数|多少天|有几天|统计日期数|统计日数|有记录的日期数")
        and has(_TOTAL)
        and not re.search(_EXTRAS, re.sub(_ONCE, "", plan.text))
        and not has(
            r"全站|全平台|大盘总|买家|用户|支付|退款|金额去重|跨日去重|同值|重复也|不只|不能|无需|不去重"
            r"|平均|按天列|每天一行|每月|按月|年|季度|按周|分区|最高|最低|最多|最少|升序|降序|倒序|每天只列|每周|只保留|仅保留|含退款|跨天只"
            r"|编码名|城市名|类目名|品类名|只看|只要|正数|为正|大于|小于|超过|低于|高于|达到|至少|以上|只列有|[><=]"
        )
    ):
        return None
    source = catalog.table("stat_date", dim, exclude=("order_cnt", "net_sales_amount"))
    orders = _field(source, prefix + "_order_cnt", scope + "订单(?:数|量)")
    net = _field(source, prefix + "_net_sales", scope + "净销售额")
    day, entity = source["stat_date"], source[dim]
    daily = Layer(
        source,
        {
            "entity_key": entity,
            "day_key": day,
            "daily_orders": f"MAX({orders})",
            "daily_net": f"MAX({net})",
        },
        group=(entity, day),
        label="按实体和统计日期消除重复展示的指标",
    )
    return _daily_totals(daily, "d.entity_key", dim, "按实体合计统计天数、订单量和净销售额")


def _subset_totals(counted: str, selected: str, value: str) -> dict[str, str]:
    """总数以原始范围为准，仅对入选子集计数、加总。"""
    return {
        "total_count": f"COUNT({counted})",
        "selected_count": f"SUM({conditional(selected)})",
        "selected_value": f"SUM({conditional(selected, value)})",
    }


def _relative_days(plan: QueryPlan, catalog: Catalog) -> Layer | None:
    dim = _report_key(plan)
    if not dim:
        return None
    scope = "城市" if dim == "city_code" else "(?:类目|品类)"
    if plan.has(
        r"商品|用户|买家|全站|全平台|自然日|日历|补齐|加权|移动|滚动|前一天|次日|上一|全部城市|所有城市|所有类目|所有品类"
        r"|按月|按年|月份|升序|降序|排名|最大|最小|只列|只看|仅看|只保留|仅保留|以上|城市名|类目名|品类名|总额均|无须"
    ):
        return
    metric = DailyComparison.parse(plan.text, scope)
    if not metric:
        return
    required = dict.fromkeys((dim, "dt", "order_cnt", metric.baseline, metric.total))
    source = catalog.table(*required, exclude=("user_id", "goods_id"))
    key, count = source[dim], source[metric.baseline]
    daily = Layer(
        source,
        {
            "entity_key": key,
            "daily_measure": count,
            "selected_measure": source[metric.total],
            "own_avg": over(f"AVG({count})", (key,)),
        },
        label="在各实体全部有日报的日期中计算日均基准",
    )
    selected = "d.daily_measure " + metric.operator + " d.own_avg"
    return Layer(
        daily,
        {dim: "d.entity_key", **_subset_totals("*", selected, "d.selected_measure")},
        alias="d",
        group=("d.entity_key",),
        label="保留全部日报天数，按日均比较结果累计入选天数和指定指标",
    )


def _order_count(plan: QueryPlan) -> Condition | None:
    """校验全部下单次数都指向同一组内条件，避免将金额、天数、人数误当单量。"""
    ir = plan.ir
    threshold = re.compile(
        rf"(?<![不未没])(?:(至少|最少|不低于|达到|满|超过|大于|多于|至多|最多|不超过|等于|恰好)(?:买过|有|下过|下了)?"
        rf"({_N})(?:单|笔(?:订单)?|张订单)|({_N})(?:单|笔(?:订单)?|张订单)(?:以上|或更多|及以上))"
    )
    matches = list(threshold.finditer(ir.text))
    if len(matches) != 1:
        return None
    relation, lower, suffix = matches[0].groups()
    op = {
        **dict.fromkeys(("超过", "大于", "多于"), ">"),
        **dict.fromkeys(("不超过", "最多", "至多"), "<="),
        "等于": "=",
        "恰好": "=",
    }.get(relation, ">=")
    parsed = Condition("group", "frequency", op, number(lower or suffix))
    bound = ir.condition("frequency", "group") or parsed
    if parsed != bound:
        return None
    # 如果末尾又说明空子集如何显示，核对这处数量与统计门槛。
    empty = re.compile(rf"(?:没人|无人|没有人)(?:买满?|下|达到)({_N})单")
    if any(number(n) != bound.value for n in empty.findall(ir.text)):
        return None
    rest = re.sub(r"(?:不扣(?:除)?|不考虑|不减|无需扣(?:除)?)退款(?:金额)?", "", ir.text)
    rest = re.sub(_ZERO, "", empty.sub("", threshold.sub("", rest)))
    if re.search(
        rf"[0-9]|退款|至少|超过|不足|大于|少于|低于|高于|小于|不满|最多|仅限|只看|只算|等于|不计"
        rf"|未达|恰好|正好|不(?:是|足)|未满|不算|不含|除了|{_N}(?:单|笔|张)|不及|少算|大单|跳过",
        rest,
    ):
        return None
    return bound


def _period_buyers(plan: QueryPlan, catalog: Catalog) -> Layer | None:
    """买家资格只限于条件聚合，不得缩小周期内全部买家的分母。"""
    has = plan.has
    if not (
        has(_BUYER_COUNT)
        and has("去重|不同买家|不同用户|全部买家|总人数|买家总数")
        and has(r"(?:实付|支付|付款)(?:金额)?(?:总额|合计|总和|之和)|总(?:实付|支付|付款)")
        and not has(
            r"同日只|同天只|不同日|不同天|分天|跨日|下单日数|天数|平均|人均|性别|城市|类目|商品|首次|首单"
            r"|升序|降序|退后|仅列|只列|订单总数|金额大于|只有|月均|不分月"
        )
    ):
        return None
    # 末项须指向达标买家。若金额另指全组或只取复购后的部分，不能沿用同一子集。
    if not has(
        r"(?:这些|这批|这类|他们|符合|达标|多单|复购|上述)[^,。;、]{0,12}(?:实付|支付|付款)"
    ):
        return None
    if has(
        r"(?:所有|全部|全体)(?:订单|买家|用户|客户)的?(?:实付|支付|付款)|复购后|第二单|后续"
        r"|用户ID|订单号|分组后只|少于|多余|只留|正额|为正|都必须|连续|每人一行|每户"
    ):
        return None
    month = "month" in plan.ir.operations and has("年月|yyyy-mm")
    day = has("按天|每天|按日(?:汇总|统计|分组)|逐日|每日|归日|按自然日")
    date_field = has(r"订单日期|下单日期|dt|分区日期")
    time_field = has("创建时间|下单时间")
    if month == day or date_field == time_field or not (bound := _order_count(plan)):
        return None
    date = "dt" if date_field else "create_time"
    orders = orders_source(catalog, date, "pay_amount")
    key = _month(orders[date]) if month else f"SUBSTR({orders[date]}, 1, 10)"
    per_buyer = Layer(
        orders,
        {
            "period_key": key,
            "buyer_key": orders["user_id"],
            "n_orders": "COUNT(*)",
            "paid": f"SUM({orders['pay_amount']})",
        },
        group=(key, orders["user_id"]),
        label="按月汇总每位买家的单量与支付额" if month else "按自然日汇总每位买家的单量与支付额",
    )
    eligible = f"x.n_orders {bound.op} {bound.value}"
    return Layer(
        per_buyer,
        {
            "period_key": "x.period_key",
            "buyers": "COUNT(*)",
            "qualified_buyers": f"SUM({conditional(eligible)})",
            "qualified_pay": f"SUM({conditional(eligible, 'x.paid')})",
        },
        alias="x",
        group=("x.period_key",),
        label=f"保留全部买家，单独统计下单次数 {bound.op} {bound.value} 的人数和支付额",
    )


def _bands(text: str) -> tuple[Decimal, ...]:
    """只接受覆盖全域的左闭右开区间和从一开始的连续数字档号。"""
    upper = rf"(?:不足|小于|低于|不到|未满)({_AMOUNT})元?"
    lower = rf"(?:至少|达到|不低于|大于等于)({_AMOUNT})元?"
    start = rf"(?:至少|从|满)?({_AMOUNT})元?(?:到|至|且)"
    edges = re.compile(
        rf"(?<![不未没负.0-9-])(?:(?:{start})?{upper}|{lower})"
        rf"的?(?:记|算|划|归|分|定|标)(?:作|入|为|在|成)?第?({_N})档"
    )
    cutoffs = []
    matches = list(edges.finditer(text))
    if not 2 <= len(matches) <= 10:
        return ()
    rest = edges.sub("", text)
    if re.search(
        r"[0-9元]|不足|超过|至少|至多|大于|小于|以上|以下|负值|高于|低于|等于|只取|只看|限定|省份|性别|年龄|文本|字符串|[<>≤≥]|为正|只列第|只列前|为空|缺失|补零|也列",
        rest,
    ):
        return ()
    for index, match in enumerate(matches, 1):
        lo, hi, final, label = match.groups()
        if number(label) != index:
            return ()
        if final:
            return (
                tuple(cutoffs)
                if index == len(matches) and cutoffs and cutoffs[-1] == Decimal(final)
                else ()
            )
        if cutoffs:
            if lo is None or Decimal(lo) != cutoffs[-1] or Decimal(hi) <= cutoffs[-1]:
                return ()
        elif lo is not None:
            return ()
        cutoffs.append(Decimal(hi))
    return ()


def _value_bands(plan: QueryPlan, catalog: Catalog) -> Layer | None:
    has = plan.has
    if not (
        has("购买汇总|购买统计|买家汇总")
        and has(_BUYER_COUNT)
        and has("不同城市|去重城市|城市去重|城市种数")
        and has("各档|每档|分档|档位")
        and not has(
            "订单数|订单量|订单金额|每单|分城市|按城市|城市名|城市编码|补齐|空档|退款|升序|降序|金额合计|总计|最大|最小"
            "|按月|每日|每天|日期|分区|每人一行|每档只保留|非空城市|城市代码|空城市|不去重|分别按|缺省|不重复的买家ID"
        )
    ):
        return None
    # 划分档位和按买家求均值分别绑定度量，不因两者单位相同而共用字段。
    measures = {
        "total_net_amount": r"累计(?:净额|净销售额|净支付额)",
        "total_pay_amount": r"累计(?:支付|实付|付款)(?:额|金额)",
    }
    tier_fields = [
        key
        for key, term in measures.items()
        if has(rf"{term}(?:[,:的]?)(?:不足|小于|低于|不到|未满)")
    ]
    avg_fields = [
        key
        for key, term in measures.items()
        if has(rf"(?:人均|平均){term}|{term}(?:的)?(?:平均值|均值)")
    ]
    if len(tier_fields) != 1 or len(avg_fields) != 1 or not (cuts := _bands(plan.text)):
        return None
    table = catalog.table(*dict.fromkeys(("user_id", "city_code", tier_fields[0], avg_fields[0])))
    rules = " ".join(
        f"WHEN {table[tier_fields[0]]} < {cut} THEN {i}" for i, cut in enumerate(cuts, 1)
    )
    classified = Layer(
        table,
        {
            "tier_no": f"CASE {rules} ELSE {len(cuts) + 1} END",
            "city_key": table["city_code"],
            "amount": table[avg_fields[0]],
        },
        label="按指定的连续金额区间生成数字档位",
    )
    return Layer(
        classified,
        {
            "tier_no": "s.tier_no",
            "buyers": "COUNT(*)",
            "cities": "COUNT(DISTINCT s.city_key)",
            "mean_amount": "AVG(s.amount)",
        },
        alias="s",
        group=("s.tier_no",),
        label="分档统计买家人数、不同城市数及指定累计指标的人均值",
    )


def _daily_rank(plan: QueryPlan, catalog: Catalog) -> Layer | None:
    has = plan.has
    if not (
        has("每天|每日|当日|当天|同一天|按天|按日期|逐日")
        and has("同档|同一档|不跳号|不同金额|密集排名")
        and has("档位|名次|排名|档号")
        and has("日期|dt")
        and not has(
            "均值|平均|累计|合计|按月|按年|省|并列只|只保留一|只取一|同分按|同额按|不算并列|不要并列|不显示|不列|不输出|按编号|大于|不满|升序|降序|为正|仅取|订单明细|日均|去重"
        )
    ):
        return None
    # 将名次限制与参与排名的组资格分开。解释档号的数值不属于任一门槛。
    top = re.compile(rf"(?:前|头|最高的?|最低的?)({_N})(?:档|名(?!次))")
    dimension = "城市" if has("城市") else "(?:类目|品类)"
    size = re.compile(rf"(?:至少|最少|满)(?:有)?({_N})(?:座|个|种)?(?:不同的?)?{dimension}")
    excluded = re.compile(
        rf"(?:只有|仅有)({_N})(?:座|个|种)?{dimension}(?:上报|出日报|有记录)的?(?:日期|当天|日子)(?:不排(?:名)?|不参与排名)"
    )
    limits = top.findall(plan.text)
    minima = size.findall(plan.text)
    skipped = excluded.findall(plan.text)
    if len(limits) != 1 or len(minima) + len(skipped) > 1:
        return None
    rank = plan.ir.condition("rank", "window")
    top_k = rank.value if rank else number(limits[0])
    if rank and (rank.op != "<=" or top_k != number(limits[0])):
        return None
    tail = excluded.sub("", size.sub("", top.sub("", plan.text)))
    # 并列的下一档只能紧接前一档。若按人数跳号，不应选用 DENSE_RANK。
    adjacent = re.compile(
        rf"第({_N})名(?:有好几个|有多人|并列|有多个)?时?[,]?下一个不同(?:金额|数值)(?:还|仍)?是第({_N})名"
    )
    if any(number(a) + 1 != number(b) for a, b in adjacent.findall(tail)):
        return None
    tail = adjacent.sub("", tail)
    tail = re.sub(r"(?:名次|档位)编号[(]?从[一1]起[)]?", "", tail)
    ordinal = re.compile(
        rf"(?:最[高低]档|第({_N})(?:个不同(?:金额|数值)|档))(?:编号|标为|记为)({_N})"
    )
    if any(number(pos or "1") != number(label) for pos, label in ordinal.findall(tail)):
        return None
    tail = ordinal.sub("", tail)
    if re.search(
        r"\d|至少|最多|超过|不超过|达到|少于|低于|高于|不足|小于|未满|多于|不计|忽略|倒数|大于"
        r"|最少|至多|不满|不符合|只比较[^,。;]*(?:订单|买家)|跳号|从后|改按|前几|后几"
        rf"|不排|不参与|不排名|第{_N}名|从{_N}起|只有|仅有|后{_N}(?:名|档)|名次差|最后|只保留第|不够|补足|补齐|反向|总额|只算|不允许|禁止|无需|不列|跳过",
        tail.replace("不跳号", ""),
    ):
        return None
    text = size.sub("", plan.text)
    low = bool(re.search("最低|由低到高|从小到大", text))
    if (low and has("最高|最大|从高到低")) or not (
        series := daily_series(plan, catalog, ranking=True)
    ):
        return None
    day = series.source["dt"]
    order = series.value + (" ASC" if low else " DESC")
    cols = {
        "report_day": day,
        "entity_key": series.key,
        "metric": series.value,
        "tier_no": over("DENSE_RANK()", (day,), (order,)),
    }
    filters = [f"r.tier_no <= {top_k}"]
    projection = {key: f"r.{key}" for key in cols}
    if minima or skipped:
        cols["day_size"] = over("COUNT(*)", (day,))
        filters.append(
            f"r.day_size >= {number(minima[0])}"
            if minima
            else f"r.day_size <> {number(skipped[0])}"
        )
    ranked = Layer(
        series.source,
        cols,
        label="在同日全部日报内按"
        + series.label
        + "密集排名"
        + ("，同时核对参与规模" if minima or skipped else ""),
    )
    return Layer(
        ranked,
        projection,
        alias="r",
        where=tuple(filters),
        label=f"在外层检查{'日期资格和' if minima or skipped else ''}前{top_k}档限制",
    )


def _first_purchase(plan: QueryPlan, catalog: Catalog) -> Layer | None:
    has = plan.has
    if not (
        has(ID_FIRST)
        and has("创建时间|下单时间")
        and has(r"(?:首单|第一单|第一笔订单|首次下单).{0,8}(?:类目|品类)")
        and has(_BUYER_COUNT)
        and has(r"(?:首单|第一单|第一笔订单)的?(?:支付|实付|付款)")
        and has(r"(?:后续|其余|剩余|其他|之后)(?:所有)?(?:订单|各单)?的?(?:支付|实付|付款)")
        and has("合计|总和|累计|总额|之和")
        and has("不限类目|不限品类|不限商品|所有类目|跨类目|不分品类|不限制类目|不限原类目")
        and not has(
            "降序|倒序|最近|最晚|最大|最高|第二单|按月|同日|当天|仅限|至少|支付金额大于|小于|超过|商品ID|用户ID|平均|人均|天数|退款流水|类目名|订单数|城市|成功|只看|正数|为正"
            "|末单|最后一单|订单号较大|订单号大的|严格晚于|严格之后|之后的日期|同一天|同类目|仅限首单类目|商品名称|同一类目|只保留后续|不含|不计|跨日|分日期|没有首单也|不算首单|无后续不"
        )
    ):
        return None
    if re.search(r"退款|[0-9]", re.sub(_ZERO + r"|(?:不扣(?:除)?|不考虑|不减)退款", "", plan.text)):
        return None
    orders = orders_source(catalog, "goods_id", "pay_amount", "create_time")
    goods = goods_source(catalog, orders)
    owner, paid = orders["user_id"], orders["pay_amount"]
    ranked = Layer(
        orders,
        {
            "item_key": orders["goods_id"],
            "paid": paid,
            "purchase_no": over(
                "ROW_NUMBER()", (owner,), (orders["create_time"], orders["order_id"])
            ),
            "all_paid": over(f"SUM({paid})", (owner,)),
        },
        label="按创建时间和订单号选首单，全期支付额包含买家的所有品类",
    )
    category = f"g.{goods['category_id']}"
    return Layer(
        ranked,
        {
            "category_key": category,
            "buyers": "COUNT(*)",
            "first_paid": "SUM(x.paid)",
            "later_paid": "SUM(x.all_paid-x.paid)",
        },
        alias="x",
        joins=(Join(goods, "g", f"x.item_key = g.{goods['goods_id']}"),),
        where=("x.purchase_no=1",),
        group=(category,),
        label="按首单商品归类，分别合计首单和首单以外的支付额",
    )


def _refund_classes(plan: QueryPlan, catalog: Catalog) -> Layer | None:
    has = plan.has
    empty = r"(?:找不到|没有)(?:符合要求|符合条件|达标)的订单"
    zero = _ZERO + r"|(?:数量|项)(?:都|全)?(?:是|为)[零0]"
    if not (
        has("退款流水|退款记录|退款明细")
        and has("订单总数|订单数量|总订单数|订单数合计|全部订单数|正(?:支付|实付)订单数")
        and has("部分退款|部分退回|部分退单|未退完")
        and has("全额退款|全部退回|全额退单|正好退完|全退")
        and has("多次|多笔|几笔|同一单|同一订单|按订单|一张订单(?:的)?(?:所有|全部)退款")
        and has("合计|汇总|总和|加总|累计|合并|加起来")
        and has("没(?:有)?订单|无订单|没(?:有)?下单|零订单|" + empty)
        and has("保留|也列|也要|也显示|也返回|也给我列")
        and has(zero)
        and has("正好|等于|恰好|相等|一致")
        and not has(
            "订单号|商品ID|商品名|类目名|平均|总金额|金额合计|买家|人数|退款单数|未退款|只算有|退款时间|按月|日期|退完以上|大于等于|退超|超额|不含|不计|不保留|退完也算|降序|升序"
            "|没有退款的订单|未退过|退多|初次|首次|第一笔|最后|仅看|无订单.*(?:不列|不保留)|只列有|只保留|城市|实际到账|按商品ID|正好一笔|退款笔数|不等于|至多"
        )
    ):
        return None
    positive = r"(?:支付|付款|实付)(?:金额|额)?(?:大于[零0]|为正|>[零0]|高于[零0])"
    if len(re.findall(positive, plan.text)) != 1 or re.search(
        r"\d|超过|不少于|达到|至少|不低于|不大于|不高于|不超过",
        re.sub(rf"{zero}|{positive}|(?:大于|高于)[零0]但(?:没|未)退完", "", plan.text),
    ):
        return None
    orders = orders_source(catalog, "goods_id", "pay_amount")
    goods = goods_source(catalog, orders)
    refunds = refund_totals(catalog, orders)
    key, paid, category = (
        f"o.{orders['order_id']}",
        f"o.{orders['pay_amount']}",
        f"g.{goods['category_id']}",
    )
    partial = conditional(f"r.returned_amount > 0 AND r.returned_amount < {paid}")
    full = conditional(f"r.returned_amount = {paid}")
    return Layer(
        goods,
        {
            "category_key": category,
            "orders_total": f"COUNT({key})",
            "partial_count": f"SUM({partial})",
            "full_count": f"SUM({full})",
        },
        alias="g",
        joins=(
            Join(
                orders,
                "o",
                f"o.{orders['goods_id']} = g.{goods['goods_id']} AND {paid} > 0",
                left=True,
            ),
            Join(refunds, "r", f"r.purchase_key = {key}", left=True),
        ),
        group=(category,),
        label="以全部商品类目为范围，逐笔正额订单比较已退总额和支付额",
    )


_SKU = r"商品(?:ID|编号)"
_PEOPLE = rf"(?:{_BUYER_COUNT}|人数)量?"
_UNIQUE = r"(?:去重(?:后)?|不同|不重复)的?"
_ORIGIN = r"(?:用户|买家|客户|顾客|会员)(?:档案|资料|信息|表)?(?:中|里)?的?(?:所属)?(?:注册|所在|归属)?城市"


def _regional_directions(plan: QueryPlan, area: str) -> tuple[bool, bool] | None:
    """仅在归属地、已售范围、输出和去重口径明确时，返回人数和商品编号各自是否倒序。"""
    if plan.keep_empty or plan.numeric_filters or len(re.findall(_ORIGIN, plan.text)) != 1:
        return None
    code = area + "(?:编码|代码)"
    separation = r"(?:、|,|和|及|与)"
    outputs = (
        rf"{code}{separation}{_SKU}{separation}商品名(?:称)?{separation}(?:{_UNIQUE})?{_PEOPLE}"
    )
    if not (
        plan.has(rf"(?:每个?|各个?|逐|按){area}")
        and len(re.findall(outputs, plan.text, re.I)) == 1
        and plan.has(rf"{_UNIQUE}{_PEOPLE}")
    ):
        return None

    # 分别绑定排名指标和并列决胜字段，不能用全句的“最大”推断两种方向。
    metric = rf"{_PEOPLE}(最多|最大|最高|最少|最小|最低|降序|升序)"
    direction = r"([最较更][大小]|升序|降序|正序)"
    tie = (
        r"(?:并列|同分|同数|相同|一样|一致)(?:时|则|就|优先|按|取|选择?|挑|看|,)*"
        rf"(?:{_SKU}{direction}|{direction}的?{_SKU})"
    )
    ranks = re.findall(metric, plan.text)
    ties = re.findall(tie, plan.text, re.I)
    if len(ranks) != 1 or len(ties) != 1:
        return None
    if ranks[0] in ("升序", "降序") and not plan.has("第?一[个款件名]"):
        return None
    descending = ranks[0] in ("最多", "最大", "最高", "降序")
    higher_id = (ties[0][0] or ties[0][1]) in ("最大", "较大", "更大", "降序")
    sales = r"(?:有订单|有下单记录|有人下单|卖出过|有订单记录)的?"
    sold_items = sales + "商品"
    active = rf"(?:无|没有)(?:订单|下单记录)的?{area}(?:不列出|不显示|不展示|不返回)"
    if not plan.has(sold_items) and (not descending or not plan.has(rf"{sales}{area}|{active}")):
        return None

    # 已解释的条件逐一消去，其他筛选、输出、角色、并列保留及空值策略均交回模型。
    text = re.sub(rf"{code}为?(?:空|NULL)的?也?(?:保留|列出|显示)", "", plan.text, flags=re.I)
    text = re.sub(
        rf"{active}|{sales}(?={area}|商品)|{tie}|{metric}|{outputs}|{_ORIGIN}", "", text, flags=re.I
    )
    text = re.sub(
        rf"{_UNIQUE}|{_PEOPLE}|{area}|商品|每个?|各个?|逐|按|以|根据|依据|对应|划分|认定|确定|所属|归属|分组"
        r"|只|仅|列出?|展示|显示|选出?|挑出?|比较|查询|统计|看|输出|返回|给出?|要|找出?|取|保留"
        r"|是哪款|第?一[件款个名]|哪款|[的时若如遇在中内,。?、;:]",
        "",
        text,
    )
    return None if text else (descending, higher_id)


def _regional_item_rank(plan: QueryPlan, catalog: Catalog) -> Layer | None:
    province = plan.has("省")
    directions = _regional_directions(plan, "省份?" if province else "城市")
    if not directions:
        return None
    descending, higher_id = directions
    orders = orders_source(catalog, "goods_id")
    users = _profiles(catalog)
    goods = catalog.table("goods_id", "goods_name", exclude=("order_id", "user_id"), layer="ods")
    shared_key(orders, users, "user_id")
    shared_key(orders, goods, "goods_id")
    joins = [Join(users, "u", f"u.{users['user_id']} = o.{orders['user_id']}")]
    region = f"u.{users['city_code']}"
    if province:
        cities = catalog.table(
            "city_code", "province_code", exclude=("user_id", "goods_id"), layer="ods"
        )
        shared_key(users, cities, "city_code")
        joins.append(Join(cities, "c", f"c.{cities['city_code']} = {region}"))
        region = f"c.{cities['province_code']}"

    # 保持原编码分组和分区，NULL 与空串是两个不同的分组，不用等值回连地区。
    sku = f"o.{orders['goods_id']}"
    counted = Layer(
        orders,
        {"area_key": region, "item_key": sku, "buyers": f"COUNT(DISTINCT o.{orders['user_id']})"},
        alias="o",
        joins=tuple(joins),
        group=(region, sku),
        label="按买家所在地区和已售商品去重统计下单用户",
    )
    priority = (
        "s.buyers DESC" if descending else "s.buyers ASC",
        "s.item_key DESC" if higher_id else "s.item_key ASC",
    )
    ranked = Layer(
        counted,
        {
            "area_key": "s.area_key",
            "item_key": "s.item_key",
            "buyers": "s.buyers",
            "position_no": over("ROW_NUMBER()", ("s.area_key",), priority),
        },
        alias="s",
        label=f"每个地区取买家数最{'多' if descending else '少'}、并列时编号较{'大' if higher_id else '小'}的商品",
    )
    return Layer(
        ranked,
        {
            "province_code" if province else "city_code": "r.area_key",
            "goods_id": "r.item_key",
            "goods_name": f"g.{goods['goods_name']}",
            "buyers": "r.buyers",
        },
        alias="r",
        joins=(Join(goods, "g", f"g.{goods['goods_id']} = r.item_key"),),
        where=("r.position_no = 1",),
        label="按入选商品编号取名称",
    )


def ordered_metrics(plan: QueryPlan, catalog: Catalog) -> Layer | None:
    """先绑定明细来源和分组语义，再选择可重复的时间算子。"""
    if plan.has(_RAW_REJECT) or plan.has(
        "实际支付|含税|升序排列|降序排列|补齐|累计|只算正|下单金额"
    ):
        return
    if plan.ratio:
        timing = RefundTiming.parse(plan.text)
        if not timing:
            return
        category = timing.dimension == "category_id"
        if category != plan.has(ITEM_SOURCE):
            return
        fields = ["create_time" if timing.use_time else "dt"]
        if category or timing.dimension == "goods_id":
            fields.append("goods_id")
        orders = orders_source(catalog, *fields)
        refunds = catalog.table(
            "refund_id", "order_id", "refund_time" if timing.use_time else "dt", layer="ods"
        )
        shared_key(orders, refunds, "order_id")
        items = goods_source(catalog, orders) if category else None
        return timing.build(orders, refunds, items)
    if pair := OrderDifference.parse(plan.text):
        raw = orders_source(catalog, "create_time", "pay_amount")
        return pair.build(raw)


_PURCHASE_DAY = r"(?:下单日|订单日|销售日)(?:期)?"
_BUYER_ID = r"(?:用户|买家|会员|顾客|客户)(?:ID|编号)"


def _initial_days(plan: QueryPlan, catalog: Catalog) -> Layer | None:
    """按有下单记录的自然日编号，前 N 天必须与准入门槛和末日序号一致。"""
    has = plan.has
    item = has(_SKU)
    if item == has(_BUYER_ID) or not (
        has(rf"{_PURCHASE_DAY}dt|dt(?:统计|作为|归日)|(?:按|依据|根据)dt")
        and has(rf"(?:第[一1]个?|首个?|最早的?){_PURCHASE_DAY}")
        and has(_PAYMENT_AMOUNT)
        and has(_TOTAL)
        and not has(
            r"日历|连续|相邻|类目|城市|省份|名称|姓名|商品名|创建时间|下单时间|按月|平均|分别"
            r"|订单数|订单量|笔数|最多|最高|最低|升序|降序|第一笔|首单|每人|只有一|单独|首日金额|只看|仅看|同一天只|单位|支付成功"
        )
    ):
        return None
    # 对“至少 N 天”与“N 个或更多销售日”作同一解释。计算范围的天数、
    # 展示的末日序号和准入天数必须一致；否则可能少计后续日期或误纳实体。
    minimum = rf"(?:只保留|仅保留)?(?:至少|不低于|最少)有?({_N})个?不同的?{_PURCHASE_DAY}"
    postfix = rf"(?:只保留|仅保留)?有?({_N})个?(?:或更多|及以上)(?:不同的?)?{_PURCHASE_DAY}"
    first = rf"(?:最早|最初)的?({_N})个?不同的?{_PURCHASE_DAY}"
    ordinal = rf"第({_N})个?(?:不同的?)?{_PURCHASE_DAY}"
    amount = rf"(?:这|前|最早的?)({_N})个?(?:天|日期|{_PURCHASE_DAY})(?:内|的)?(?:所有|全部)?(?:订单的?)?{_PAYMENT_AMOUNT}"
    minima = re.findall(minimum, plan.text) + re.findall(postfix, plan.text)
    days = [number(d) for d in re.findall(ordinal, plan.text) if number(d) != 1]
    span = re.findall(amount, plan.text)
    sizes = [number(m) for m in (*minima, *span, *re.findall(first, plan.text))]
    if len(minima) != 1 or len(days) != 1 or len(span) != 1 or set(sizes) != {days[0]}:
        return
    tail = re.sub(rf"{minimum}|{postfix}|{first}|{ordinal}|{amount}|{_GROSS}", "", plan.text)
    if re.search(
        r"退款|\d|至少|只能|或更|超过|不含|以上|以下|高于|低于|大于|小于|为正|每笔|限制|至多|最少|首笔|末笔|不扣除|只保留|仅保留|[><=]",
        tail,
    ):
        return
    n = days[0]
    dim = "goods_id" if item else "user_id"
    fields = ("pay_amount", "dt", "goods_id") if item else ("pay_amount", "dt")
    raw = orders_source(catalog, *fields)
    key, day = raw[dim], raw["dt"]
    daily = Layer(
        raw,
        {"entity_key": key, "sale_day": day, "day_paid": f"SUM({raw['pay_amount']})"},
        group=(key, day),
        label="按实体和下单日合并当日全部订单支付额",
    )
    return RankedRange("entity_key", n, ("d.sale_day",)).aggregate(
        daily,
        {
            dim: "s.entity_key",
            "first_day": "MIN(s.sale_day)",
            "last_day": "MAX(s.sale_day)",
            "period_paid": "SUM(s.day_paid)",
        },
        f"仅保留有至少{n}个下单日的实体，统计最初{n}天的起止日期与支付总额",
    )


def _price_groups(plan: QueryPlan, catalog: Catalog) -> Layer | None:
    """按两种单价关系分别统计笔数，限定两类订单兼有的买家。"""
    has = plan.has
    if not (
        has(_BUYER_ID)
        and has(_PAYMENT_AMOUNT)
        and has("每张订单|每笔订单|逐单|按订单")
        and has("既.+又|同时(?:有|买|存在)")
        and has("标价|原价|商品单价")
        and not has(
            r"不低于|不高于|不等于|高于等于|低于等于|介于|至少|最多|以上|以下|超过|达到|不超过|正数|为正"
            r"|同一商品|不同商品|每个商品|同一款|商品ID|商品名|品类|类目|城市|用户表|用户档案"
            r"|只看|只列有|总额|总订单|订单总数|平均|排序|升序|降序|日期|时间|去重|成功|任意|或者|[><=]"
        )
    ):
        return None
    price = r"(?:标价|原价|商品单价)"
    ops = {
        "按照": "=",
        "按": "=",
        "等于": "=",
        "等同于": "=",
        "低于": "<",
        "少于": "<",
        "小于": "<",
        "高于": ">",
        "大于": ">",
    }
    relations = rf"({'|'.join(ops)}){price}"
    output = rf"{relations}(?:的?价格)?(?:买入|购买|下单)?的?订单(?:数|量|笔数)"
    conditions = [ops[k] for k in re.findall(relations, plan.text)]
    columns = [ops[k] for k in re.findall(output, plan.text)]
    if len(columns) != 2 or len(set(columns)) != 2 or sorted(conditions) != sorted(columns * 2):
        return None
    if re.search(
        rf"退款|\d|{_N}(?:张|笔|单)|(?:不|没|无)(?:买|按|等|低|高)|只要|限于|有一个|仅有|任一|不同时|不曾|只保留|仅保留",
        re.sub(_GROSS, "", plan.text),
    ):
        return None
    raw = orders_source(catalog, "pay_amount", "goods_id")
    goods = catalog.table("goods_id", exclude=("order_id", "user_id"), layer="ods")
    shared_key(raw, goods, "goods_id")
    unit = _field(goods, "price", "商品单价|商品标价|标价")
    priced = Layer(
        raw,
        {"buyer": f"o.{raw['user_id']}", "paid": f"o.{raw['pay_amount']}", "listed": f"g.{unit}"},
        alias="o",
        joins=(Join(goods, "g", f"g.{goods['goods_id']} = o.{raw['goods_id']}"),),
        label="按商品编号给每张订单匹配对应标价",
    )
    names = {"=": "at_price", "<": "below_price", ">": "above_price"}
    counts = {names[op]: "SUM(" + conditional(f"p.paid {op} p.listed") + ")" for op in columns}
    return Layer(
        priced,
        {"buyer_id": "p.buyer", **counts},
        alias="p",
        group=("p.buyer",),
        having=tuple(f"{expr} > 0" for expr in counts.values()),
        label="按支付金额与标价的关系分别统计订单数，只保留两类都有的买家",
    )


def _profiles(catalog: Catalog) -> Relation:
    return catalog.table(
        "user_id",
        "city_code",
        exclude=("order_id", "total_order_cnt", "total_pay_amount", "total_net_amount"),
        layer="ods",
    )


def _refund_scope(plan: QueryPlan) -> bool:
    return plan.has(_ORIGIN) or (
        plan.has("用户档案|买家档案|用户资料") and plan.has("注册城市(?:编码|代码)")
    )


def _refund_frequency(plan: QueryPlan, catalog: Catalog) -> Layer | None:
    """从注册用户出发，先把退款流水折叠为每个订单的退款次数。"""
    # 先分离城市总体、退款门槛和金额子集。一次以上即存在退款，不能缩小注册城市的范围。
    text = re.sub(r"有注册(用户|买家|会员)的(?:每个|每座|各)城市", r"每座有注册\1的城市", plan.text)
    text = re.sub(r"至少退(?:过|款)?([一1])次的?订单", "有退款的订单", text)
    text = re.sub(rf"至少退(?:过|款)?({_N})(次|笔)的?订单", r"至少\1\2退款的订单", text)
    text = re.sub(r"订单的?原(?:始)?(?=支付|付款|实付)", "订单的", text)
    explicit = re.findall(
        rf"(?:这些|上述|这批)退(?:过|款)?({_N})(?:次|笔)(?:或更多次?|及以上)的?订单", text
    )
    text = re.sub(
        rf"(?:这些|上述|这批)退(?:过|款)?{_N}(?:次|笔)(?:或更多次?|及以上)的?订单", "这批订单", text
    )

    def has(pattern):
        return re.search(pattern, text) is not None

    active_cities = r"(?:全部|所有|每个|每座)有注册(?:用户|买家|会员)的城市"
    if not (
        has(active_cities)
        and (
            re.search(_ORIGIN, re.sub(active_cities, "", text))
            or (has("用户档案|买家档案|用户资料") and has("注册城市(?:编码|代码)"))
        )
        and has("城市编码|城市代码")
        and has("退款流水|退款记录|退款明细")
        and has(r"(?:发生过?|有过?)退款的?订单(?:数|量|笔数)")
        and has(
            rf"(?:(?:这些|上述|这批)(?:多次|多笔)?(?:退款)?|(?:多次|多笔)退款)订单的?{_PAYMENT_AMOUNT}"
        )
        and has(_TOTAL)
        and has(r"(?:没有|无)退款")
        and has(_ZERO)
        and not has(
            r"只看|成功|失败|按月|日期|时间|全部城市|城市名|省份|商品|类目|部分退款|全额|退款总额|退款金额|退款额|净额|平均"
            r"|发货|收货|商家|只保留|仅保留|仅列|只列|人数|用户数|下单量|订单总数|总订单数|不含|不计|首次|最后|升序|降序|订单号|去重退款|撤销|[><=]"
        )
    ):
        return None
    threshold = (
        rf"(?:分?({_N})(?:次|笔)(?:及以上|或以上|以上|或更多)退款"
        rf"|(?:至少|不低于|不少于)(?:有|分)?({_N})(?:次|笔)退款"
        rf"|退款(?:次数|笔数)?(?:至少|不低于|不少于)({_N})(?:次|笔))的?订单(?:数|量|笔数)"
    )
    matches = re.findall(threshold, text)
    if len(matches) != 1:
        return None
    minimum = number(next(value for value in matches[0] if value))
    if (
        minimum < 2
        or any(number(n) != minimum for n in explicit)
        or (minimum > 2 and not has(r"(?:这些|上述|这批).{0,8}订单的?(?:支付|付款|实付)"))
    ):
        return None
    rest = re.sub(rf"{threshold}|{_ZERO}|{_ONCE}", "", text)
    if re.search(
        r"\d|超过|高于|低于|大于|小于|达到|至少|少于|至多|最多|不少于|以上|以下|为正|不超过|只算|不包括",
        rest,
    ):
        return None
    users = _profiles(catalog)
    raw = orders_source(catalog, "pay_amount")
    shared_key(users, raw, "user_id")
    refunds = refund_totals(catalog, raw, frequency=True)
    city = f"u.{users['city_code']}"
    return Layer(
        users,
        {
            "city_code": city,
            **_subset_totals("r.purchase_key", f"r.parts >= {minimum}", f"o.{raw['pay_amount']}"),
        },
        alias="u",
        joins=(
            Join(raw, "o", f"u.{users['user_id']} = o.{raw['user_id']}", left=True),
            Join(refunds, "r", f"o.{raw['order_id']} = r.purchase_key", left=True),
        ),
        group=(city,),
        label=f"保留所有注册用户所在城市，统计有退款和至少{minimum}笔退款的订单，按订单累计后者支付金额",
    )


def compile_layers(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    if plan.ratio or len(plan.projections) > 4:
        return None
    if plan.has(_SKU) and plan.has("商品名") and plan.has(_ORIGIN):
        layer = _regional_item_rank(plan, catalog)
        return layer.candidate("，".join(layer.stages()) + "。") if layer else None
    # “只算一次”是支付额的对象约束；“只算正额订单”是可解释的局部筛选。
    if plan.has(RAW) and _refund_scope(plan) and plan.has("退款"):
        if re.search(_EXTRAS + "|" + _RAW_REJECT, re.sub(_ONCE, "", plan.text), re.I):
            return None
        layer = _refund_frequency(plan, catalog)
        return layer.candidate("，".join(layer.stages()) + "。") if layer else None
    check = plan.text
    if plan.has(RAW) and plan.has(rf"不同的?{_PURCHASE_DAY}") and plan.has("dt"):
        check = re.sub(_GROSS, "", check)
    if plan.has(ITEM_SOURCE) and plan.has("部分退款|部分退回"):
        check = re.sub(r"只算(?=(?:支付|实付|付款)(?:金额|额)?(?:为正|大于[零0]))", "", check)
    if re.search(_EXTRAS, check, re.I):
        return None
    layer = None
    # 日报排名不得跨月合并，用户累计汇总和首单归因也不能擅自变成分期值。
    if "month" in plan.ir.operations and not plan.has(RAW):
        return None
    if plan.has("销售日报|每日销售|销售日汇总|销售日表"):
        layer = _relative_days(plan, catalog) or _daily_rank(plan, catalog)
    elif plan.has("购买汇总|购买统计|买家汇总"):
        layer = _value_bands(plan, catalog)
    elif plan.has(RAW) and not plan.has(_RAW_REJECT):
        if plan.has(ITEM_SOURCE) and plan.has("标价|原价|商品单价"):
            layer = _price_groups(plan, catalog)
        elif plan.has(rf"不同的?{_PURCHASE_DAY}") and plan.has("dt"):
            layer = _initial_days(plan, catalog)
        elif plan.has(ITEM_SOURCE) and plan.has("类目ID|品类ID|类目编号|品类编号"):
            if "month" in plan.ir.operations:
                return None
            layer = _first_purchase(plan, catalog) or _refund_classes(plan, catalog)
        else:
            layer = _period_buyers(plan, catalog)
    return layer.candidate("，".join(layer.stages()) + "。") if layer else None
