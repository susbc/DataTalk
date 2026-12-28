"""按结果列确定业务粒度，再从明细或报表逐层构造可验证的关系。"""

from __future__ import annotations

from decimal import Decimal
import re

from ..chain.query_plan import QueryPlan
from .candidate_plan import Candidate, Catalog
from .relational import Layer, over
from .warehouse_composition import Columns, Event, _sort_labels, _DIR
from .warehouse_intent_orders import orders
from .warehouse_layers import _field, _month
from .warehouse_steps_reports import _REPORT, _SEGMENTS, _SITE, _TOTAL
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
    RATIO,
    REFUND,
    USER_KEY,
    Scope,
    fact,
    grain,
    labels,
    numeric,
    parse_columns,
    project,
    ratio,
    require,
)

_NET = r"(?:净销售额|净额)"
_DIFF = rf"累计{PAY}(?:减去?|与|和)累计{_NET}的?(?:差额|差值)"
_MONTH = r"(?:年月|月份)(?:\(YYYY-MM\))?"
_AVG = rf"(?:平均每单|每单平均|单均){_NET}"
_ONLY = r"(?:只看|仅看|只保留|只列|仅列)"
_POS = r"(?:为正(?:数)?|(?:大于|超过|高于)[零0])"


def _columns(text: str) -> Columns | None:
    # 请求开头、附带说明中的动词不引出列清单。差额的两个操作数属于同一列。
    text = re.sub(r"^给我一份", "", text)
    text = re.sub(r"(?<=照常)列出|(?<=也)列出", "保留", text)
    text = re.sub(r"(只|仅)列(?=城市|用户|商品|类目|订单)", r"\1看", text)
    text = re.sub(_DIFF, lambda m: re.sub("与|和", "减", m[0]), text)
    return parse_columns(text)


def _cash_gap(cols, scope, cat):
    city, city_label = _SEGMENTS["city_code"]
    total = rf"累计{PAY}"
    gap = rf"(?:(?:这个|该)?差额|{_DIFF}){_TOTAL}"
    names = labels(
        cols,
        {
            "city_code": city_label,
            "buyers": BUYERS,
            "difference": rf"{_DIFF}{_TOTAL}",
            "share": rf"{gap}(?:占|除以)(?:当地|本市|该城市)?{total}的?{RATIO}",
            "paid": total,
        },
        "city_code",
    )
    require(any(re.search(_DIFF, item) for item in cols.items))
    scope.take(rf"{BUYER}(?:购买|消费)(?:汇总|统计)")
    scope.take(rf"(?:按|各|每座|每个){city}(?:编码|代码)?")
    scope.take(rf"{_ONLY}?(?:当地|本市)?{total}{_POS}的?{city}")
    scope.finish(total, r"最后|没有转成", _NET)
    rows = fact(cat, "dws", ("user_id",), "city_code", "total_pay_amount", "total_net_amount")
    paid = f"SUM({rows['total_pay_amount']})"
    diff = f"SUM({rows['total_pay_amount']}-{rows['total_net_amount']})"
    return Layer(
        rows,
        project(
            names,
            {
                "city_code": rows["city_code"],
                "buyers": "COUNT(*)",
                "paid": paid,
                "difference": diff,
                "share": ratio(diff, paid),
            },
        ),
        group=(rows["city_code"],),
        having=(f"{paid}>0",),
        label="按城市统计全部买家和个人支付与净额的差额合计，以城市支付合计为正限定分组",
    )


def _dashboard(cols, scope, cat, key):
    entity, label = _SEGMENTS[key]
    # 大盘的统计日与分区日期 dt 可同时存在，不能根据列序把后者改成前者。
    report_day = r"(?:统计日期?|日期)"
    names = labels(
        cols,
        {
            "report_day": report_day,
            key: label,
            "local_avg": entity + _AVG,
            "site_avg": _SITE + _AVG,
        },
        "report_day",
        key,
        "local_avg",
        "site_avg",
    )
    scope.take(r"(?:业务)?(?:大盘|看板)宽表")
    scope.take(rf"{_ONLY}?{entity}(?:和|与){_SITE}的?订单数(?:都|均){_POS}")
    mean = rf"(?:平均值|均值|{_AVG})"
    comparison = scope.take(rf"{_ONLY}?{entity}{mean}(严格)?({CMP}){_SITE}{mean}")
    op = OPS[comparison[2]]
    require(not comparison[1] or op in (">", "<"))
    scope.take(rf"{report_day}(?:和|与|、){entity}(?:只取一次|只算一次|去重)")
    scope.finish(entity, _SITE, _AVG, r"(?:当天|当日)?的?指标|(?:都|均)?保留小数")
    rows = cat.table("stat_date", key, "global_order_cnt", "global_net_sales")
    prefix = key.split("_")[0]
    count = _field(rows, prefix + "_order_cnt", rf"{entity}总?订单数")
    net = _field(rows, prefix + "_net_sales", rf"{entity}总?{_NET}")
    numeric(rows, count.lower(), net.lower(), "global_order_cnt", "global_net_sales")
    site_count, site_net = rows["global_order_cnt"], rows["global_net_sales"]
    # 宽表会按更细维度重复展示。先收敛到一天一个分组的一组指标，不累加重复值。
    daily = Layer(
        rows,
        {
            "report_day": rows["stat_date"],
            key: rows[key],
            "orders": count,
            "site_orders": site_count,
            "net": net,
            "site_net": site_net,
        },
        distinct=True,
        where=(f"{count}>0", f"{site_count}>0"),
        label="同时核对两侧订单数为正，按统计日、分组和对应大盘指标去重",
    )
    return Layer(
        daily,
        project(
            names,
            {
                "report_day": "d.report_day",
                key: "d." + key,
                "local_avg": ratio("d.net", "d.orders"),
                "site_avg": ratio("d.site_net", "d.site_orders"),
            },
        ),
        alias="d",
        where=(f"d.net*d.site_orders {op} d.site_net*d.orders",),
        label="以正订单数交叉相乘比较两种单均净额，按原列序给出小数均值",
    )


def _target(cols, scope, cat, key):
    entity, label = _SEGMENTS[key]
    metrics = {"pay_amount": PAY, "refund_amount": REFUND, "net_sales_amount": _NET}
    chosen = [k for k, v in metrics.items() if any(re.search(v, item) for item in cols.items)]
    require(len(chosen) == 1)
    field = chosen[0]
    measure = metrics[field]
    names = labels(
        cols,
        {
            key: label,
            "month_key": _MONTH,
            "reached": r"(?:首次|第一次|最早)达标(?:日期|日|时间)",
            "running": rf"(?:截至(?:当天|当日|达标日)的?)?(?:当月|月内|本月)?累计{measure}",
        },
        key,
        "month_key",
        "reached",
        "running",
    )
    scope.take(entity + _REPORT)
    target = scope.take(rf"{_ONLY}?(达到或超过|{CMP})({AMOUNT})元?")
    cutoff = target[2].replace("零", "0")
    op = ">=" if target[1] == "达到或超过" else OPS[target[1]]
    # 同一目标在问题和筛选中都出现时，数值与边界必须一致。
    stated = scope.take(
        rf"(达到|超过)?(?:当月|每月|本月)({AMOUNT})元的?(?:净销售|支付|退款)目标", optional=True
    )
    if stated:
        require(Decimal(stated[2].replace("零", "0")) == Decimal(cutoff))
        require(not stated[1] or OPS[stated[1]] == op)
        require(re.search(measure, stated[0].replace("目标", "额")))
    scope.take(r"(?:每月|按月|每个自然月)(?:从头|重新|逐日)?累计")
    scope.take(r"(?:日期以|按)?dt(?:为准)?", optional=True)
    scope.finish(entity, r"在哪一天|哪天|月份|月内", measure)
    rows = fact(cat, "dws", ("dt", key), field, exclude=("user_id", "goods_id"))
    day, group = rows["dt"], rows[key]
    month = _month(day)
    running = over(
        f"SUM({rows[field]})",
        (group, month),
        (day,),
        "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW",
    )
    daily = Layer(
        rows,
        {key: group, "month_key": month, "reached": day, "running": running},
        label="日报按维度和年月分区，在每月内逐日累计目标度量",
    )
    reached = Layer(
        daily,
        {
            **{k: "d." + k for k in daily.columns},
            "position_no": over("ROW_NUMBER()", ("d." + key, "d.month_key"), ("d.reached",)),
        },
        alias="d",
        where=(f"d.running {op} {cutoff}",),
        label="仅对累计值达到门槛的日期按先后编号",
    )
    return reached.filter_rows(
        "s", names, "s.position_no=1", label="每个分组保留月内首次达标的日期和当日累计值"
    )


def _detail(cols, scope, cat):
    event = Event.parse(scope.text)
    require(event)
    vocabulary = {
        "order_id": ORDER_KEY,
        "user_id": USER_KEY,
        "goods_id": ITEM_KEY,
        "refund_id": r"退款单?(?:ID|编号|号)",
        "dt": DAY if event.primary == "order_id" else r"(?:退款)?日期(?:dt)?|dt",
        "pay_amount": PAY,
        "refund_amount": REFUND,
        "create_time": r"下单时间|创建时间",
    }
    keys = (*event.keys, event.amount) + (("create_time",) if event.primary == "order_id" else ())
    keys_map = {k: vocabulary[k] for k in keys}
    names = labels(cols, keys_map, event.primary, event.amount)
    scope.take(event.source)
    amount = r"(?:支付|付款|实付)" if event.amount == "pay_amount" else r"退款"
    bounds = scope.take(
        rf"(?:单笔|每笔|每单)?{amount}(?:金额|额)?介于({AMOUNT})元?(?:和|与|到)({AMOUNT})元?之间"
    )
    low, high = (s.replace("零", "0") for s in bounds.groups())
    require(Decimal(low) < Decimal(high))
    endpoints = scope.take(
        rf"(?:正好|恰好)({AMOUNT})元?[、和与]({AMOUNT})元?([也都]?算|都?不算)|([不]?含)两端"
    )
    if endpoints[1]:
        require(
            (Decimal(low), Decimal(high))
            == tuple(Decimal(s.replace("零", "0")) for s in endpoints.groups()[:2])
        )
    inclusive = "不" not in endpoints[0]
    scope.text = scope.text.replace("倒序", "降序").replace("正序", "升序")
    sort_key = rf"(?:{'|'.join(keys_map.values())})(?:{_DIR})(?:排序|排列)?"
    sorting = scope.take(
        rf"按?{sort_key}(?:[,、](?:金额相同|同额|再)?时?按?{sort_key})?",
        optional=True,
    )
    sort_text = sorting[0] if sorting else ""
    order = _sort_labels(sort_text, keys_map, names, event.amount)
    require(order is not None)
    if re.search("金额相同|同额", sort_text):
        require(order and order[0][0] == event.amount)
    scope.finish("明细|清单|筛选|订单|只看")
    rows = event.bind(cat)
    grain(rows, event.primary)
    numeric(rows, event.amount)
    value = rows[event.amount]
    return Layer(
        rows,
        {k: rows[k] for k in names},
        where=(
            value + (">=" if inclusive else ">") + low,
            value + ("<=" if inclusive else "<") + high,
        ),
        order=tuple(rows[k] + direction for k, direction in order),
        label="在原流水逐笔核对金额两端和排序字段，分别绑定分区日期和创建时刻",
    )


def _compile(cols, cat):
    # 先识别外层键。日期是订单明细的属性，年月和统计日则分别确定日报和大盘的粒度。
    dimensions = {
        **{k: label for k, (_, label) in _SEGMENTS.items()},
        "user_id": USER_KEY,
        "goods_id": ITEM_KEY,
        "order_id": ORDER_KEY,
        "province_code": r"省份?(?:代码|编码)",
        "refund_id": r"退款单?(?:ID|编号|号)",
    }
    keys = {
        k for k, v in dimensions.items() if any(re.fullmatch(v, item, re.I) for item in cols.items)
    }
    scope = Scope(cols.scope + "," + cols.tail)
    if {"order_id", "refund_id"} & keys:
        return _detail(cols, scope, cat)
    if len(keys) == 1 and keys <= _SEGMENTS.keys():
        key = next(iter(keys))
        if any(re.fullmatch(_MONTH, item, re.I) for item in cols.items):
            return _target(cols, scope, cat, key)
        if any(re.fullmatch(DAY, item, re.I) for item in cols.items):
            return _dashboard(cols, scope, cat, key)
        if key == "city_code" and any(re.search(r"差额|差值", item) for item in cols.items):
            return _cash_gap(cols, scope, cat)
    return orders(cols, scope, cat, keys)


def build(plan: QueryPlan, cat: Catalog) -> Candidate | None:
    if cat.dialect != "hive" or not plan.text or len(plan.question) > 2000:
        return None
    try:
        cols = _columns(plan.text)
        if cols and (layer := _compile(cols, cat)):
            return layer.candidate("，".join(layer.stages()) + "。")
    except (KeyError, ValueError):
        return None
    return None
