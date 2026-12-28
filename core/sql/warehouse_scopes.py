"""按来源和度量生成分组内比较。组资格、分子范围与窗口可见行分别处理。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from .candidate_plan import Catalog
from .relational import Layer, Join, over, number
from .warehouse_layers import orders_source, RAW, ITEM_SOURCE, shared_key
from .warehouse_metrics import _DAY_METRICS, _GROUP_COMPARE


_ROLLUP = r"销售日报|销售日表|每日销售汇总|销售日汇总"
_PREV = r"(?:上|前)(?:一|1)(?:次|个?报告日|个?统计日|期|条|份)"
_NEXT = r"(?:下|后)(?:一|1)(?:次|个?报告日|个?统计日|期|条|份)"
_NOW = r"当天|当日|本期|当前|这期|本日"
_TIME = r"日期(?:dt)?|统计日期|dt"
_UNRESOLVED = (
    r"季度|今年|去年|本月|每月|按月|按周|累计|今日|近[一二两三四五六七八九十]|年初|每日平均|日均|平均|百分|舍入|"
    r"有序|名次|取前|保留前|最后一天|剔除|排除|去掉|忽略|不含|不计|不显示|非零|为正|未上报|还要|另外|另列|门店|"
    r"排序后只|为零的|只看|仅看|原始订单|买家ID|交易|商品|补齐|连续|滑动|移动|滚动|自然月|本周|从小到大|从大到小"
)
_COUNT = r"[1-9][0-9]{0,4}|[一二两三四五六七八九十]"
_COMPARATORS = {**_GROUP_COMPARE, "达到": ">=", "大于等于": ">=", "小于等于": "<="}
_CMP = "|".join(sorted(_COMPARATORS, key=len, reverse=True))
# 只有能绑定到门槛的明示百分数才可解释为小数，不能据此更改输出比例格式。
PERCENT_RATE = r"(?:百分之(?:[一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九]|[1-9][0-9]?)|(?<![0-9.])[1-9][0-9]?[%％])"


def _field(label: str):
    label = re.sub("合计|总和|之和|总计", "", label).replace("总额", "额")
    matches = [k for k, v in _DAY_METRICS.items() if re.fullmatch(v, label)]
    return matches[0] if len(matches) == 1 else None


def _neighbors(cols, catalog: Catalog):
    """LAG 和 LEAD 按观测序列取值。缺失的报告日不构成一个零值事件。"""
    scope = cols.scope
    if cols.tail or not re.search(_ROLLUP, scope):
        return
    dims = {
        "city_code": ("城市", r"城市(?:代码|编码)"),
        "category_id": ("类目|品类", r"(?:品类|类目)(?:ID|编号)"),
    }
    matches = [d for d, (word, _) in dims.items() if re.search(word, scope)]
    if len(matches) != 1:
        return
    key = matches[0]
    name, label = dims[key]
    if not (
        re.search(rf"(?:每个?|每座|各|按)(?:{name})", scope)
        and re.search(rf"(?:按|以){_TIME}(?:先后|排序|升序|从早到晚)", scope, re.I)
        and re.search(rf"{_PREV}.{{0,6}}{_NEXT}|{_NEXT}.{{0,6}}{_PREV}", scope)
        and re.search(
            r"(?:没|无)(?:有)?(?:出|发|上报)?日报.{0,7}跳过|(?:前后|相邻).{0,4}(?:有日报|有记录)|(?:出|有)日报时",
            scope,
        )
    ):
        return
    if not (re.search("没有|缺少|缺了|缺任", scope) and re.search("不算|不列|不要|不参与", scope)):
        return
    if re.search(
        "月末|日历|自然日|补零|降序|反序|倒序|或高于|或低于|只列|只留|仅列|省|城市名|类目名|比较前|其中一个|任一.{0,5}(?:即可|就算)|[0-9]",
        scope,
    ):
        return
    # 只消去与前后两项直接相关的比较，拒绝把额外的准入门槛也解释成窗口比较。
    target = re.search(rf"({_CMP})(?=(?:{_PREV}|{_NEXT}))", scope)
    if not target or re.search(rf"{_CMP}|[<>=]", scope[: target.start()] + scope[target.end() :]):
        return
    op = _COMPARATORS[target[1]]
    if op == "=" or not re.search(
        rf"(?:{_PREV}|{_NEXT})(?:和|与|及|、)(?:{_PREV}|{_NEXT})", scope[target.end() :]
    ):
        return
    fields = []
    markers = {"previous_value": _PREV, "current_value": _NOW, "next_value": _NEXT}
    metrics = set()
    for term in cols.items:
        if re.fullmatch(label, term, re.I):
            fields.append(key)
        elif re.fullmatch(rf"(?:{_NOW})?(?:{_TIME})", term, re.I):
            fields.append("report_day")
        else:
            tagged = [(k, m.end()) for k, word in markers.items() if (m := re.match(word, term))]
            if len(tagged) != 1:
                return
            tag, offset = tagged[0]
            metric = _field(term[offset:].removeprefix("的"))
            if not metric:
                return
            fields.append(tag)
            metrics.add(metric)
    if (
        not {key, "report_day"} <= set(fields)
        or len(fields) != len(set(fields))
        or len(metrics) != 1
    ):
        return
    field = metrics.pop()
    if not re.search(_DAY_METRICS[field], scope) or any(
        re.search(p, scope) for k, p in _DAY_METRICS.items() if k != field
    ):
        return
    fact = catalog.table(
        *dict.fromkeys((key, "dt", "order_cnt", field)), exclude=("user_id", "goods_id")
    )
    by, day, value = fact[key], fact["dt"], fact[field]
    layer = Layer(
        fact,
        {
            key: by,
            "report_day": day,
            "current_value": value,
            "previous_value": over(f"LAG({value},1)", (by,), (day,)),
            "next_value": over(f"LEAD({value},1)", (by,), (day,)),
        },
        label="按实体和实际报告日期取相邻记录，首尾缺失时保留空值",
    )
    return layer.filter_rows(
        "series",
        fields,
        f"current_value{op}previous_value",
        f"current_value{op}next_value",
        label="在外层同时比较相邻两期，缺少任一侧的记录不入选",
    )


@dataclass(frozen=True)
class Ratio:
    numerator: str
    denominator: str

    @classmethod
    def parse(cls, label):
        # 仅处理两个可加量的合计之比，逐行比例平均不满足此口径。
        label = re.sub(r"(?:全省|省内|全市|当日|当期|当天|本日|总计|合计|之和|总和)", "", label)
        pair = re.fullmatch(r"(.+?)(?:占|除以)(.+?)的?(?:小数)?(?:比重|占比|比例|结果|比率)", label)
        if not pair:
            return
        a, b = map(_field, pair.groups())
        if a and b and a != b:
            return cls(a, b)

    def expression(self, source):
        return f"1.0*SUM({source[self.numerator]})/NULLIF(SUM({source[self.denominator]}),0)"


def _report_groups(cols, catalog):
    """以日和上级区域为粒度，组资格按实际有报告的下级城市数判断。"""
    scope = cols.scope
    if not (
        re.search(_ROLLUP, scope)
        and "城市" in scope
        and re.search("省份?名|省份?编码|省份?代码", scope)
        and re.search("日期|按日|每天|每日|dt", scope, re.I)
    ):
        return
    if re.search(
        "排序|升序|降序|省外|跨省|不去重|没有|全部日期|仅有|全期|城市名|类目|买家|自然日|全站",
        scope,
    ):
        return
    bound = re.compile(
        rf"({_CMP})(?:有)?({_COUNT})(?:座|个)?(?:不同的?)?城市(?:有日报|有记录|上报|出日报)"
    )
    rules = bound.findall(scope)
    if len(rules) != 1 or re.search(rf"{_CMP}|[0-9><=]|不足|仅限|以上|以下", bound.sub("", scope)):
        return
    by = []
    measures = {}
    ratios = []
    for i, label in enumerate(cols.items):
        if re.fullmatch(r"省份?(?:名|名称|编码|代码)", label):
            dim = "province_name" if "名" in label else "province_code"
            if not re.search(r"省份?名" if "名" in label else r"省份?(?:编码|代码)", scope):
                return
            by.append(dim)
            measures[dim] = dim
        elif re.fullmatch(_TIME, label, re.I):
            by.append("dt")
            measures["dt"] = "dt"
        elif re.fullmatch(r"(?:出日报|上报|有日报|有记录|不同|去重)的?城市(?:数|数量)", label):
            measures["location_count"] = "city_code"
        elif ratio := Ratio.parse(label):
            ratios.append(ratio)
            measures[f"portion_{i}"] = ratio
        elif re.search("总额|合计|之和", label) and (
            metric := _field(re.sub("全省|当日|当天", "", label))
        ):
            measures[f"amount_{i}"] = metric
        else:
            return
    if len(ratios) != 1 or len(measures) != len(cols.items) or "dt" not in by or len(by) < 2:
        return
    if cols.tail:
        note = re.sub(r"(?:比例|比重|占比)(?:用|以)小数(?:表示)?[,]?", "", cols.tail)
        if note:
            m = re.fullmatch(
                r"(.+?)(?:为|是|等于)[0零]时?(?:记|填|留|返回|写)(?:NULL|空值|空)", note, re.I
            )
            if not m or (m[1] != "分母" and _field(m[1]) != ratios[0].denominator):
                return
    fact = catalog.table("city_code", "order_cnt", *by, exclude=("user_id", "goods_id"))
    count = f"COUNT(DISTINCT {fact['city_code']})"
    outputs = {}
    for alias, metric in measures.items():
        if isinstance(metric, Ratio):
            expr = metric.expression(fact)
        elif alias in by:
            expr = fact[metric]
        elif metric == "city_code":
            expr = count
        else:
            expr = f"SUM({fact[metric]})"
        outputs[alias] = expr
    comparison, n = rules[0]
    return Layer(
        fact,
        outputs,
        group=tuple(fact[k] for k in by),
        having=(count + _COMPARATORS[comparison] + str(number(n)),),
        label="在区域与日期分组后核验上报城市数，仅按请求输出合计或合计之比",
    )


def reports(cols, catalog):
    if re.search(_UNRESOLVED, cols.scope):
        return
    return _report_groups(cols, catalog) or _neighbors(cols, catalog)


@dataclass(frozen=True)
class GroupShare:
    """按主体先汇总每位成员的金额，再按主体计算人数与总额。"""

    count_op: str
    count: int
    fraction_op: str
    fraction: Decimal

    @classmethod
    def parse(cls, text):
        members = r"(?:不同的?|去重的?)?(?:买家|用户|客户|顾客)"
        requirement = re.compile(
            rf"({_CMP})(?:有)?({_COUNT})(?:名|个|位)?{members}(?:购买过|买过|下过单)?的?商品"
        )
        minimum = requirement.findall(text)
        if len(minimum) != 1:
            return
        op, size = minimum[0]
        text = requirement.sub("", text)
        factor = rf"(?:[一二三四五六七八九1-9]成|0[.][0-9]{{1,4}}|{PERCENT_RATE})"

        def value(s):
            if s.startswith("百分之"):
                return Decimal(number(s[3:])) / 100
            if s.endswith(("%", "％")):
                return Decimal(number(s[:-1])) / 100
            return Decimal(number(s[0])) / 10 if s.endswith("成") else Decimal(s)

        boundary = re.compile(rf"(?:正好|恰好|等于)({factor})(?:也算|也计入|也保留|不算|不计入)")
        equal = list(boundary.finditer(text))
        if len(equal) > 1:
            return
        text = boundary.sub("", text)
        payment = r"(?:总)?(?:支付|实付|付款)(?:金额|额|总额)"
        cutoff = re.compile(
            rf"{payment}占(?:该|这|同一|本|每)(?:款|个)?商品(?:全部买家的?)?{payment}的?(?:({_CMP})({factor})|({factor})(及以上|以上|以下|及以下))"
        )
        rates = cutoff.findall(text)
        if len(rates) != 1:
            return
        relation, num, postfix, sign = rates[0]
        direction = _COMPARATORS[relation] if relation else (">=" if sign.endswith("上") else "<=")
        rate = value(num or postfix)
        if not 0 < rate < 1 or (
            equal and (value(equal[0][1]) != rate or ("也" in equal[0][0]) != ("=" in direction))
        ):
            return
        if re.search(
            rf"{_CMP}|{factor}|[0-9]|[<>=]|(?:不|非)零|不足|正好|只有|恰好|以上|以下|至少|正数|为正|前几|前三|占",
            cutoff.sub("", text),
        ):
            return
        return cls(_COMPARATORS[op], number(size), direction, rate)

    def build(self, catalog, labels):
        orders = orders_source(catalog, "goods_id", "pay_amount")
        product, user = orders["goods_id"], orders["user_id"]
        participants = Layer(
            orders,
            {
                "item_key": product,
                "member_key": user,
                "member_amount": f"SUM({orders['pay_amount']})",
            },
            group=(product, user),
            label="先按商品和买家合并同一买家的多笔原始支付",
        )
        share = Layer(
            participants,
            {
                "item_key": "m.item_key",
                "member_key": "m.member_key",
                "member_amount": "m.member_amount",
                "group_amount": over("SUM(m.member_amount)", ("m.item_key",)),
                "group_count": over("COUNT(m.member_key)", ("m.item_key",)),
            },
            alias="m",
            label="以完整商品分区计算买家数及分母，不在单买家分组内判断商品资格",
        )
        expressions = {name: "s." + name for name in share.columns}
        joins = ()
        if "goods_name" in labels:
            products = catalog.table(
                "goods_id", "goods_name", exclude=("order_id", "user_id"), layer="ods"
            )
            shared_key(orders, products, "goods_id")
            expressions["goods_name"] = "g." + products["goods_name"]
            joins = (Join(products, "g", f"g.{products['goods_id']}=s.item_key"),)
        return Layer(
            share,
            {alias: expressions[alias] for alias in labels},
            alias="s",
            joins=joins,
            where=(
                f"s.group_count{self.count_op}{self.count}",
                f"1.0*s.member_amount/NULLIF(s.group_amount,0){self.fraction_op}{self.fraction}",
            ),
            label="在外层同时核验人数及个人支付占比，按需补充商品信息",
        )


def qualify_share(cols, catalog):
    scope = cols.scope
    if cols.tail or not re.search(RAW, scope) or not re.search(r"支付|付款|实付", scope):
        return
    if not re.search("累计|合计|汇总|总和|加总", scope) or not re.search("商品", scope):
        return
    if re.search(
        "退款|折扣|金额为|标价|性别|城市|类目|单笔|每笔|每单|分档|并列|最高|最低|平均|净额|净销售|单日|日期|时间|每月|每周|注册|最近|排除|忽略|剔除|不含|排序|升序|降序|保留前|第[一二三四五六七八九]|首单|复购|仅限|只算|购买次数|商品名为|指定|只买|累计订单数|近[一二两三四五六七八九十]|今年|去年|金额非零|全年|每日|每天|按天|单均|整数|买家占比|金额上限|仅保留首",
        scope,
    ):
        return
    share = GroupShare.parse(scope)
    if not share:
        return
    member = r"(?:买家|用户|客户|顾客)"
    fields = {
        "item_key": r"商品(?:ID|编号)",
        "goods_name": rf"(?:{ITEM_SOURCE})(?:中|里)?的?(?:商品)?名(?:称)?|商品名(?:称)?",
        "member_key": rf"{member}(?:ID|编号)",
        "group_count": rf"(?:商品)?(?:不同|去重)?{member}(?:总)?人数",
    }
    labels = []
    for term in cols.items:
        hits = [k for k, v in fields.items() if re.fullmatch(v, term, re.I)]
        if len(hits) == 1:
            labels.append(hits[0])
        else:
            total = r"(?:总(?:实付|支付|付款)额|(?:实付|支付|付款)(?:总额|(?:金额|额)(?:之和|合计|总和)))"
            entity = r"(?:该|这|本|同一)?(?:款|个)?商品"
            individual = rf"(?:该|这个|这位|各|每位)?(?:{member}|人|个人)"
            if re.fullmatch(rf"{individual}(?:购买|在|为|对)?(?:{entity}上?)?的?{total}", term):
                labels.append("member_amount")
            elif re.fullmatch(rf"{entity}(?:的?(?:全部|所有){member})?的?{total}", term):
                labels.append("group_amount")
            else:
                return
    if len(labels) != len(set(labels)) or not {
        "member_key",
        "item_key",
        "member_amount",
        "group_amount",
    } <= set(labels):
        return
    if "goods_name" in labels and not re.search(ITEM_SOURCE, scope + "".join(cols.items)):
        return
    return share.build(catalog, labels)
