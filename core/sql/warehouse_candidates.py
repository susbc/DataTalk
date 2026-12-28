"""从业务层次、度量及时间范围构造数仓候选。

先确定范围和计算顺序，再从目录绑定字段。仅支持能确定全部度量与约束
的组合。表或列不唯一时由候选调度器撤回，生成的语句仍须通过应用校验。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..chain.query_plan import QueryPlan
from .candidate_plan import Candidate, Catalog, Relation
from .relational import number as _number
from .warehouse_metrics import grouped_measures
from .warehouse_composition import POSITIVE_ONLY, compose
from .warehouse_scopes import PERCENT_RATE
from .warehouse_layers import (
    PAYMENT as _PAYMENT,
    RAW as _RAW,
    ITEM_SOURCE as _ITEM_SOURCE,
    ID_FIRST as _ID_FIRST,
    compile_layers,
    ordered_metrics,
    daily_series,
    dashboard_by_entity,
    goods_source,
    orders_source as _orders,
    refunds_source as _refunds,
    refund_totals,
    shared_key as _shared_key,
    site_months,
)

_BUYER = r"用户|买家|客户|会员|购买者"
_TOTAL = r"总额|合计|总和|之和|加总|累计|累加"
_KEY = r"订单(?:ID|号)"
_REGISTRATIONS = r"注册人数|注册用户数|注册总人数"
_CURRENT = r"当期|本期|当前期|这一期"
_COUNT = r"[1-9]\d{0,4}|[一二两三四五六七八九十]"
_AMOUNT = r"\d{1,10}(?:[.]\d{1,4})?"
_UNSUPPORTED = (
    r"已有SQL|改为|而非|而不是|跨库|租户|权限|快照|拉链|明细宽表|分区对齐"
    r"|订单状态|退款状态|支付状态|退款成功|成功退款|已支付|支付成功|未支付|取消订单"
    r"|按[年周]|本[年月周]|上[年月周]|过去|截止|截至|[0-9]+(?:年|月|天|日内)"
    r"|\d{4}[-/]\d|百分|[%％]|舍入|截断|保留.{0,3}位|另外|额外|还要|再加一列|再列|不含并列"
    r"|只看当天|只计当天|只限当天|[本当]季度|指定|合计.{0,2}为负"
    r"|负数|不(?:是|含|保留)并列|只显示前|只看前|另列|再返回|同时展示|另加|多加|排除未"
    r"|不必用|并非|(?:不用|不需要|不要)(?:给|列|输出|显示|返回)|跟上文|忽略上文"
    r"|排除(?:某|部分|退款)|不(?:用|从|按|使用|包括)(?:原始|退款|用户|商品|类目|订单)"
)


def _candidate(sql: str, columns: int, *stages: str) -> Candidate:
    return Candidate(" ".join(sql.split()), "，".join(stages) + "。", columns, stages=stages)


def _buyers(text: str) -> int:
    """匹配买家人数的下限，不能把订单笔数、天数作人数。"""
    values = set()
    who = r"(?:不同的?|去重的?)?(?:买家|用户|客户|会员)"
    for pattern in (
        rf"(?:至少|最少|不低于|大于等于|>=)(?:有|达到)?({_COUNT})(?:位|名|个)?{who}",
        rf"({_COUNT})(?:位|名|个)(?:或更多|以上){who}",
        rf"{who}(?:人?数|人数)(?:至少|最少|不低于|大于等于|>=)({_COUNT})",
    ):
        for v in re.findall(pattern, text):
            values.add(_number(v))
    return values.pop() if len(values) == 1 else 0


def _refund_by_order(catalog: Catalog, orders: Relation) -> str:
    totals = refund_totals(catalog, orders)
    return f"LEFT JOIN ({totals.sql()}) r ON o.{orders['order_id']} = r.purchase_key"


def _grouped_buyers(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    low = _buyers(plan.text)
    has = plan.has
    if not low or not has("城市(?:编码|代码)") or has("省|性别|分日期|排序|降序|升序|不去重"):
        return None
    if (
        has("购买汇总|购买统计")
        and has("人(?:数|头)|买家数|用户数")
        and has("每单|单均")
        and has("净额|净销售")
        and has(r"累计(?:下单|订单)(?:笔)?数")
        and plan.ratio
        and not has("平均值的平均|每人|人均|年龄|退款|累计支付|下单时间")
    ):
        summary = catalog.table("city_code", "user_id", "total_order_cnt", "total_net_amount")
        city, count, value = (
            summary[k] for k in ("city_code", "total_order_cnt", "total_net_amount")
        )
        return _candidate(
            f"""SELECT {city}, COUNT(*) AS buyers, SUM({count}) AS purchases,
                     1.0 * SUM({value}) / NULLIF(SUM({count}), 0) AS average_net
                FROM {summary}
                GROUP BY {city} HAVING COUNT(*) >= {low}""",
            4,
            "按城市核对购买汇总的买家人数",
            "城市累计净额除以累计订单量",
        )
    if (
        has(_RAW)
        and has("商品(?:ID|编号)")
        and has("商品(?:名|资料|信息)|款式名称")
        and has("名称|商品名")
        and has("注册城市|用户档案")
        and has("创建时间|下单时间")
        and has("去重|不同")
        and not has("类目|金额|退款|日期|城市名|用户名|订单量|订单数")
    ):
        first, last = has("最早|第一笔|首次"), has("最晚|最后一笔|末次")
        if first == last:
            return None
        orders = _orders(catalog, "goods_id", "create_time")
        users = catalog.table("user_id", "city_code", "register_time", layer="ods")
        items = catalog.table("goods_id", "goods_name", exclude=("user_id",), layer="ods")
        _shared_key(orders, users, "user_id")
        _shared_key(orders, items, "goods_id")
        grain = f"i.{items['goods_id']}, i.{items['goods_name']}, u.{users['city_code']}"
        count = f"COUNT(DISTINCT o.{orders['user_id']})"
        return _candidate(
            f"""SELECT {grain}, {count} AS buyers,
                   {"MIN" if first else "MAX"}(o.{orders["create_time"]}) AS purchased_at
                FROM {orders} o
                JOIN {users} u ON o.{orders["user_id"]}=u.{users["user_id"]}
                JOIN {items} i ON o.{orders["goods_id"]}=i.{items["goods_id"]}
                GROUP BY {grain} HAVING {count} >= {low}""",
            5,
            "由商品资料取名称及用户档案取注册城市",
            "逐商品和城市核对不同买家人数",
        )
    return None


def _net_per_buyer(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    has = plan.has
    if not (
        has(_RAW)
        and has("按买家注册城市|注册城市|注册地|档案.{0,5}城市")
        and has("人均净|平均每(?:人|位买家)")
        and has("下单人数|买家数|用户数|买家人数")
        and has("净(?:消费|销售)?(?:总额|合计|总和)")
        and has(r"所有退款|全部退款|每笔退款|多笔退|几次退")
        and has(_PAYMENT)
        and not has(
            "商品|类目|日期|订单数|省名|省份名|城市名|仅退款|净额为正|不计入|排除|剔除|排序|降序|升序"
        )
    ):
        return None
    province = has("省份?(?:编码|代码)")
    if province == has("城市(?:编码|代码)"):
        return None
    orders = _orders(catalog, "pay_amount")
    users = catalog.table("user_id", "city_code", "register_time", layer="ods")
    _shared_key(orders, users, "user_id")
    location = f"u.{users['city_code']}"
    region = ""
    if province:
        cities = catalog.table("province_code", "city_code", exclude=("pay_amount",), layer="ods")
        _shared_key(users, cities, "city_code")
        region = f"JOIN {cities} c ON {location}=c.{cities['city_code']}"
        location = f"c.{cities['province_code']}"
    group = f"""
        SELECT {location} AS region_code, COUNT(DISTINCT o.{orders["user_id"]}) AS buyers,
               SUM(o.{orders["pay_amount"]} - COALESCE(r.returned_amount, 0)) AS net_paid
          FROM {orders} o
          JOIN {users} u ON u.{users["user_id"]}=o.{orders["user_id"]}
          {region}
          {_refund_by_order(catalog, orders)}
         GROUP BY {location}
    """
    return _candidate(
        f"""SELECT region_code, buyers, net_paid, 1.0 * net_paid / buyers AS net_per_buyer
            FROM ({group}) grouped_sales""",
        4,
        "每单先汇总全部退款",
        "按注册地汇总订单净额和买家人数",
        "用净额除以去重人数",
    )


@dataclass(frozen=True)
class _OrderMeasure:
    amount: str
    by: str
    source: str
    reason: str


def _order_share(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    has = plan.has
    if not (
        has(_RAW)
        and has(_BUYER)
        and has(_KEY)
        and has(_ID_FIRST)
        and (plan.ratio or has("占"))
        and has("创建时间|下单时间")
        and has("最早|先下单|最先|第一单|第一笔订单")
        and not has(
            "类目|城市|商品|名单|日期|排序|倒序|最晚|降序|分母为零|加权|仅用退款|只用退款|前[二三四五六七八九0-9]"
        )
    ):
        return None
    if (
        has("首单|第一单|第一笔订单")
        and has("退款")
        and has(
            r"(?:总|累计)退款(?:总额|额|金额)?(?:为正|大于[0零])|退款(?:总额|金额)(?:为正|大于[0零])"
        )
        and has(r"(?:所有|全部|累计)退款|退款总额")
        and has("没有退款|未退款|无退款|没退")
        and has("(?:按|为|记|填|写|补)[0零]")
        and not has(
            "首笔退款|退款最早|退款时间|不扣退款|只算有退款|(?:首单|第一单)必须|最大|最高|第一笔退款|首笔退|第一笔有退款|仅统计退款单|最后一单|首次退款|最近|写[0零]以外|只列有退款的首单|只统计有退款|排除无退款"
        )
    ):
        orders = _orders(catalog, "create_time")
        measure = _OrderMeasure(
            "COALESCE(r.returned_amount, 0)",
            "",
            _refund_by_order(catalog, orders),
            "先合并同一订单的多次退款",
        )
    elif (
        has(_PAYMENT)
        and has(r"最大一单|最大的一笔|(?:支付|付款|实付)(?:金额|额)?.{0,4}(?:最高|最大)")
        and has(r"(?:总支付|支付总|总付款|实付总)(?:额|金额)?(?:为正|大于[0零])")
        and has("同额|并列|金额相同")
        and not has("保留并列|并列(?:都|全)|扣除退款|仅看正|净额|首单")
    ):
        orders = _orders(catalog, "create_time", "pay_amount")
        amount = f"o.{orders['pay_amount']}"
        measure = _OrderMeasure(amount, f"{amount} DESC,", "", "按支付额从高到低选单")
    else:
        return None
    buyer, order, created = (f"o.{orders[k]}" for k in ("user_id", "order_id", "create_time"))
    return _candidate(
        f"""SELECT buyer_key, purchase_key, portion, 1.0 * portion / full_amount AS share_amount
            FROM (
                SELECT {buyer} AS buyer_key, {order} AS purchase_key, {measure.amount} AS portion,
                    SUM({measure.amount}) OVER (PARTITION BY {buyer}) AS full_amount,
                    ROW_NUMBER() OVER (
                        PARTITION BY {buyer} ORDER BY {measure.by} {created}, {order}
                    ) AS seq_no
                FROM {orders} o {measure.source}
            ) valued_orders
            WHERE seq_no=1 AND full_amount>0""",
        4,
        measure.reason,
        "分母在买家所有订单上求和",
        "在外层取目标订单的金额和占比",
    )


def _prior_payment(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    has = plan.has
    if not (
        has(_RAW)
        and has(_BUYER)
        and has(_ID_FIRST)
        and has(_PAYMENT)
        and has("逐单|每张订单|每笔订单|每单|每次下单")
        and (
            any(w.previous_only for w in plan.windows)
            or has("(?:本单|该单|下单|本笔|当前订单)(?:之)?前")
        )
        and has("累计|累加|累积")
        and has("创建时间|下单时间")
        and has(r"(?:首单|第一单|第一笔).{0,6}(?:记|填|按|为)[0零]")
        and not has("最近|截至|含本单|当日|当天|按天|净额|扣除退款|降序|最晚|倒序|支付状态|商品")
    ):
        return None
    orders = _orders(catalog, "create_time", "pay_amount")
    user, key, pay, created = (
        orders[k] for k in ("user_id", "order_id", "pay_amount", "create_time")
    )
    return _candidate(
        f"""SELECT {user}, {key}, {pay},
                COALESCE(SUM({pay}) OVER (
                   PARTITION BY {user} ORDER BY {created}, {key}
                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                ), 0) AS paid_before
            FROM {orders}""",
        4,
        "同一买家的订单按下单时间和订单号排序",
        "累计窗口截止到前一单，首单前补零",
    )


def _active_day_delta(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    """上次有效下单日和相邻自然日是不同的时间关系。"""
    has = plan.has
    if not (
        any(w.operation == "previous" for w in plan.windows)
        and has(_BUYER)
        and has(_PAYMENT)
        and has("用户日汇总|日订单|订单日汇总|每日订单|每日下单")
        and has("(?:上|前)(?:一)?(?:个|次)?.{0,5}下单(?:日|那天|的日子)")
        and has("差额|变化额|减少|增加|少花|多花|少付|多付|降低|提升")
        and has("合计|总额|总和")
        and not has(
            "自然日|昨日|昨天|前一天|前一日|必须相邻|连续两天|不跳过|日期差|环比|幅度|补零|补0|减(?!少)|负数|差值为负|按天数|订单明细|昨日|上次日期|上一次下单日期|按日历"
        )
    ):
        return None
    drop = has("低于|减少|下降|降低|少花|少付|下滑|少了")
    growth = has("高于|增加|上升|提升|多花|多付|上涨|多了")
    if drop == growth:
        return None
    daily = catalog.table("user_id", "dt", "day_pay_amount", "day_order_cnt")
    user, day, paid, orders = (
        daily[k] for k in ("user_id", "dt", "day_pay_amount", "day_order_cnt")
    )
    larger, smaller = ("previous_paid", "paid_today") if drop else ("paid_today", "previous_paid")
    return _candidate(
        f"""SELECT customer, sale_day, previous_paid, {larger} - {smaller} AS change_amount
            FROM (SELECT {user} AS customer, {day} AS sale_day, {paid} AS paid_today,
                         LAG({paid}, 1) OVER (PARTITION BY {user} ORDER BY {day}) AS previous_paid
                  FROM {daily} WHERE {orders} > 0) active_days
            WHERE {larger} > {smaller}""",
        4,
        "只在实际下单的日期间比较",
        "按用户取上一有效日期的支付额",
        "筛选下降并计算降额" if drop else "筛选上升并计算增额",
    )


def _daily_refunds(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    has = plan.has
    if not (
        has("退款流水|退款表|退款明细|退款日报")
        and has("日期|退款当天|归日|每日|按日|每天")
        and has("dt")
        and has("退款笔数|笔数|多少笔|几笔")
        and has("合计|总额|总和|汇总|总金额")
        and not has(
            "订单|商品|用户|买家|退款时间|去重|退款单数|首次|最后|限额|仅列前|并列|取前|不含边界"
        )
    ):
        return None
    desc = has("从近到远|从最近|最近.{0,4}前|日期降序|由新到旧|倒序|从晚到早")
    asc = has("从远到近|从早到晚|由旧到新|日期升序|最早.{0,4}前")
    if desc == asc:
        return None
    # 不直接拼接用户文字。阈值须为单一无符号数，相关约束只允许一种方向。
    matches = set()
    for pattern, op in (
        (rf"(?:达到|至少|满|不低于|大于等于|>=)({_AMOUNT})元", ">="),
        (rf"({_AMOUNT})元(?:以下|不到).{{0,8}}(?:不参与|不计入|不算|忽略|去掉|排除)", ">="),
        (
            rf"(?:排除|忽略|去掉|剔除)(?:单笔)?(?:退款额?)?(?:低于|不足|小于|不到)({_AMOUNT})元",
            ">=",
        ),
        (rf"(?<!不)(?:超过|大于|高于)({_AMOUNT})元", ">"),
        (rf"(?:不超过|至多|最多|小于等于|<=)({_AMOUNT})元", "<="),
    ):
        matches.update((op, t) for t in re.findall(pattern, plan.text))
    if len(matches) != 1:
        return None
    op, amount = matches.pop()
    if re.search(
        rf"(?:排除|去掉|剔除|忽略).{{0,5}}(?:大于|超过|高于|达到)|(?:合计|总额|累计).{{0,3}}{_AMOUNT}元",
        plan.text,
    ):
        return None
    if set(re.findall(_AMOUNT, plan.text)) != {amount} or has(
        "未达到|没达到|不达到|不满|不算达到|排除达到|总额达到|合计达到|累计达到|剔除达到|不超过.{0,10}不计|超过.{0,10}不计"
    ):
        return None
    event = _refunds(catalog)
    day, value = event["dt"], event["refund_amount"]
    return _candidate(
        f"""SELECT {day}, COUNT(*) AS records_in_scope, SUM({value}) AS refunded
            FROM {event} WHERE {value} {op} {amount}
            GROUP BY {day} ORDER BY {day} {"DESC" if desc else "ASC"}""",
        3,
        f"按单笔退款金额 {op} {amount} 筛选",
        "按退款日期汇总笔数和金额",
    )


def _refund_rank(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    has = plan.has
    same_rank = any(w.operation == "rank" and w.ties == "all" for w in plan.windows)
    if not (
        has(_RAW)
        and has(_ITEM_SOURCE)
        and has("类目ID|类目编号|品类ID")
        and has("商品ID|商品编号")
        and has("商品名称|商品名|商品资料中?的名称")
        and has("退款流水|退款记录|退款明细")
        and has("累计|加总|累加|汇总")
        and has(r"退款(?:总)?(?:金额|额)?.{0,4}(?:大于[0零]|为正|>[0零])")
        and has("每个类目|各类目|各自类目|各个类目")
        and has("最多|最高|第一|最大")
        and (same_rank or has("有几款就列几款|同额.{0,5}并列|并列.{0,4}(?:全部|都要|保留)"))
        and not has(
            "笔数|人数|城市|日期|退款率|占比|排除并列|只取一|只选一|仅一款|并列按|限一款|排序|降序|升序|单笔退款|前[一二两三四五六七八九十0-9]"
        )
    ):
        return None
    orders = _orders(catalog, "goods_id")
    refund = _refunds(catalog)
    goods = catalog.table(
        "goods_id", "category_id", "goods_name", exclude=("user_id",), layer="ods"
    )
    _shared_key(orders, refund, "order_id")
    _shared_key(orders, goods, "goods_id")
    category, item, name = (f"g.{goods[k]}" for k in ("category_id", "goods_id", "goods_name"))
    total = f"SUM(r.{refund['refund_amount']})"
    return _candidate(
        f"""SELECT category_key, item_key, item_name, item_refund
            FROM (
              SELECT {category} AS category_key, {item} AS item_key, {name} AS item_name,
                    {total} AS item_refund,
                    DENSE_RANK() OVER (PARTITION BY {category} ORDER BY {total} DESC) AS tier
              FROM {refund} r JOIN {orders} o ON o.{orders["order_id"]} = r.{refund["order_id"]}
                   JOIN {goods} g ON {item} = o.{orders["goods_id"]}
              GROUP BY {category}, {item}, {name} HAVING {total} > 0
            ) products WHERE tier = 1""",
        4,
        "按订单归属将每笔退款计入对应商品",
        "各类目内比较累计退款额",
        "外层保留全部并列第一",
    )


def _compare_groups(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    has = plan.has
    if not (
        has(_TOTAL)
        and has("全部日期|整个统计期|所有日期|全期|整个期间|所有天")
        and has("平均|均值")
        and has("高出|超出|多出|少出|低了|少了|相差|差额|差距|低于均值的金额")
        and not has(
            "日均|天数|排序|升序|加总后再减|滚动|移动平均|其他类目|其他城市|自身除外|剔除自身"
        )
    ):
        return None
    high = has("超过|高于|大于|高出|超出|多出")
    low = has("少于|低于|不足|小于|低了|少了|少出")
    if high == low or not (series := daily_series(plan, catalog)):
        return None
    larger, smaller = ("amount_total", "mean_total") if high else ("mean_total", "amount_total")
    return _candidate(
        f"""SELECT group_key, amount_total, {larger} - {smaller} AS difference_amount
            FROM (
                SELECT group_key, amount_total, AVG(amount_total) OVER () AS mean_total
                FROM (SELECT {series.key} AS group_key, SUM({series.value}) AS amount_total
                      FROM {series.source} GROUP BY {series.key}) totals
            ) compared WHERE {larger} > {smaller}""",
        3,
        "先按指定维度汇总" + series.label,
        "各组总额等权求平均",
        "外层比较并计算差额",
    )


def _preceding_rows(plan: QueryPlan) -> int | None:
    """把“近 N 期”和“当期与前 K 期”统一到以记录为单位的窗口。"""
    frame = re.compile(rf"(前|近|最近|不足|不够|滚动|窗口(?:长度)?为)({_COUNT})期")
    periods = frame.findall(plan.text)
    if not any(k not in ("不足", "不够") for k, _ in periods):
        return None
    offsets = {_number(n) if k == "前" else _number(n) - 1 for k, n in periods}
    if len(offsets) != 1 or re.search(r"\d", frame.sub("", plan.text)):
        return None
    size = offsets.pop()
    return size if size > 0 else None


def _rolling_average(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    has = plan.has
    if not (
        has(_CURRENT)
        and has("平均|均值")
        and has("日期|dt")
        and has("升序|从早到晚|正序")
        and has("已有|有几期算几期|有多少期算多少期|实际期数|现有")
        and has("跳过|不用补|无需补|不补|仅按已有|仅算有记录|忽略缺失")
        and not has(
            "自然日|日历|连续|近.{0,4}天|按月|跨月|倒序|日期相差|下期|后一期|前后|往后|未来"
            "|不含|不包括|排除|剔除|总额|只列|正数|差值|高于|大于|低于|少于|只取|只看"
            rf"|(?:忽略|不算|不计)(?:{_CURRENT})|填[0零]|(?:不足|不够).{{0,4}}期.{{0,5}}(?:空|NULL|不算)|只算满"
            "|补齐|空缺算零|缺失当零|遇到缺失就重置|重新开始"
        )
    ):
        return None
    offset = _preceding_rows(plan)
    if offset is None:
        return None
    series = daily_series(plan, catalog)
    if not series:
        return None
    day = series.source["dt"]
    return _candidate(
        f"""SELECT {series.key}, {day}, {series.value},
                AVG({series.value}) OVER (PARTITION BY {series.key} ORDER BY {day}
                   ROWS BETWEEN {offset} PRECEDING AND CURRENT ROW) AS moving_avg
            FROM {series.source}""",
        4,
        "按主体和日报日期确定记录顺序",
        f"取本期和之前最多{offset}期的{series.label}计算平均值",
    )


def _dashboard_totals(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    """先将指标还原到日粒度，不能对跨天重复的金额单独去重。"""
    has = plan.has
    if has("城市|品类|类目"):
        layer = dashboard_by_entity(plan, catalog)
        return layer.candidate("，".join(layer.stages()) + "。") if layer else None
    if not (
        has("大盘|看板")
        and has("全站|全平台|大盘总")
        and has("自然月|每月|按月份?|月报")
        and has("年月|YYYY-MM")
        and has("统计日期|统计日")
        and has("天数|有几天|多少天")
        and has(r"订单(?:总)?(?:数|量|笔数)")
        and has("净销售额|净销售总额")
        and has(_TOTAL)
        and has("同日|一天|每天|每日|按日期")
        and has(r"(?:只|仅)(?:取|算|计|保留)(?:一次|一遍|一行)|去重")
        and not has(
            "买家|用户数|类目|城市|退款|支付|平均|同比|环比|排序|降序|升序|补齐|补上"
            "|近|按周|排除|剔除|小于|大于|含税|为正|不去重|每人|每天一行|分区|不按"
            "|无需去重|重复也|最高|最多|季度|同值只取|按金额去重|订单去重|最低|最少|忽略"
            "|不只|不能只|不可只|不应只|至少|不超过|低于|超过|达到|大于|小于|等于|少于|多于|只看|只要正|只列有订单|跨日去重|不按月|按天分组后只|每日仅列|天以上"
        )
        and not plan.ratio
    ):
        return None
    months = site_months(catalog)
    return months.candidate("，".join(months.stages()) + "。")


def _classified_orders(catalog: Catalog, *fields: str) -> tuple[Relation, Relation, str]:
    orders = _orders(catalog, "goods_id", *fields)
    items = goods_source(catalog, orders)
    return (
        orders,
        items,
        f"FROM {orders} o JOIN {items} i ON o.{orders['goods_id']}=i.{items['goods_id']}",
    )


def _product_cutoff(plan: QueryPlan) -> int | None:
    """把人数、类目和商品阈值分开，不把尚未解释的其他金额或数量当成商品数。"""
    items = re.compile(
        rf"(?:至少|最少|不低于|达到)(?:有|买过|买了|购买过|购买了)?({_COUNT})"
        r"[种款个件](?:不同的?|去重的?)(?:商品|产品)"
    )
    bounds = {_number(n) for n in items.findall(plan.text)}
    if len(bounds) != 1:
        return None
    remaining = re.sub(r"(?:填|记|补|算|为)0|1个?(?:类目|品类)", "", items.sub("", plan.text))
    if re.search(
        r"\d|至少|不低于|最少|达到|至多|最多|多于|少于|不超过|超过|大于|小于|高于|低于", remaining
    ):
        return None
    return bounds.pop()


def _category_cohort(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    """以注册用户为总体，商品数资格从属于同一用户的类目数资格。"""
    has = plan.has
    if not (
        has(_RAW)
        and has(_ITEM_SOURCE)
        and has("用户档案|用户表|用户资料|买家档案")
        and has("注册城市|注册所在城市|注册地")
        and has("城市编码|城市代码")
        and has(_REGISTRATIONS)
        and has(r"只(?:买|购)(?:过|了|买过)?[一1]个?(?:类目|品类)|单类目|只有[一1]个类目")
        and has("这批|其中|单类目|这些人|上述")
        and has("没(?:有)?下单|未下单|零订单|从未下单")
        and has("填[0零]|记[0零]|补[0零]|算[0零]|为[0零]")
        and not has(
            "订单数|日期|省|排序|升序|降序|退款|金额|价格|月|天|商品名|按订单"
            "|未注册|排除|剔除|多类目|[二两三四五六七八九十]个类目|多种类目|不去重|不含"
            "|所有买家中|其他用户|不计入|不算|不包括|不统计|不保留|恰好|零注册|没有注册用户"
            "|只看下单|只算下单|未下单.{0,6}忽略|性别|年龄|城市名|仅统计下单"
        )
        and not plan.ratio
    ):
        return None
    minimum = _product_cutoff(plan)
    if minimum is None:
        return None
    orders, items, joined = _classified_orders(catalog)
    users = catalog.table("user_id", "city_code", "register_time", layer="ods")
    _shared_key(orders, users, "user_id")
    customer = f"o.{orders['user_id']}"
    city = f"u.{users['city_code']}"
    return _candidate(
        f"""SELECT {city}, COUNT(*) AS members,
                COUNT(CASE WHEN b.n_categories=1 THEN 1 END) AS focused,
                COUNT(CASE WHEN b.n_categories=1 AND b.n_products>={minimum} THEN 1 END) AS varied
            FROM {users} u LEFT JOIN (
                SELECT {customer} AS customer, COUNT(DISTINCT i.{items["category_id"]}) AS n_categories,
                       COUNT(DISTINCT o.{orders["goods_id"]}) AS n_products
                {joined} GROUP BY {customer}
            ) b ON u.{users["user_id"]}=b.customer GROUP BY {city}""",
        4,
        "逐用户统计不同类目与商品数",
        "保留未下单的注册用户",
        f"按注册城市统计单类目用户及其中购买至少{minimum}款的用户",
    )


def _category_transitions(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    has = plan.has
    if not (
        has(_RAW)
        and has(_BUYER)
        and has(_ID_FIRST)
        and has("创建时间|下单时间")
        and has("先后|从早到晚|时间升序")
        and has(_ITEM_SOURCE)
        and has("相邻|紧邻|连续两单|上一单|前一单")
        and has("后一单|下一单|下单后|后单")
        and has("(?:类目|品类)(?:发生)?(?:不同|变化|改变|不一样)|跨类目")
        and has("类目ID|品类ID|类目编号")
        and has("(?:切换|转换|跳转|转移|变化|变更)(?:总)?次数")
        and has(rf"(?:不同|去重)(?:的)?(?:{_BUYER})(?:人)?数")
        and not has(
            "退款|金额|同一天|当天|降序|倒序|排序|商品名称|支付|时间差|城市|月份|同日|同月|同周"
            "|只(?:计|算|统计)一次|第一次|首次|最后|不重复计|只保留|最多|最高|不分方向|忽略方向"
            "|时间间隔|间隔时间|排除|剔除|跳过|至少|只看首|同类目也|双向合并|反向合并|不区分方向|反过来算"
        )
        and not plan.ratio
    ):
        return None
    orders, items, joined = _classified_orders(catalog, "create_time")
    key = f"i.{items['category_id']}"
    buyer = f"o.{orders['user_id']}"
    return _candidate(
        f"""SELECT before_key, after_key, COUNT(*) AS transitions, COUNT(DISTINCT buyer_key) AS buyers
            FROM (
                SELECT {buyer} AS buyer_key, {key} AS after_key,
                    LAG({key},1) OVER (PARTITION BY {buyer}
                        ORDER BY o.{orders["create_time"]}, o.{orders["order_id"]}) AS before_key
                {joined}
            ) pairs
            WHERE before_key <> after_key GROUP BY before_key, after_key""",
        4,
        "按买家下单顺序配对相邻订单",
        "筛选跨类目组合",
        "按方向分别累计次数和不同买家数",
    )


def build(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    if (
        catalog.dialect != "hive"
        or not plan.text
        or re.search(r"(?ai)\b(?:select|with|union|insert|create|update|delete)\b", plan.question)
    ):
        return None
    if plan.has(_UNSUPPORTED):
        if plan.has(PERCENT_RATE) and not re.search(
            _UNSUPPORTED, re.sub(PERCENT_RATE, "", plan.text), re.I
        ):
            if layer := compose(plan, catalog, share_only=True):
                return layer.candidate("，".join(layer.stages()) + "。")
        # 只有整段否定条件能明确约束到明细金额时，才允许它作为严格的零下界。
        if plan.has(POSITIVE_ONLY) and not re.search(
            _UNSUPPORTED, re.sub(POSITIVE_ONLY, "", plan.text), re.I
        ):
            if layer := compose(plan, catalog, detail_only=True):
                return layer.candidate("，".join(layer.stages()) + "。")
        return
    # 每个数值限制都必须能绑定到具体度量。尚未覆盖的时段、金额和额外
    # 输出列交回常规链路，不能带着部分条件替换更复杂的原查询。
    if plan.has(_RAW) and len(plan.projections) <= 4:
        if layer := ordered_metrics(plan, catalog):
            return layer.candidate("，".join(layer.stages()) + "。")
    if plan.has("倒数"):
        return None
    if candidate := grouped_measures(plan, catalog):
        return candidate
    if layer := compose(plan, catalog):
        return layer.candidate("，".join(layer.stages()) + "。")
    if plan.has("平均|均值") and plan.has(_CURRENT):
        return _rolling_average(plan, catalog) if len(plan.projections) <= 4 else None
    if plan.has(r"近(?:\d|[一二三四五六七八九十两](?!天往))"):
        return None
    if plan.has("大盘|看板"):
        return (
            _dashboard_totals(plan, catalog)
            if len(plan.projections) <= 4 and not plan.has(r"\d")
            else None
        )
    if candidate := compile_layers(plan, catalog):
        return candidate
    if plan.has("按月"):
        return None
    if plan.has(_REGISTRATIONS):
        return _category_cohort(plan, catalog) if len(plan.projections) <= 4 else None
    if plan.has(rf"{_AMOUNT}元"):
        return _daily_refunds(plan, catalog) if len(plan.projections) <= 3 else None
    if plan.has(r"[0-9]+[.]\d+") or (plan.has(r"[1-9]") and not _buyers(plan.text)):
        return None
    for compiler in (
        _active_day_delta,
        _category_transitions,
        _compare_groups,
        _grouped_buyers,
        _prior_payment,
        _refund_rank,
        _order_share,
        _net_per_buyer,
    ):
        if candidate := compiler(plan, catalog):
            if len(plan.projections) > candidate.columns:
                return None
            return candidate
    return None
