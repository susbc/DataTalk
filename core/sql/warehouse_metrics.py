"""数仓度量的事件粒度、先后顺序和组内基准。只接受能证明范围的组合。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from ..chain.query_plan import QueryPlan
from .candidate_plan import Candidate, Catalog, Relation
from .relational import Join, Layer, conditional, over, number

# 时间键与明细键分开。订单日上可能有多张订单，流水上也可能有多次退款。
GROSS = r"(?:不(?:要)?(?:抵?扣(?:除|掉)?|考虑|减(?:去)?)|无须扣(?:除)?|无需扣(?:除)?)退款(?:金额)?"
_PAY = r"(?:支付|实付|付款)(?:总额|金额|额|数额)"
_BUYER = r"(?:用户|买家|会员|顾客|客户)"
_ORDER = r"订单(?:号|ID)"
_UNEXPLAINED = (
    r"大于|小于|不等|不低于|高于|超过|少于|多于|不高于|[><=]|日历|周末|近[一二两三四五六七八九十]"
    r"|改为|不按|不要|不用|不算|不计|截至|之前|以后|之后|排除|忽略|去掉|剔除|指定|只含|另给|带上|只选"
    r"|为正|非零|大盘|日报|排名|按月|每月|每年|按年|平均|省份|城市|性别|姓名|名称|退款额|退款金额|支付状态"
)


@dataclass(frozen=True)
class RankedRange:
    """先按时间键在实体内编号，再选前 N 个事件，最后验证实体资格。"""

    entity: str
    size: int
    order: tuple[str, ...]

    def aggregate(self, facts: Layer, results: dict[str, str], label: str) -> Layer:
        if self.size < 2 or self.entity not in facts.columns or not self.order:
            raise ValueError("需要实体、完整的顺序与非空的事件区间")
        ranked = Layer(
            facts,
            {
                **{key: f"d.{key}" for key in facts.columns},
                "position_no": over("ROW_NUMBER()", (f"d.{self.entity}",), self.order),
            },
            alias="d",
            label="按实体和事件先后编号",
        )
        return Layer(
            ranked,
            results,
            alias="s",
            where=(f"s.position_no <= {self.size}",),
            group=(f"s.{self.entity}",),
            having=(f"COUNT(*) = {self.size}",),
            label=label,
        )


@dataclass(frozen=True)
class OrderDifference:
    descending_key: bool
    previous_minus_last: bool

    @classmethod
    def parse(cls, text: str):
        """结算顺序只由创建时间、并列订单号决定。差的方向由减法两侧确定。"""
        text = re.sub(GROSS, "", text)
        # 将“最近一笔”“最新订单号”和相对先后形容词分开归一，避免改写最近数日等时段条件。
        text = re.sub(r"最近(?=[一1](?:张订单|笔|单))", "最新", text)
        text = re.sub(r"最新(?=订单(?:号|ID))", "最新一单", text)
        text = re.sub(r"(订单号|订单ID)越([大小])越([新晚])", r"\1\2的更\3", text)
        latest = r"(?:最后(?:的)?(?:一|1)|最新(?:的)?(?:一|1)|末)(?:张订单|笔订单|笔|单)"
        previous = r"(?:倒数第[二2]|前一|上一|上[一1]个)(?:张订单|笔订单|笔|单)"
        eligible = r"(?:只看|只列|只保留|仅看|只统计|仅统计)?(?:有)?(?:至少有?|不低于|最少)[两二2](?:单|笔(?:订单)?|张订单)"

        def has(p):
            return bool(re.search(p, text, re.I))

        if not (
            has(_BUYER + r"(?:ID|编号)")
            and has(eligible)
            and has(r"创建时间|下单时间")
            and has(r"(?:同(?:一)?(?:时刻|时间)|时间(?:相同|一样|一致|并列)|同秒|并列时)")
            and has(latest + r"的?" + _ORDER)
            and has(previous + r"的?" + _ORDER)
        ):
            return
        field = rf"的?{_PAY}"
        deduct = r"(?:减去?|扣掉|-)"
        forward = has(latest + field + deduct + previous + field)
        inverse = has(previous + field + deduct + latest + field)
        if forward == inverse:
            return
        # 以最新为第一笔，若题意是“编号小的在前”指正序时间线，反向时应取大号。
        big = rf"{_ORDER}(?:较|更)?大(?:的)?(?:算|为|视为)?(?:更|较|最)?(?:晚|新|靠后)|{_ORDER}(?:较|更)?小的?(?:更早|在前)"
        small = rf"{_ORDER}(?:较|更)?小(?:的)?(?:算|为|视为)?(?:更|较|最)?(?:晚|新|靠后)|{_ORDER}(?:较|更)?大的?(?:更早|在前)"
        if has(big) == has(small):
            return
        rest = re.sub(rf"{eligible}|{latest}|{previous}|(?:最新|最后)[两二2](?:张|笔|单)", "", text)
        if re.search(
            _UNEXPLAINED
            + r"|退款|净额|绝对值|绝对差|累计|总额|总和|合计|商品|类目|订单日期|下单日|dt|升序|降序|只看|只保留|只列|至少|最多|[0-9]|同日|最早|倒数|第[一二三四五六七八九十]",
            rest,
            re.I,
        ):
            return
        return cls(has(big), inverse)

    def build(self, orders: Relation) -> Layer:
        base = Layer(
            orders,
            {k: orders[k] for k in ("user_id", "create_time", "order_id", "pay_amount")},
            label="订单明细按创建时刻与订单号共同确定顺序",
        )
        order = ("d.create_time DESC", "d.order_id " + ("DESC" if self.descending_key else "ASC"))

        def at(field, position):
            return f"MAX({conditional(f's.position_no={position}', f's.{field}', 'NULL')})"

        a, b = (2, 1) if self.previous_minus_last else (1, 2)
        return RankedRange("user_id", 2, order).aggregate(
            base,
            {
                "user_id": "s.user_id",
                "last_order": at("order_id", 1),
                "previous_order": at("order_id", 2),
                "amount_change": f"{at('pay_amount', a)} - {at('pay_amount', b)}",
            },
            "只对至少下过两单的买家比较末两笔订单的支付金额",
        )


@dataclass(frozen=True)
class RefundTiming:
    """按订单取一个退款事件；分母只含有退款事件的订单，分组可再绑定商品属性。"""

    dimension: str
    latest: bool
    use_time: bool

    @classmethod
    def parse(cls, text):
        def has(p):
            return bool(re.search(p, text, re.I))

        # 「多笔只算一次」限定统计单位，不能误作每单至少退款两次的准入条件。
        text = re.sub(
            r"(?:一单|同一(?:张|笔)?订单)(?:有|发生)?(?:多笔|多次)退款(?:也|仍)?只(?:算|计)(?:一单|一次|一笔)",
            "每单只算一次",
            text,
        )
        text = re.sub("退款订单总数", "退款订单数", text)
        text = re.sub(r"后一个(?:数量|数字)占前一个(?:数量|数字)", "后者占前者", text)
        dimensions = [
            k
            for p, k in (
                (r"(?:类目|品类)(?:ID|编号)", "category_id"),
                (r"商品(?:ID|编号)", "goods_id"),
                (_BUYER + r"(?:ID|编号)", "user_id"),
            )
            if has(p)
        ]
        if len(dimensions) != 1:
            return
        earliest = has(
            r"(?:首次|第一次|最早(?:的一次)?|首笔|第一笔)(?:的)?退款|退款[^,。]{0,6}最早"
        )
        latest = has(r"(?:末次|最后(?:一次|一笔)?|最晚(?:的一次)?)(?:的)?退款|退款[^,。]{0,6}最晚")
        if earliest == latest:
            return
        date_count = len(re.findall(r"dt", text, re.I))
        time_fields = has(r"创建时间|下单时间") and has(r"退款时间")
        if (
            time_fields
            and date_count
            or not time_fields
            and (date_count < 2 or has("创建时间|下单时间|退款时间"))
        ):
            return
        if not (
            has(
                r"(?:仅看|只看|只算|仅统计|只统计|仅考虑|限定|只考虑)(?:有|产生|发生|出现)(?:过)?(?:了)?退款"
            )
            and has(r"退款(?:流水|记录|明细|表)")
            and has(
                r"下单(?:当[天日]|同日)|同日退款|下单日.{0,4}(?:相同|一致)|下单在?同一天|退款日等于下单日"
            )
            and has(
                r"每(?:张|个|笔)?订单.{0,5}(?:一次|一笔|一遍)|每单.{0,4}(?:一次|一笔|一遍)|订单(?:号|ID)?去重"
            )
            and len(re.findall(r"订单(?:数|量|笔数)", text)) == 2
            and has(r"占比|比例|比率")
            and has("小数")
            and not has(
                _UNEXPLAINED
                + r"|所有订单|全部订单|无退款|没[有过]*退款|未退款|非当天|非当日|不在|付款|支付|金额|去除|保留所有|升序|降序|排序|排在|前[一二三四五六七八九十]|[0-9]|至少|两次|多次|多笔|每笔退款|先后|不同日|前者占后者|前一个数量占后一个|前者除以后者"
            )
        ):
            return
        return cls(dimensions[0], latest, time_fields)

    def build(self, orders: Relation, refunds: Relation, items: Relation | None) -> Layer:
        def day(t, alias, field):
            if self.use_time:
                return f"SUBSTR({alias}.{t[field]},1,10)"
            return f"{alias}.{t['dt']}"

        rday = day(refunds, "r", "refund_time")
        order_day = day(orders, "o", "create_time")
        first = Layer(
            refunds,
            {
                "purchase_key": f"r.{refunds['order_id']}",
                "event_day": f"{'MAX' if self.latest else 'MIN'}({rday})",
            },
            alias="r",
            group=(f"r.{refunds['order_id']}",),
            label="按订单选择" + ("最晚" if self.latest else "最早") + "退款日期",
        )
        joins = [Join(first, "f", f"o.{orders['order_id']}=f.purchase_key")]
        if items:
            joins.append(Join(items, "g", f"o.{orders['goods_id']}=g.{items['goods_id']}"))
            key = f"g.{items[self.dimension]}"
        else:
            key = f"o.{orders[self.dimension]}"
        matched = f"SUM({conditional(f'f.event_day={order_day}')})"
        return Layer(
            orders,
            {
                self.dimension: key,
                "refunded_orders": "COUNT(*)",
                "same_day_orders": matched,
                "share_value": f"1.0*{matched}/NULLIF(COUNT(*),0)",
            },
            alias="o",
            joins=tuple(joins),
            group=(key,),
            label="按退款订单计数，在同一分母上计算当日退款订单的占比",
        )


_DAY_METRICS = {
    "order_cnt": r"订单(?:数|量|笔数)|下单量",
    "pay_amount": _PAY,
    "net_sales_amount": r"净销售(?:总)?额|净额",
    "refund_amount": r"退款(?:总额|金额|额)",
}
_RELATIONS = {
    "不低于": ">=",
    "不小于": ">=",
    "至少": ">=",
    "不高于": "<=",
    "不超过": "<=",
    "不大于": "<=",
    "大于": ">",
    "高于": ">",
    "超过": ">",
    "多于": ">",
    "低于": "<",
    "小于": "<",
    "少于": "<",
}


@dataclass(frozen=True)
class DailyComparison:
    """用于判定日期的日均度量，与入选日上要累计的度量分别绑定。"""

    baseline: str
    operator: str
    total: str

    @classmethod
    def parse(cls, text: str, scope: str):
        def has(p):
            return bool(re.search(p, text))

        if not (
            has(rf"(?:该|本|这个|此|各|每个|每座){scope}|自身|自己")
            and has(r"(?:有日报|有记录|出日报|上报)(?:的)?(?:日期|日子|统计日)")
            and has(r"(?:日报|有记录|出日报|上报)(?:的)?天数")
            and has(r"(?:没有|无).{0,16}(?:也|仍)(?:要)?(?:列|显示|保留|返回)")
            and has(r"(?:用|记|填|补|写|为)[0零]")
        ):
            return
        choice = "|".join(_RELATIONS)
        comparisons = re.findall(choice, text)
        directions = {_RELATIONS[x] for x in comparisons}
        if len(directions) != 1:
            return
        op = next(iter(directions))
        terms = [word for word in _RELATIONS if _RELATIONS[word] == op]
        relation = "(?:" + "|".join(terms) + ")"
        mean = r"(?:日均|每天平均|平均每日|每日平均)"
        base = []
        totals = []
        for field, pattern in _DAY_METRICS.items():
            # 只在同一分句内匹配基准，不把说明其他度量的均值用作分母。
            local = rf"(?:{pattern}){relation}[^,。;!?]{{0,20}}{mean}(?:{pattern})"
            if has(local):
                base.append(field)
            if has(
                rf"(?:{pattern})(?:合计|总和|累计|之和|汇总|加总)|(?:累计|汇总|加总|合计)(?:的)?(?:{pattern})"
            ):
                totals.append(field)
        if len(base) != 1 or len(totals) != 1:
            return
        special = "(?:高销量|高单量|达标)" if op.startswith(">") else "(?:低销量|低单量|达标)"
        marker = rf"(?:{special}|{relation}{mean})"
        selected = r"(?:的?(?:日子|日期|天|日))?的?"
        if not (
            has(rf"{marker}{selected}天数")
            and has(rf"{marker}{selected}(?:累计|汇总|加总|合计)?(?:{_DAY_METRICS[totals[0]]})")
        ):
            return
        rest = re.sub(
            rf"{relation}{mean}|{relation}(?=[^,。;!?]{{0,20}}{mean})|(?:用|记|填|补|写|为)[0零]",
            "",
            text,
        )
        if re.search(rf"{choice}|等于|不含|不包括|[><=]|\d", rest):
            return
        return cls(base[0], op, totals[0])


# 同名的“订单数”在订单表是行计数，在日报和用户表是可加列。
# 只有明确来源、外层分组和所有投影都能逐项解释时才独立生成。
_DIMENSIONS = {
    "city_code": ("城市(?:编码|代码)", "城市"),
    "category_id": ("(?:类目|品类)(?:ID|编号)", "类目|品类"),
    "goods_id": ("商品(?:ID|编号)", "商品"),
    "user_id": (_BUYER + "(?:ID|编号)", _BUYER),
}
_ROW_COUNT = {
    "report": r"(?:有记录的?|有日报的?|日报|统计|上报|总)?天数",
    "users": r"(?:用户|客户|买家)(?:总)?(?:人数|数)|(?:总)?人数",
    "orders": r"(?:订单|下单)(?:总)?(?:数|量|笔数)|(?:总)?单数",
}
_COLUMNS = {
    "report": _DAY_METRICS,
    "users": {
        "total_order_cnt": r"累计(?:订单数|订单量|下单次数)",
        "total_pay_amount": r"累计(?:支付|付款|实付)(?:金额|额)",
        "total_net_amount": r"累计(?:净销售额|净额)",
    },
    "orders": {"pay_amount": _PAY},
}
_GROUP_COMPARE = {**_RELATIONS, "等于": "=", "为": "=", "不少于": ">=", "至多": "<="}
_SUFFIX = r"(?:其中|这部分|这批|这些|后者|其)?(?:所占的?)?(?:占比|比例|比重)"
_AGGREGATION = {
    "平均": "AVG",
    "最高": "MAX",
    "最大": "MAX",
    "最低": "MIN",
    "最小": "MIN",
    "合计": "SUM",
    "总和": "SUM",
    "总额": "SUM",
    "之和": "SUM",
    "汇总": "SUM",
    "均值": "AVG",
    "加总": "SUM",
}


def _measure(term: str, source: Relation, grain: str) -> tuple[str | None, str | None]:
    """单列解析。返回聚合及该聚合的局部条件，禁止将条件下推到总体。"""
    count = _ROW_COUNT[grain]
    if re.fullmatch(count, term):
        return "COUNT(*)", None
    if grain == "report" and re.fullmatch(r"订单总(?:数|量|笔数)", term):
        return f"SUM({source['order_cnt']})", None
    if grain == "orders":
        for key, word in (("goods_id", "商品"), ("user_id", _BUYER)):
            if re.fullmatch(rf"(?:去重|不同的?){word}(?:总)?(?:人数|数|数量)", term):
                return f"COUNT(DISTINCT {source[key]})", None
    mappings = _COLUMNS[grain]
    choices = "|".join(sorted(_GROUP_COMPARE, key=len, reverse=True))
    aggregates = "|".join(_AGGREGATION)
    for key, pattern in mappings.items():
        field = f"(?:{pattern})"
        condition = re.fullmatch(
            rf"{field}(?:({choices})([0-9]{{1,9}}(?:[.]\d{{1,4}})?)元?|(为正|为负|非零|为零))的?({count}|占比|比例|比重)",
            term,
        )
        if condition:
            if "总额" in term or ("元" in term and key.endswith("cnt")):
                return None, None
            if condition[3]:
                comparison = {"为正": ">0", "为负": "<0", "非零": "<>0", "为零": "=0"}[condition[3]]
            else:
                comparison = _GROUP_COMPARE[condition[1]] + condition[2]
            selected = conditional(source[key] + comparison)
            amount = f"SUM({selected})"
            if re.fullmatch(count, condition[4]):
                return amount, amount
            return _share(amount), amount
        agg = re.fullmatch(rf"({aggregates})(?:的)?{field}|{field}(?:的)?({aggregates})", term)
        if agg:
            op = _AGGREGATION[agg[1] or agg[2]]
            return f"{op}({source[key]})", None
        if grain != "users" and re.fullmatch(field, term) and "总额" in term:
            return f"SUM({source[key]})", None
    return None, None


def _share(amount):
    return f"1.0*{amount}/NULLIF(COUNT(*),0)"


def _population(text: str) -> tuple[str, tuple[str, ...]]:
    """用户汇总中每行代表一名买家。先提取城市的整体人数限制，再分析列内子集。"""
    if not re.search(r"(?:用户|买家|客户)购买(?:汇总|统计)", text):
        return text, ()
    size = r"[1-9][0-9]{0,4}|[一二两三四五六七八九十]"
    group = re.compile(
        rf"(?:先)?(?:挑出|选出|仅看|只看|只保留|保留)?(至少|不少于|超过|多于|至多|不超过|少于)(?:有)?"
        rf"({size})(?:位|名|个)?(?:买家|用户|人(?:买过东西|买过商品|下过单))的城市"
    )
    rules = group.findall(text)
    if len(rules) != 1:
        return text, ()
    op, n = rules[0]
    text = group.sub("按城市", text).replace("。每", ",每")
    text = re.sub(r"[,、]再加上", "、", text)
    # 只认全体买家支付合计的说明，不能让子集条件充当全组门槛。
    if re.search(
        r"(?:全体|所有|全部)(?:用户|买家)的?累计(?:支付|实付)(?:额|金额)的?(?:合计|总和)", text
    ):
        text = re.sub(
            r",(?:累计)?净额为[零0]的(?:买家|用户)也(?:要)?(?:计入|算进)(?:支付|实付)总额(?=[。?]?$)",
            "",
            text,
        )
    return text, (f"COUNT(*){_GROUP_COMPARE[op]}{number(n)}",)


def grouped_measures(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    """组合实体、可加度量、条件计数及份额。多来源、隐含筛选和额外列退回模型。"""
    text, having = _population(plan.text)
    parts = re.fullmatch(
        r"([^。;!?]{1,60}?)(?:列出|输出|返回|给出|展示|列明|给我)[:]?([^。;!?]+?)(?:[。;,](?:占比|比例|比重)(?:用|以)?小数(?:表示)?)?[。?]?",
        text,
        re.I,
    )
    if not parts:
        return
    title, body = parts.groups()
    # 对按列列举的问句只接受范围说明和分组说明；所有条件都必须落到某个指标。
    sources = {
        "report": r"销售日报|销售日表|每日销售汇总",
        "users": r"(?:用户|买家|客户)购买(?:汇总|统计)表?",
        "orders": r"原始订单表?|订单原表|订单流水|订单表",
    }
    names = [k for k, v in sources.items() if re.search(v, title)]
    if len(names) != 1:
        return
    grain = names[0]
    items = re.split(r"、|,|以及|及(?!以上)|与|(?<!总)(?<!之)和(?!计)", body)
    if not 2 <= len(items) <= 6 or any(not i for i in items):
        return
    # 月度分组只能和明确的日键搭配。用户累计汇总没有可相加的逐日快照。
    month = r"(?:年月|自然月|月份)(?:\(YYYY-MM\))?"
    month_index = next(
        (i for i, col in enumerate(items[:2]) if re.fullmatch(month, col, re.I)), None
    )
    if month_index is not None:
        if (
            grain == "users"
            or len(items) < 3
            or not re.search("按月|每月|自然月|月份|逐月|年月", title)
        ):
            return
        if grain == "orders" and not re.search(r"dt|下单日|订单日", title, re.I):
            return
        items.pop(month_index)
        title = re.sub(
            r"(?:按|每|逐)?(?:自然月|月份|年月|月)|(?:下单|订单|统计)日期?|dt|和|与|、",
            "",
            title,
            flags=re.I,
        )
    dim = next(
        (key for key, (word, _) in _DIMENSIONS.items() if re.fullmatch(word, items[0], re.I)), None
    )
    if (
        dim
        not in {
            "report": ("city_code", "category_id"),
            "users": ("city_code",),
            "orders": ("goods_id", "user_id"),
        }[grain]
    ):
        return
    dimension = _DIMENSIONS[dim][1]
    rest = re.sub(sources[grain], "", title)
    if not re.search(rf"(?:按|各|分|每|逐)(?:个|位|种|座|名)?(?:{dimension})", rest):
        return
    rest = re.sub(dimension, "", rest)
    if not re.fullmatch(
        r"(?:按|各|分|每|逐|个|位|种|座|名|看|全期|根据|使用|用|从|在|以|请|对|做|中|的|里|数据|记录|编码|ID|编号|代码|汇总|统计|分别|分组|为单位|一行|所有日期|全部日期|,)*",
        rest,
        re.I,
    ):
        return
    if grain == "orders":
        source = catalog.table(
            "order_id", "user_id", "goods_id", "pay_amount", exclude=("refund_amount",), layer="ods"
        )
    elif grain == "users":
        source = catalog.table(
            "user_id",
            dim,
            "total_pay_amount",
            "total_net_amount",
            exclude=("order_id", "stat_date"),
        )
    else:
        source = catalog.table(dim, "dt", "order_cnt", exclude=("user_id", "goods_id"))
    groups = [(dim, source[dim])]
    if month_index is not None:
        groups.insert(month_index, ("month_key", f"SUBSTR({source['dt']},1,7)"))
    cols = dict(groups)
    subset = set()
    for i, raw in enumerate(items[1:], 1):
        term = re.sub(r"^其中", "", raw)
        if grain == "users":
            term = re.sub(r"^(?:全体|全部|所有)(?=买家数|用户数|人数)", "", term)
            term = re.sub(r"^(?:全体|全部|所有)(?:用户|买家)的?(?=累计)", "", term)
        if re.fullmatch(_SUFFIX, term) and len(subset) == 1:
            expr = _share(next(iter(subset)))
        else:
            expr, local = _measure(term, source, grain)
            if local:
                subset.add(local)
        if not expr or expr in cols.values():
            return
        cols[f"metric_{i}"] = expr
    if subset and any("/" in expr for expr in cols.values()) and "COUNT(*)" not in cols.values():
        return
    return Layer(
        source,
        cols,
        group=tuple(expr for _, expr in groups),
        having=having,
        label="按来源确定行粒度，在每个度量内独立计算筛选和占比",
    ).candidate("逐项绑定输出字段，行计数与预聚合列分别计算，分母保留全部对象。")
