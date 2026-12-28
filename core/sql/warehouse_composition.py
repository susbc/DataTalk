"""把明细范围、分组层次与每个投影的计算分开绑定。未解释的输出或限制不编译。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
import re

from sqlglot import exp

from ..chain.query_plan import QueryPlan
from .candidate_plan import Catalog, Relation
from .relational import Layer, conditional, over, number
from .warehouse_layers import RAW, orders_source, refunds_source
from .warehouse_scopes import reports, qualify_share
from .warehouse_metrics import GROSS, _AGGREGATION, _COLUMNS, _GROUP_COMPARE

_BUYER = r"(?:买家|用户|客户|顾客)"
_KEY = {
    "goods_id": r"商品(?:ID|编号)",
    "category_id": r"(?:类目|品类)(?:ID|编号)",
    "city_code": r"城市(?:编码|代码)",
    "order_id": r"订单(?:ID|编号|号)",
    "user_id": _BUYER + r"(?:ID|编号)",
    "refund_id": r"退款(?:单)?(?:ID|编号|号)",
    "dt": r"dt|日期|统计日期",
}
_MONEY = {
    "pay_amount": r"(?:支付|实付|付款)(?:金额|额|总额)",
    "net_sales_amount": r"净销售(?:总)?额|净额",
    "refund_amount": r"退款(?:金额|额|总额)",
}
_GROUPS = r"上周|季度|年度|本月|昨天|最近|近[一二两三四五六七八九十]|今年|去年|去年同期|时间范围"
_UNBOUND = (
    r"状态|成功|失败|取消|剔除|排除|过滤|去掉|不含|忽略|只限|仅限|仅看|只看|只算|"
    r"只统计|不计|不用|未付|不算|不按|不看|不分|不要|不列|百分|绝对值|截取|四舍五入|限定|限于|除外|不参与|不超过|"
    r"额外|另外|再加|附带|还要|同时输出|并列都|只取前|是否|人民币|美元|币种|单独列|限[定制]|为空|非空|大盘以外|不包括|以.+开头|[><=]|"
    r"大于|小于|至少|最多|最少|不少|超过|少于|高于|低于|正数|为正|非零|不为零|等于|为零|为0|不为空|[1-9]"
)
_LINE = r"[。;!?]"
_SEP = r"、|,?(?:还有|以及|及|与)|(?<!总)(?<!之)和(?!计)"
_DIRECTIONS = {
    "升序": "",
    "降序": " DESC",
    "从低到高": "",
    "从高到低": " DESC",
    "从大到小": " DESC",
    "从多到少": " DESC",
    "从小到大": "",
    "从少到多": "",
    "小的在前": "",
    "小的放前面": "",
    "大的放前面": " DESC",
    "低的在前": "",
    "大的在前": " DESC",
    "高的在前": " DESC",
}
_DIR = "|".join(_DIRECTIONS)


def _one(label, mapping):
    fields = [key for key, pat in mapping.items() if re.fullmatch(pat, label, re.I)]
    return fields[0] if len(fields) == 1 else None


@dataclass(frozen=True)
class Columns:
    """分离列清单、主题及尾部约束，保持用户指定的列序。"""

    scope: str
    items: tuple[str, ...]
    tail: str

    @classmethod
    def parse(cls, text: str):
        markers = list(
            re.finditer(
                r"列出|给我|给出|输出|返回(?!空|NULL|零|0)|展示|列(?=城市|用户|商品|类目|订单)",
                text,
            )
        )
        # 也接受以“要 N 项”引出的清单，实际投影和声明宽度必须相等。
        size = re.search(r"(?:要|共|给)([二两三四五六七2-7])(?:项|列|个字段)[,:]", text)
        if len(markers) != 1 and (markers or not size):
            return
        marker = markers[0] if markers else size
        body = re.sub(",(?=还有|以及|及|和|与)", "", text[marker.end() :].lstrip(":"))
        parts = re.split(_LINE + "|,", body, maxsplit=1)
        items = tuple(re.split(_SEP, parts[0]))
        if size and number(size[1]) != len(items):
            return
        if not 2 <= len(items) <= 7 or len(set(items)) != len(items) or not all(items):
            return
        tail = parts[1].strip("。;!,?") if len(parts) == 2 else ""
        return cls(text[: marker.start()], items, tail)


def _aggregate(term, measures):
    """限定为一个字段、一个运算，避免把单笔均值解释成按订单汇总后的均值。"""
    term = re.sub(r"单笔|每笔|每单|每天|当日|单日", "", term).replace("日均", "平均")
    matched = [op for word, op in _AGGREGATION.items() if word in term]
    if len(set(matched)) != 1:
        return None
    # 去掉「总额」时保留「额」，使金额字段仍可按名称定位。
    key = _one(re.sub("|".join(_AGGREGATION) + "|的", "", term.replace("总额", "额")), measures)
    return (key, matched[0]) if key else None


# 否定“含零及负值”是严格正下界，不能把单独排除负数也归成严格正数。
POSITIVE_ONLY = (
    r"(?:[零0]元?(?:及|和|、|与)负(?:数|值|金额)|负(?:数|值|金额)(?:及|和|、|与)[零0]元?|非正(?:数|金额))"
    r"(?:均|都|一律)?(?:不要|不计|剔除|排除|不算)"
)


def _sort_labels(tail, mapping, fields, amount=None):
    """排序主键和并列键既可出现在列清单之前，也可在清单之后。"""
    order = []
    if not tail:
        return order
    for part in re.split("[,、]", tail):
        match = re.fullmatch(
            rf"(同额|金额相同|相同时|再|然后)?(?:时)?按?(.+?)({_DIR})(?:排|排列|排序)?", part
        )
        if not match or (match[1] and not order):
            return
        key = amount if match[2] == "金额" else _one(match[2], mapping)
        if not key or key not in fields or key in dict(order):
            return
        order.append((key, _DIRECTIONS[match[3]]))
    return order


def _range_conditions(scope, amount):
    positive = re.findall(POSITIVE_ONLY, scope)
    if len(positive) > 1:
        return
    scope = re.sub(POSITIVE_ONLY, "", scope).replace("不到", "低于")
    operators = "|".join(sorted(_GROUP_COMPARE, key=len, reverse=True))
    quantity = r"([0-9]{1,10}(?:[.][0-9]{1,4})?)元?"
    limit = rf"({operators}){quantity}"
    term = rf"(?:{amount})(?:要|需)?{limit}(?:(?:且|并且|并|同时|,且)(?:{amount})?{limit})?"
    hits = list(re.finditer(term, scope))
    if len(hits) != 1:
        return
    m = hits[0]
    rest = scope[: m.start()] + scope[m.end() :]
    if re.search(_DIR, rest) or re.search(
        r"\d|或|非|不|仅含|折|价格|净额|最近|每个|每位|按照|排序|合计|累计|省份|城市|姓名|性别|类目|商品名|[正负]数"
        r"|最大|最小|平均|前[一二三四五六七八九十]|以上|以下|订单号|商品ID|用户ID|创建时间|以.+开头|去重|仅取|每笔只|"
        + _UNBOUND,
        rest,
    ):
        return
    constraints = [(_GROUP_COMPARE[m[1]], m[2])]
    if m[3]:
        constraints.append((_GROUP_COMPARE[m[3]], m[4]))
        lower = next((n for op, n in constraints if op.startswith(">")), None)
        upper = next((n for op, n in constraints if op.startswith("<")), None)
        if not lower or not upper or Decimal(lower) >= Decimal(upper):
            return
    if positive:
        if (
            len(constraints) != 1
            or not constraints[0][0].startswith("<")
            or Decimal(constraints[0][1]) <= 0
        ):
            return
        constraints.append((">", "0"))
    return constraints


@dataclass(frozen=True)
class Event:
    """同一单的退款可以有多笔。明确事件类型后才能确定主键、列、时间和计数单位。"""

    source: str
    primary: str
    amount: str
    keys: tuple[str, ...]
    count: str

    def bind(self, catalog: Catalog) -> Relation:
        return (
            refunds_source(catalog)
            if self.primary == "refund_id"
            else orders_source(catalog, "pay_amount")
        )

    @classmethod
    def parse(cls, scope):
        refund_source = r"退款流水|退款记录|退款明细"
        refund = bool(re.search(refund_source, scope))
        if refund == bool(re.search(RAW, scope)):
            return
        if refund:
            if re.search("支付|付款|实付|下单|购买|首笔|首次|末次|最后|最早|最晚", scope):
                return
            return cls(
                refund_source,
                "refund_id",
                "refund_amount",
                ("refund_id", "order_id", "dt"),
                r"退款(?:总)?(?:笔数|次数|数)",
            )
        if re.search("退款|售后|退货|净额|实际收款|首购|复购|首单|末单", scope):
            return
        return cls(
            RAW,
            "order_id",
            "pay_amount",
            ("order_id", "goods_id", "user_id", "dt"),
            r"订单(?:总)?(?:笔数|数|量)",
        )


def _detail_attributes(cols: Columns, catalog: Catalog):
    """将明细维度等值条件与行金额条件分开解析。只有带列名且定界清楚的值可作为字面量。"""
    if "订单明细" not in cols.scope or re.search(RAW + "|退款流水|用户档案|商品资料", cols.scope):
        return
    names = {"category_name": r"(?:品类|类目)名(?:称)?", "goods_name": r"商品名(?:称)?"}
    mapping = {**_KEY, **_MONEY, **names, "gender": r"性别(?:编码)?"}
    fields = [_one(x, mapping) for x in cols.items]
    if None in fields or "order_id" not in fields or len(set(fields)) != len(fields):
        return
    order = _sort_labels(cols.tail, mapping, fields)
    if order is None:
        return
    scope = cols.scope
    operator = r"(?:等于|为|是|取|=)"
    conditions = {}
    gender = re.compile(rf"性别(?:编码)?{operator}([FM])(?=$|[,、。且和并])")
    if code := gender.search(scope):
        scope = gender.sub("", scope, count=1)
        sex = code[1]
        conditions["gender"] = sex
        scope = re.sub(("女" if sex == "F" else "男") + r"(?:性|买家|用户)", "", scope)
    literal = r"[一-鿿A-Za-z0-9]{1,32}"
    for key, pattern in names.items():
        rule = re.compile(
            rf"{pattern}{operator}(?:“({literal})”|「({literal})」|'({literal})'|\"({literal})\")"
        )
        if m := rule.search(scope):
            conditions[key] = next(v for v in m.groups() if v)
            scope = rule.sub("", scope, count=1)
    if not conditions:
        return
    # 标题中允许复述已绑定的名称，其他自由文本、第二个值、范围或排除条件都交回模型。
    if re.search(
        "或者|除了|不含|不要|排除|没有|不是|不等于|非|不为|忽略|去掉|退款状态|排序|升序|降序|[^一-鿿A-Za-z0-9.,。;、]",
        scope,
    ):
        return
    predicates = []
    for key, field in _MONEY.items():
        if not re.search(field, scope):
            continue
        rule = re.compile(
            rf"({field})(?:等于|是|为|超过|低于|大于|小于|不超过|不少于|至少)([0-9]{{1,9}}(?:[.]\d{{1,4}})?)元?"
        )
        matches = list(rule.finditer(scope))
        if len(matches) != 1:
            return
        comparison = _range_conditions(matches[0][0].replace("是", "为"), field)
        if not comparison:
            return
        predicates.extend((key, op, n) for op, n in comparison)
        scope = rule.sub("", scope, count=1)
    for key in names:
        if key in conditions:
            scope = scope.replace(conditions[key], "", 1)
    if re.sub(
        r"订单明细表?|列出|列|看|查一下|查询|找出|筛出|只|请|想|从|按|用|取|买的|的|订单|所有|记录|里|中|且|并且|以及|和|[,、。;]",
        "",
        scope,
    ):
        return
    rows = catalog.table("order_id", "gender", "category_id", "net_sales_amount")
    where = [
        f"{rows[k]}={exp.Literal.string(v).sql(dialect='hive')}" for k, v in conditions.items()
    ]
    where.extend(rows[k] + op + n for k, op, n in predicates)
    return Layer(
        rows,
        {k: rows[k] for k in fields},
        where=where,
        order=tuple(rows[k] + direction for k, direction in order),
        label="在订单明细行上逐项绑定属性、金额和排序，保留原有订单粒度",
    )


def _detail(cols: Columns, catalog: Catalog):
    # 不扣退款限定金额来源，保留已退款订单。若还需按退款状态筛选则不能用此单表计划。
    event = Event.parse(cols.scope)
    if not event or re.search("同时|时间|下单日|同日|当日|次数|笔数|多次|只有", cols.scope):
        return
    mapping = {k: _KEY[k] for k in event.keys}
    mapping[event.amount] = _MONEY[event.amount]
    fields = [_one(term, mapping) for term in cols.items]
    if (
        not {event.primary, event.amount} <= set(fields)
        or None in fields
        or len(set(fields)) != len(fields)
    ):
        return
    scope = re.sub(event.source, "", cols.scope)
    tail = cols.tail
    if primary := re.search(
        rf"按((?:{mapping[event.amount]})|订单号|商品ID)({_DIR})(?:排序|排列)?[,。]?$", scope
    ):
        tail = primary[1] + primary[2] + ("," + tail if tail else "")
        scope = scope[: primary.start()]
    bounds = _range_conditions(scope, mapping[event.amount])
    if not bounds:
        return
    order = _sort_labels(tail, mapping, fields, event.amount)
    if order is None:
        return
    rows = event.bind(catalog)
    return Layer(
        rows,
        {k: rows[k] for k in fields},
        where=tuple(rows[event.amount] + op + n for op, n in bounds),
        order=tuple(rows[k] + direction for k, direction in order),
        label="在原事件粒度上应用金额边界和明细排序，不按订单号合并或剔除记录",
    )


def _calendar(cols: Columns, catalog: Catalog):
    """按指定事件表中的日期对每条事件等权统计。"""
    scope = cols.scope
    event = Event.parse(scope)
    if not event or not re.search("dt", scope, re.I):
        return
    monthly = bool(re.search("自然月|每月|按月|月份|逐月", scope))
    daily = bool(re.search("每天|每日|按日|按天|逐日|自然日", scope))
    if monthly == daily:
        return
    if re.search(
        r"时间|先按|累计|净额|先汇总|单独分|关联|订单号|排名|分组内|按订单(?!表|原表|流水)|单均|排序|升序|降序|按商品|每个商品|按用户|城市|类目|性别|每日均|人均|平均每单|[0-9]",
        scope,
    ):
        return
    if cols.tail and not (
        event.primary == "refund_id"
        and re.fullmatch(
            r"(?:同一?订单(?:分多次退的|多次退款|分多笔退款),?)?(?:每笔|每次|逐笔)(?:退款)?(?:都|各|单独|分别)*(?:算|计数|统计)",
            cols.tail,
        )
    ):
        return
    rows = event.bind(catalog)
    period = f"SUBSTR({rows['dt']},1,7)" if monthly else rows["dt"]
    date_label = r"(?:年月|月份|自然月)(?:\(YYYY-MM\))?" if monthly else _KEY["dt"]
    distinct = {"order_id": "订单数|订单量", "user_id": "用户数|买家数", "goods_id": "商品数"}
    expressions = {}
    for i, term in enumerate(cols.items):
        if re.fullmatch(date_label, term, re.I):
            expressions["period_key"] = period
        elif re.fullmatch(event.count, term):
            expressions["event_count"] = "COUNT(*)"
        elif m := re.fullmatch("(?:去重|不同的?)(.+)", term):
            key = _one(m[1], distinct)
            if key not in event.keys:
                return
            expressions[key + "_count"] = f"COUNT(DISTINCT {rows[key]})"
        elif agg := _aggregate(term, {event.amount: _MONEY[event.amount] + "|金额"}):
            if re.search("日均|每天|当日|单日", term) or (
                event.primary == "refund_id" and "每单" in term
            ):
                return
            expressions[f"metric_{i}"] = f"{agg[1]}({rows[event.amount]})"
        else:
            return
    if "period_key" not in expressions or len(set(expressions.values())) != len(cols.items):
        return
    if re.search("不同|去重", scope) and not any("DISTINCT" in v for v in expressions.values()):
        return
    return Layer(
        rows,
        expressions,
        group=(period,),
        label="以事件日期确定统计周期，独立计算记录数、去重主体数及单笔金额指标",
    )


@dataclass(frozen=True)
class Partition:
    """两个子集共享同一基础关系，分子及其分母分别停留在各自的子集内。"""

    rows: Layer
    conditions: tuple[str, str]
    subjects: tuple[str, str]
    measures: dict[str, str]
    count: str
    require_second: bool = False
    fill_absent: bool = False

    def reduce(self, dim, items):
        output = {dim: "s.entity_key"}
        values = []
        tags = []
        needed = {"entity_key", "subject_key"}
        for i, label in enumerate(items):
            if "减" in label:
                if i != 2 or i != len(items) - 1 or len(set(t[1] for t in tags)) != 1:
                    return
                delta = _difference(label, tags[0][0], tags[1][0], values, tags[0][1])
                if not delta:
                    return
                output["delta_value"] = delta
                continue
            term = re.sub(r"^(?:所有|全部|这些|其中|这批|各)", "", label)
            hits = [(j, m) for j, mark in enumerate(self.subjects) if (m := re.match(mark, term))]
            if len(hits) != 1:
                return
            j, mark = hits[0]
            term = re.sub(r"^(?:的|订单(?!数|量|笔数)的?)", "", term[mark.end() :])
            predicate = self.conditions[j]
            if re.fullmatch(self.count, term):
                value = f"SUM({conditional(predicate)})"
                metric = "count"
            elif agg := _aggregate(term, self.measures):
                name, op = agg
                needed.add(name)
                empty = "0" if op == "SUM" else "NULL"
                value = f"{op}({conditional(predicate, 's.' + name, empty)})"
                if self.fill_absent and op != "SUM":
                    value = f"COALESCE({value},0)"
                metric = agg
            else:
                return
            output[f"metric_{i}"] = value
            values.append(value)
            tags.append((self.subjects[j], metric))
        if len(set(values)) != len(values) or len({x[0] for x in tags}) != 2:
            return
        # 中间层不暴露未请求的其他金额字段。
        projection = {key: expr for key, expr in self.rows.columns.items() if key in needed}
        return Layer(
            replace(self.rows, columns=projection),
            output,
            alias="s",
            group=("s.entity_key",),
            having=(f"SUM({conditional(self.conditions[1])})>0",) if self.require_second else (),
            label="在同一组内分别计算子集数量、金额或均值，组准入条件在汇总后判断",
        )


def _difference(text, first, second, values, metric):
    """根据减法两侧的对象确定方向，不能只凭自然语言中字段出现的顺序。"""
    pair = re.fullmatch("(.+?)减(?:去)?(.+?)(?:的?差值?)?", text)
    if (
        not pair
        or text.count("减") != 1
        or re.search("绝对|比率|比例|除|占|[+*/]|排序|从小|从大|升序|降序|[0-9]", text)
    ):
        return
    # 求差两端若再次指明金额或数量，必须与已经绑定的两列相同。
    key, op = metric if isinstance(metric, tuple) else (metric, None)
    aliases = {
        **_MONEY,
        "buyer_cnt": "买家数|购买人数|买家人数|用户数|人数",
        "order_cnt": "订单数|订单量",
    }
    key = {"net_sales": "net_sales_amount"}.get(key, key)
    if key != "count" and any(re.search(p, text) for k, p in aliases.items() if k != key):
        return
    if re.search("均价|平均|均值", text) and op != "AVG":
        return
    a, b = (re.sub("^(?:其中|各|所有|全部)", "", word) for word in pair.groups())

    def which(word):
        return _one(word, {0: rf"前者|(?:{first}).*", 1: rf"后者|(?:{second}).*"})

    x, y = which(a), which(b)
    if {x, y} == {0, 1}:
        return values[x] + " - " + values[y]


def _preserve_singletons(tail):
    """未复购用户仍保留。空子集的计数为零，均值为空，两个约束可以任一顺序出现。"""
    clauses = [
        r"(?:首日|第一天)(?:多笔|有几笔|有多单|多单)(?:都归首日|全部算入|一起算|合并)",
        rf"(?:后来|后续|之后)?(?:没|没有|未)(?:再)?下单的?{_BUYER}?也(?:要)?(?:保留|列出)",
        r"(?:天数|次数)(?:写|填|补|记|为)[零0]",
        r"(?:平均值|均值|平均额)(?:留|为|写|填)(?:NULL|空值|空)",
    ]
    if not re.search(clauses[1], tail):
        return False
    return not re.sub(r"|".join(clauses) + r"|[,、。]", "", tail, flags=re.I)


def _subsets(cols: Columns, catalog: Catalog):
    dim = _one(cols.items[0], _KEY)
    scope = cols.scope
    if re.search("首购|首次购买", scope):
        scope = re.sub("按(创建时间|下单时间)(?:排好序|排序|正序排列)(?=[,。])", r"按\1", scope)
    if not dim or re.search(
        "排序|升序|降序|每月|按月|每周|只保留首|仅列首|只列首|额外|第二次|第二单|最近", scope
    ):
        return
    if re.search("订单明细|明细层", scope) and re.search("性别", scope):
        if dim not in ("category_id", "goods_id", "city_code") or re.search(
            "只列|都有|两性均|退款流水|原始订单|无订单|没有订单|未知性别|男女均|不含|限定|用户资料|用户档案|注册城市|不同性别|最新|同时有|每月|每天|累计",
            scope,
        ):
            return
        # 编码本身作为投影标签时无需猜测中文角色，男女标签则要求问句明示两项映射。
        subjects = ("女(?:性|买家|用户)?", "男(?:性|买家|用户)?")
        if all(
            any(re.match(f"(?:性别(?:为)?{code}|{code}组)", item) for item in cols.items)
            for code in ("F", "M")
        ):
            subjects = ("(?:性别为?F|F组)", "(?:性别为?M|M组)")
        elif not (
            re.search(r"(?:女|女性)(?:是|为)F|F(?:是|为)女", scope)
            and re.search(r"(?:男|男性)(?:是|为)M|M(?:是|为)男", scope)
        ):
            return
        if cols.tail and not re.fullmatch(
            r"(?:某一?|任一)?(?:性别|组)(?:缺失|没有订单|无订单|为空|没卖出过|无销售)(?:时|就)?(?:按|填|补)[0零](?:算|计算)?",
            cols.tail,
        ):
            return
        fact = catalog.table("order_id", dim, "gender", "net_sales_amount")
        measures = {k: p for k, p in _MONEY.items() if fact.matching(k)}
        data = Layer(
            fact,
            {
                "entity_key": fact[dim],
                "subject_key": fact["gender"],
                **{k: fact[k] for k in measures},
            },
            label="使用订单明细自身的性别、实体和金额",
        )
        split = Partition(
            data,
            ("s.subject_key='F'", "s.subject_key='M'"),
            subjects,
            measures,
            r"订单数|订单量|订单笔数|笔数",
            fill_absent=bool(cols.tail),
        )
    elif dim == "user_id" and re.search(r"(?:用户|买家)(?:每天|每日|日)订单(?:汇总|统计)", scope):
        if not (
            re.search("首(?:个下单)?日|第一天", scope)
            and re.search("后续|后来|往后|之后", scope)
            and re.search("下单日", scope)
        ):
            return
        if re.search("连续|自然日|商品|类目|退款|最近|只有首|不保留", scope):
            return
        if not _preserve_singletons(cols.tail):
            return
        day = catalog.table("user_id", "day_pay_amount", "dt", "day_order_cnt")
        data = Layer(
            day,
            {
                "entity_key": day[dim],
                "pay_amount": day["day_pay_amount"],
                "subject_key": over("ROW_NUMBER()", (day[dim],), (day["dt"],)),
            },
            where=(day["day_order_cnt"] + ">0",),
            label="在用户日汇总中只对有下单的日期排序，首日多笔仍算一天",
        )
        split = Partition(
            data,
            ("s.subject_key=1", "s.subject_key>1"),
            (r"首日|首个下单日|第一天", r"(?:后续|后来|之后|往后)(?:有下单|下单日)?"),
            {"pay_amount": _MONEY["pay_amount"]},
            r"天数|下单天数",
        )
    elif dim == "goods_id" and re.search(RAW, scope) and re.search("首购|首次购买", scope):
        if cols.tail and not (
            re.fullmatch(r"(?:各组|两组|二者)(?:均|都)?按订单(?:算平均|求均值|平均)", cols.tail)
            and all(re.search("平均|均值", term) for term in cols.items[1:3])
        ):
            return
        if not (
            re.search("同款|每款|每个商品|同一款?商品", scope)
            and re.search(_BUYER + "|同一(?:个)?人", scope)
            and re.search("复购|再次购买", scope)
            and re.search("创建时间|下单时间", scope)
            and re.search("同一时刻|相同时间|时间相同|时间一致|同时下单", scope)
        ):
            return
        if re.search(
            "跨日|次日|不同日|隔天|只算一次|去重|最后一|第二|退款|每位.*先求|先按.*(?:平均|均价)|类目|城市|性别|每天|按天",
            scope,
        ):
            return
        tie = re.findall(
            r"订单(?:ID|号)(?:较)?(小|大)(?:的)?(?:算)?(?:在前|优先|先算|更早)", scope, re.I
        )
        if len(tie) != 1:
            return
        required = bool(
            re.search(
                r"(?:只列|仅列|只保留|仅保留|每款|每个|各款)(?:出)?有(?:过)?复购的商品", scope
            )
        )
        if not required and not re.search("无复购也保留|没有复购也保留", scope):
            return
        orders = orders_source(catalog, "goods_id", "create_time", "pay_amount")
        data = Layer(
            orders,
            {
                "entity_key": orders[dim],
                "pay_amount": orders["pay_amount"],
                "subject_key": over(
                    "ROW_NUMBER()",
                    (orders["user_id"], orders[dim]),
                    (
                        orders["create_time"],
                        orders["order_id"] + (" DESC" if tie[0] == "大" else ""),
                    ),
                ),
            },
            label="按买家和商品联合分区，创建时间相同时用订单号确定购买顺序",
        )
        split = Partition(
            data,
            ("s.subject_key=1", "s.subject_key>1"),
            (r"首购|首次购买", r"复购|再次购买"),
            {"pay_amount": _MONEY["pay_amount"]},
            r"订单数|订单量|订单笔数|笔数",
            required,
        )
    else:
        return
    return split.reduce(dim, cols.items[1:])


def _cross_grain(cols: Columns, catalog: Catalog):
    """全站口径按日收敛，局部口径按实体与日期收敛，再比较同一度量。"""
    if len(cols.items) not in (3, 4) or not re.fullmatch("日期|统计日(?:期)?", cols.items[0]):
        return
    if not re.search("大盘|看板", cols.scope) or not re.search("每天|每日|按日|按天", cols.scope):
        return
    if re.search(
        "升序|降序|按月|每月|仅列|只列|只留|不展示|只保留|非零|排序|超过|大于|小于|绝对|不去重|比例|平均|负数",
        cols.scope + cols.tail,
    ):
        return
    entity = [
        (k, p)
        for k, p in [("category", "类目|品类"), ("city", "城市")]
        if re.search(p, cols.items[1] + cols.items[2])
    ]
    if len(entity) != 1:
        return
    prefix, kind = entity[0]
    once = r"(?:只|仅)?(?:取|算|计|保留)(?:一次|一遍|一份|一条|一行)"
    if not (
        re.search(rf"全站(?:指标|数据)?.{{0,5}}{once}", cols.tail)
        and re.search(rf"(?:{kind})(?:指标|数据)?.{{0,8}}{once}", cols.tail)
    ):
        return
    residual = re.sub(
        rf"(?:全站|{kind}|每个统计日|每天|每日|每[个座]|指标|数据|按日|按天|{once}|差值?为[0零]的日期也保留|,|。)",
        "",
        cols.tail,
    )
    if residual:
        return
    measures = {
        "buyer_cnt": "买家数|购买人数|买家人数|用户数",
        "order_cnt": "订单数|订单量",
        "net_sales": "净销售额|净额",
    }
    site = r"(?:当天|当日)?全站"
    sub = rf"(?:当天|当日)?(?:各|每个|每座)?(?:{kind})"
    scope = []
    metrics = []
    for term in cols.items[1:3]:
        if m := re.fullmatch(site + "(?:的)?(.+)", term):
            scope.append("global")
        elif m := re.fullmatch(sub + r"(?:的)?(.+?)(?:之和|合计|总和|加总)", term):
            scope.append(prefix)
        else:
            return
        metrics.append(_one(m[1], measures))
    if set(scope) != {"global", prefix} or metrics[0] != metrics[1] or not metrics[0]:
        return
    metric = metrics[0]
    dim = "city_code" if prefix == "city" else "category_id"
    fact = catalog.table("stat_date", dim, "global_" + metric, prefix + "_" + metric)
    day = fact["stat_date"]
    base = Layer(
        fact,
        {
            "observed_day": day,
            "entity_key": fact[dim],
            "site_metric": f"MAX({fact['global_' + metric]})",
            "local_metric": f"MAX({fact[prefix + '_' + metric]})",
        },
        group=(day, fact[dim]),
        label="按统计日及实体消除局部指标的重复展示",
    )
    values = ["MAX(s.site_metric)" if k == "global" else "SUM(s.local_metric)" for k in scope]
    output = {"observed_day": "s.observed_day", "first_total": values[0], "second_total": values[1]}
    if len(cols.items) == 4:
        marks = [site if k == "global" else sub for k in scope]
        if not (diff := _difference(cols.items[3], *marks, values, metric)):
            return
        output["delta_value"] = diff
    return Layer(
        base,
        output,
        alias="s",
        group=("s.observed_day",),
        label="每个统计日全站指标仅取一次，局部指标按实体累加",
    )


def _quantile(cols: Columns, catalog: Catalog):
    """以已按用户汇总的记录等分人群，排序与贡献度可独立选择指标。"""
    if len(cols.items) != 4 or _one(cols.items[0], _KEY) != "city_code":
        return
    scope = cols.scope
    if not re.search(r"(?:用户|买家)购买汇总", scope) or not re.search(
        "每座城市|每个城市|按城市", scope
    ):
        return
    if not re.fullmatch(
        "(?:(?:比例|比重|占比)(?:用|写成)小数,)?分母(?:为|是|等于)[零0](?:时|就)?(?:留|填|写|返回)(?:NULL|空|空值)",
        cols.tail,
        re.I,
    ):
        return
    if re.search(
        "单日|分月|每月|每日|同档|都保留|末尾|最少|商品|性别|并列也|最新|省份|去重|只列|只保留",
        scope,
    ):
        return
    rank = _COLUMNS["users"]
    field = "|".join(f"(?:{p})" for p in rank.values())
    sort = re.findall(rf"({field})(?:按)?({_DIR})", scope)
    ties = re.findall(rf"{_BUYER}(?:ID|编号)({_DIR})", scope, re.I)
    if not len(sort) == len(ties) == 1:
        return
    odd_first = re.search("奇数.{0,6}(?:前半|前一半|前组).{0,3}(?:多取|多分|多|多算)[一1]人", scope)
    upper = re.search("人数.{0,5}(?:往|向)上取整", scope)
    first = re.search("(?:排在|靠|取)?前(?:面|半|一半)的?一?半?人", scope)
    if not (odd_first or (upper and first)) or re.search(
        "向下|往下|舍去|后半多|后组多|后半向上", scope
    ):
        return
    if not re.fullmatch(r"(?:全市|全城|该市)?(?:买家|用户)(?:总数|总?人数)|总人数", cols.items[1]):
        return
    half = r"(前|后)(?:一?半|半部分)"
    count_label, share_label = cols.items[-2:]
    if first and not re.search("后半|后一半", scope):
        count_label = re.sub("^(?:选中|入选)", "前半", count_label)
        share_label = re.sub("^(?:选中|入选)", "前半", share_label)
    selected = re.fullmatch(half + r"(?:买家|用户)?人数", count_label)
    amount = re.fullmatch(
        half
        + rf"(?:买家|用户)?的?({field})(?:合计|总和)?(?:占|除以)(?:全市|本市|该市|全城)(?:所有|全部)?(?:买家|用户)?的?({field})(?:合计|总和)?的?(?:小数)?(?:比例|比重|占比|结果)",
        share_label,
    )
    if (
        not selected
        or not amount
        or amount[1] != selected[1]
        or _one(amount[2], rank) != _one(amount[3], rank)
    ):
        return
    fact = catalog.table(
        "user_id", "city_code", "total_order_cnt", "total_pay_amount", "total_net_amount"
    )
    order = (
        fact[_one(sort[0][0], rank)] + _DIRECTIONS[sort[0][1]],
        fact["user_id"] + _DIRECTIONS[ties[0]],
    )
    city = fact["city_code"]
    split = Layer(
        fact,
        {
            "group_key": city,
            "contribution": fact[_one(amount[2], rank)],
            "bucket_no": over("NTILE(2)", (city,), order),
        },
        label="按城市内的买家排序等分人数，奇数时第一组多一人",
    )
    include = "s.bucket_no=" + ("1" if selected[1] == "前" else "2")
    part = f"SUM({conditional(include, 's.contribution')})"
    return Layer(
        split,
        {
            "group_key": "s.group_key",
            "total_count": "COUNT(*)",
            "subset_count": f"SUM({conditional(include)})",
            "share_value": f"1.0*{part}/NULLIF(SUM(s.contribution),0)",
        },
        alias="s",
        group=("s.group_key",),
        label="人数与贡献度按选定分组计算，分母保留全城买家",
    )


def compose(plan: QueryPlan, catalog: Catalog, *, detail_only=False, share_only=False):
    text = re.sub(GROSS, "", plan.text)
    text = re.sub(
        r"(?:后来的|后续的)?退款(?:金额)?不(?:抵?扣(?:掉|除)?|减去)(?=[,。;!?]|$)", "", text
    )
    if re.search(_GROUPS, text):
        return
    cols = Columns.parse(text)
    if not cols:
        return
    if share_only:
        return qualify_share(cols, catalog)
    if layer := _detail(cols, catalog):
        return layer
    if detail_only:
        return
    if (
        layer := _detail_attributes(cols, catalog)
        or reports(cols, catalog)
        or qualify_share(cols, catalog)
    ):
        return layer
    if re.search(_UNBOUND, re.sub(r"多(?:取|分|算)?1人", "多一人", cols.scope)):
        return
    if layer := _calendar(cols, catalog) or _cross_grain(cols, catalog) or _quantile(cols, catalog):
        return layer
    return _subsets(cols, catalog)
