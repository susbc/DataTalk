"""日报中的分母、重复展示的指标以及按主体比较的累计值。"""

from __future__ import annotations

import re

from .candidate_plan import Catalog
from .relational import Layer, conditional, over
from .warehouse_composition import Columns
from .warehouse_layers import _field
from .warehouse_steps_scope import (
    AMOUNT,
    BUYER,
    BUYERS,
    CMP,
    DAY,
    OPS,
    PAY,
    RATIO,
    USER_KEY,
    Scope,
    fact,
    labels,
    numeric,
    project,
    ratio,
    require,
    stable_value,
)

_SEGMENTS = {
    "city_code": (r"城市", r"城市(?:编码|代码)"),
    "category_id": (r"(?:类目|品类)", r"(?:类目|品类)(?:ID|编号)"),
}
_REPORT = r"(?:销售日报|销售日表|每日销售汇总|销售日汇总)"
_DAILY = r"(?:当日|当天|每天|每日|本日|按日|按天|逐日|一天)"
_SITE = r"(?:全站|全平台|全网)"
_TOTAL = r"(?:之和|合计|总和|加总)"
_ZERO = r"[0零]"


def _daily(cols, cat, key, entity, key_label):
    scope = Scope(cols.scope)
    scope.take(rf"{entity}{_REPORT}")
    dimensions = {"dt": DAY, key: key_label}
    per = rf"(?:平均每(?:位|名|个)?{BUYER}|(?:每(?:位|名|个)?{BUYER}平均)|人均){PAY}"
    if re.search(per, scope.text):
        bound = scope.take(rf"{per}({CMP})({AMOUNT})元?")
        n = bound[2].replace("零", "0")
        count_op, count = scope.positive_count(BUYERS)
        require(not cols.tail)
        scope.finish(_DAILY, "只看|只列|仅看|只保留|只显示")
        names = labels(
            cols,
            {
                **dimensions,
                "amount": PAY,
                "buyers": BUYERS,
                "per_buyer": rf"{PAY}除以{BUYERS}的?{RATIO}|{per}",
            },
            key,
            "dt",
            "per_buyer",
        )
        rows = fact(
            cat, "dws", ("dt", key), "pay_amount", "order_cnt", exclude=("user_id", "goods_id")
        )
        buyers = _field(rows, "buyer_cnt", r"购买用户数|买家数|买家人数")
        numeric(rows, buyers.lower())
        pay = rows["pay_amount"]
        return Layer(
            rows,
            project(
                names,
                {
                    "dt": rows["dt"],
                    key: rows[key],
                    "amount": pay,
                    "buyers": buyers,
                    "per_buyer": ratio(pay, buyers),
                },
            ),
            where=(f"{buyers}{count_op}{count}", f"{pay} {OPS[bound[1]]} {n}*{buyers}"),
            label="以日报本行的支付额和正买家数核对人均门槛",
        )

    total = rf"(?:{_DAILY})?{_SITE}{_DAILY}?(?:总)?{PAY}"
    part = rf"(?:{_DAILY})?(?:该|本|这)?{entity}{_DAILY}?的?{PAY}"
    names = labels(
        cols,
        {
            **dimensions,
            "amount": part,
            "total_amount": total,
            "fraction": rf"(?:所占的?|(?:该|本)?{entity})?{RATIO}",
        },
        key,
        "dt",
        "amount",
    )
    scope.take(rf"{_DAILY}?(?:所有|全部|各){entity}的?(?:{PAY}{_TOTAL}|(?:支付|实付|付款)总额)")
    cutoff = scope.rate(total, part=part)
    skip = rf"(?:{total}|合计|分母)(?:等于|为){_ZERO}(?:的日期|的那天|时)?(?:跳过|不列|略过)"
    if cols.tail:
        require(re.fullmatch(skip, cols.tail))
    else:
        scope.take(skip)
    scope.finish(entity, _DAILY, rf"{PAY}在{_SITE}占", "只显示|仅显示|只保留|只列|仅列|行|算")
    rows = fact(cat, "dws", ("dt", key), "pay_amount", "order_cnt", exclude=("user_id", "goods_id"))
    daily = Layer(
        rows,
        {
            "dt": rows["dt"],
            key: rows[key],
            "amount": rows["pay_amount"],
            "total_amount": over(f"SUM({rows['pay_amount']})", (rows["dt"],)),
        },
        label="先按统计日计算所有分组的支付总额",
    )
    return Layer(
        daily,
        project(
            names,
            {
                **{k: "d." + k for k in daily.columns},
                "fraction": ratio("d.amount", "d.total_amount"),
            },
        ),
        alias="d",
        where=("d.total_amount<>0", cutoff.compare("d.amount", "d.total_amount")),
        label="按精确分数比较当日贡献金额，跳过总额为零的日期",
    )


def _dashboard(cols, cat, key, entity):
    scope = Scope(cols.scope)
    scope.take(r"(?:业务)?(?:大盘|看板)宽表")
    once = r"(?:仅|只)?(?:算|拿|取|计|保留)一(?:次|份|行|遍)"
    indicator = rf"(?:{BUYER}指标|{BUYERS})"
    day = rf"(?:{_DAILY}|统计日)"
    scope.take(rf"{day}{once}{_SITE}{indicator}|{_SITE}{indicator}{day}{once}")
    scope.take(rf"{entity}的?{day}{indicator}也?{once}|{entity}{indicator}每个{entity}{day}{once}")
    scope.finish(_DAILY, "大盘上?", rf"{entity}(?:加|累加){BUYERS}", rf"会比{_SITE}口径多出几人")
    require(not cols.tail or re.fullmatch(r"(?:两边)?一样多的日期(?:照列|也保留)", cols.tail))
    names = labels(
        cols,
        {
            "report_day": DAY,
            "site_total": rf"{_DAILY}?{_SITE}{BUYERS}",
            "segment_total": rf"{_DAILY}?各?{entity}{BUYERS}(?:相加的结果|{_TOTAL})",
            "forward": r"后者减去?前者的?差值?",
            "inverse": r"前者减去?后者的?差值?",
        },
        "report_day",
        "site_total",
        "segment_total",
    )
    names_ab = [k for k in names if k in ("site_total", "segment_total")]
    require(len(names) == 4 and names[-1] in ("forward", "inverse"))
    rows = cat.table("stat_date", key, "global_order_cnt", "global_net_sales")
    site = _field(rows, "global_buyer_cnt", r"(?:大盘|全站)总?(?:购买用户数|买家数)")
    segment = _field(rows, key.split("_")[0] + "_buyer_cnt", rf"{entity}(?:购买用户数|买家数)")
    numeric(rows, site.lower(), segment.lower())
    days = Layer(
        rows,
        {
            "report_day": rows["stat_date"],
            "buyers": stable_value(segment),
            "site": stable_value(site),
        },
        group=(rows["stat_date"], rows[key]),
        label="按统计日期和分组键各取一份重复展示的买家数",
    )
    values = {
        "report_day": "d.report_day",
        "site_total": stable_value("d.site"),
        "segment_total": "SUM(d.buyers)",
    }
    a, b = (values[k] for k in names_ab)
    values.update(forward=f"{b}-{a}", inverse=f"{a}-{b}")
    return Layer(
        days,
        project(names, values),
        alias="d",
        group=("d.report_day",),
        label="分组指标求和，全站指标每天只取一次，按列序计算差额",
    )


def _benchmark(cols: Columns, cat: Catalog):
    scope = Scope(cols.scope)
    scope.take(rf"{BUYER}(?:购买汇总|购买统计|消费汇总)")
    require(re.search(r"(?:各|每座|每个|按)城市", scope.text))
    metrics = {"total_net_amount": r"累计(?:净销售额|净额)", "total_pay_amount": rf"累计{PAY}"}
    field, metric = next(
        ((k, v) for k, v in metrics.items() if re.search(v, scope.text)), (None, "")
    )
    require(field)
    mean = r"(?:均值|平均值|平均数)"
    scope.take(rf"{metric}的?{mean}")
    comparison = scope.take(rf"({CMP})(?:这个|该|本市|城市)?{mean}")
    tag = scope.take(r"(?:算作?|视为|称为|记作)(主力|重点|高消费|达标|入选)")
    name = tag[1]
    group = rf"{name}(?:{BUYER})?"
    scope.finish(rf"(?:消费)?{name}", r"城市|城|算", BUYER)
    require(
        not cols.tail
        or re.fullmatch(
            rf"(?:没有|无){group}的?城市也(?:要|保留|列出)(?:,后两项(?:填|记|补){_ZERO})?",
            cols.tail,
        )
    )
    names = labels(
        cols,
        {
            "city_code": _SEGMENTS["city_code"][1],
            "population": rf"(?:全城|全市|所有|全部)?{BUYERS}",
            "member_count": rf"{group}(?:人数|数)",
            "member_total": rf"{group}的?{metric}{_TOTAL}",
        },
        "city_code",
        "population",
        "member_count",
    )
    require(
        not cols.tail
        or "后两项" not in cols.tail
        or set(names[-2:]) == {"member_count", "member_total"}
    )
    rows = fact(cat, "dws", ("user_id",), "city_code", field)
    city, value = rows["city_code"], rows[field]
    members = Layer(
        rows,
        {
            "city_code": city,
            "amount": value,
            "benchmark": over(f"AVG({value})", (city,)),
        },
        label="保留每位买家的累计金额，在城市内求全体买家的均值",
    )
    selected = f"m.amount {OPS[comparison[1]]} m.benchmark"
    return Layer(
        members,
        project(
            names,
            {
                "city_code": "m.city_code",
                "population": "COUNT(*)",
                "member_count": f"SUM({conditional(selected)})",
                "member_total": f"SUM({conditional(selected, 'm.amount')})",
            },
        ),
        alias="m",
        group=("m.city_code",),
        label="按与全城均值的比较结果条件计数和求和，保留没有入选者的城市",
    )


def _first_period(cols, cat):
    scope = Scope(cols.scope)
    scope.take(rf"{BUYER}(?:每日|每天|日)订单汇总")
    initial = r"(?:首次|第一次|首个)下单(?:当天|那天|当日|日)|首[日天]"
    later = r"(?:之后|以后|此后|后续|后来)"
    scope.take(initial)
    scope.finish(BUYER, rf"{later}平均每个下单日", r"又?花了?(?:多少钱|多少)")
    names = labels(
        cols,
        {
            "user_id": USER_KEY,
            "initial_amount": rf"(?:{initial})的?(?:全部)?{PAY}",
            "later_count": rf"{later}(?:有?下过?单的)?天数",
            "later_average": rf"(?:这些天|{later}(?:下单日)?)的?(?:平均日|日均){PAY}",
        },
        "user_id",
        "initial_amount",
    )
    if cols.tail:
        require(
            names[-2:] == ("later_count", "later_average")
            and re.fullmatch(
                rf"只在首[日天]下过?单的(?:人|{BUYER})也(?:要显示|保留|列出),后两项分别(?:填|写){_ZERO}和NULL",
                cols.tail,
                re.I,
            )
        )
    rows = fact(cat, "dwm", ("user_id", "dt"), "day_pay_amount", "day_order_cnt")
    first = _field(rows, "first_order_date", r"首单日期|首次下单日期")
    day, amount = rows["dt"], rows["day_pay_amount"]
    after = f"{day}>{first}"
    return Layer(
        rows,
        project(
            names,
            {
                "user_id": rows["user_id"],
                "initial_amount": f"SUM({conditional(f'{day}={first}', amount)})",
                "later_count": f"SUM({conditional(after)})",
                "later_average": f"AVG({conditional(after, amount, 'NULL')})",
            },
        ),
        group=(rows["user_id"],),
        label="区分首日和后续下单日，均值只包括后续记录，无记录时均值为空",
    )


def reports(cols: Columns, cat: Catalog) -> Layer | None:
    scope = cols.scope
    if re.search(r"大盘|看板|" + _REPORT, scope):
        matches = [
            (key, rule, label) for key, (rule, label) in _SEGMENTS.items() if re.search(rule, scope)
        ]
        require(len(matches) == 1)
        key, entity, label = matches[0]
        if re.search(_REPORT, scope):
            return _daily(cols, cat, key, entity, label)
        return _dashboard(cols, cat, key, entity)
    if re.search(r"购买汇总|购买统计|消费汇总", scope):
        return _benchmark(cols, cat)
    if re.search(r"(?:每日|每天|日)订单汇总", scope):
        return _first_period(cols, cat)
