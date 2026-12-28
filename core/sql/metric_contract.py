"""将问题中的指标绑定到具体来源与业务粒度，保留无法唯一定位的字段。
逻辑名称和提示来自受控词表，物理名称只在绑定、校验及内部表达式中使用。
"""

from __future__ import annotations

from dataclasses import dataclass
import re

from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from .candidate_plan import Catalog


@dataclass(frozen=True, slots=True)
class MeasureRef:
    field: str
    source: str
    column: str
    grain: str
    operation: str


@dataclass(frozen=True, slots=True)
class MetricContract:
    measures: tuple[MeasureRef, ...]
    dimensions: tuple[str, ...]
    operations: tuple[str, ...]
    unresolved: tuple[str, ...]

    def record(self):
        return dict(
            measures=[
                dict(key=m.field, grain=m.grain, operation=m.operation) for m in self.measures
            ],
            dimensions=list(self.dimensions),
            operations=list(self.operations),
            unresolved=list(self.unresolved),
        )

    def advice(self):
        return tuple(
            dict.fromkeys(
                _HINTS[x]
                for x in [*(m.field for m in self.measures), *self.operations]
                if x in _HINTS
            )
        )


# 请勿把标签、注释或字段值插入系统提示。每条指引只说明一个可核验的口径。
_HINTS = {
    "balance": "账户可用余额取余额快照，不是交易后余额。",
    "frozen_balance": "当前冻结余额取账户快照的 frozen_balance，不能累计冻结流水。",
    "support_tickets": "每个用户已有工单数，统计工单总数用 SUM，不能用 COUNT 统计用户行。",
    "orders_30d": "用户画像里近30天订单数是预聚合列，零单用户仍有画像记录。",
    "rfm_score": "评分取用户画像 rfm_score。",
    "trans_amount": "交易本金用 trans_amount，不用实际收付额或手续费。",
    "actual_amount": "实际收付取 actual_amount，区分交易本金。",
    "fee_amount": "手续费条件约束 fee_amount，金额阈值不是交易类型。",
    "balance_after": "每笔交易后余额取流水 balance_after，而非资金账户当前余额。",
    "net_sales_amount": "日报和明细须按题意区分，净销售额不能换成实付总额。",
    "refund_amount": "先确定退款统计单位，按订单时先合并该单的所有退款。",
    "total_pay_amount": "累计支付用用户汇总的累计支付列，不能把累计净额当支付。",
    "payment": "从原订单按支付金额统计，原始订单和退款一对多，避免重复累计。",
    "population": "未匹配也保留时从总体出发 LEFT JOIN，右表筛选放在连接条件或其子查询。",
    "mode": "先按分组键和取值计频，按频数降序分区排名后取众数。",
    "latest": "每组极值行用窗口按组内顺序选取。并列时严格遵守题目指定的决胜键。",
    "running": "截至当前记录的指标用有序窗口 ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW。",
    "previous": "前后差值用 LAG 或 LEAD，分区和排序完整，保留首末行要求的空值。",
    "fraction": "分子在子集计算，分母保留完整总体，使用小数除法和 NULLIF 防止除零。",
    "per_day": "先将事件时间转为自然日，同主体同日先汇总，再跨日比较。",
    "separate_levels": "先按最内层对象聚合，再按外层对象统计，窗口的筛选放在外层。",
    "city_day": "按城市和统计日取一份城市指标，禁止跨日按金额去重。",
    "category_day": "按类目和统计日取一份类目指标，日报以类目日期为粒度。",
    "two_sides": "转入和转出时本方角色相反，两端分别通过账号绑定资金账户。",
}


@dataclass(frozen=True, slots=True)
class Source:
    grain: str
    keys: tuple[str, ...]
    layer: str | None = None


_PROFILE = Source("user", ("user_id", "support_tickets"))
_ACCOUNT = Source("account", ("account_no", "balance"))
_EVENT = Source("transaction", ("trans_no", "trans_type"))
_ORDER = Source("order", ("order_id", "pay_amount"), "ods")
_REFUND = Source("refund", ("order_id", "refund_id"))
_USER_TOTAL = Source("user", ("user_id", "total_order_cnt", "total_pay_amount", "total_net_amount"))
_DETAIL = Source("order_detail", ("order_id", "category_id", "net_sales_amount"))
_PANEL = Source("dashboard", ("stat_date", "global_order_cnt"))
_USER_DAY = Source("user_day", ("user_id", "dt", "day_order_cnt"))

# 一个词可能命中多种来源。先判别总体和时点，再在对应关系内匹配列。
_TERMS = (
    (r"客服工单|工单数|工单量|工单总|张工单", _PROFILE, "support_tickets"),
    (r"近30天.{0,4}(?:订单|下单|下几单)|30日订单", _PROFILE, "orders_30d"),
    (r"RFM|用户评分", _PROFILE, "rfm_score"),
    (r"流失标记|流失率|流失用户|未流失", _PROFILE, "is_churned"),
    (
        r"(?:交易后|交易后的|交易完成后|交易完成后的|交易结束后|交易后的账户)余额",
        _EVENT,
        "balance_after",
    ),
    (r"本金|(?<!实际)交易金额", _EVENT, "trans_amount"),
    (r"实际(?:收付|交易|到账|扣款|入账)(?:金额|额)?", _EVENT, "actual_amount"),
    (r"手续费", _EVENT, "fee_amount"),
    (r"可用余额|可用资金", _ACCOUNT, "balance"),
    (r"冻结余额|可用余额(?:加上?|和|与|[+])冻结金额", _ACCOUNT, "frozen_balance"),
    (r"累计支付金额|累计实付金额", _USER_TOTAL, "total_pay_amount"),
    (r"累计净额|累计净支付", _USER_TOTAL, "total_net_amount"),
    (r"当日支付金额|当日支付额", _USER_DAY, "day_pay_amount"),
)


def _operation(text):
    if re.search("平均|人均|户均|均值", text):
        return "avg"
    if re.search("合计|总和|之和|总额|加总|总量", text):
        return "sum"
    if re.search("最高|最大|最多", text):
        return "max"
    if re.search("最低|最小|最少", text):
        return "min"
    return "value"


def bind_contract(plan, catalog: Catalog):
    text = plan.ir.text
    measures = {}
    operations = list(plan.ir.operations)
    unknown = set()

    def has(pattern):
        return re.search(pattern, text, re.I) is not None

    def add(spec, field, span=None):
        if field in measures:
            return
        try:
            source = catalog.table(*dict.fromkeys((*spec.keys, field)), layer=spec.layer)
        except ValueError:
            unknown.add(field)
            return
        op = _operation(span or field)
        measures[field] = MeasureRef(
            field, source.name.lower(), source[field].lower(), spec.grain, op
        )

    for pattern, spec, field in _TERMS:
        if not (m := re.search(pattern, text, re.I)):
            continue
        if re.search("不(?:看|按|计|用|含)|忽略|而非|无需", text[: m.start()][-2:]):
            continue
        if spec == _EVENT and not has("交易|转账|流水|本方|手续费|账号|收款|付款"):
            continue
        if spec == _ACCOUNT and has("交易后.{0,4}(?:可用余额|冻结余额)") and not has("当前余额"):
            continue
        if spec == _PROFILE and has("按订单|订单表") and field == "orders_30d":
            continue
        if spec == _USER_TOTAL and not has("用户汇总|用户购买|买家汇总|用户消费汇总|累计净额"):
            continue
        add(spec, field, text[max(0, m.start() - 3) : m.end() + 4])
    if has("订单|买家|类目|商品|大盘|日报|数仓|销售|退款"):
        if has("订单明细|明细层") and has("净销售"):
            add(_DETAIL, "net_sales_amount")
        if has("原始订单|订单原表|订单基础表") and has("支付金额|实付|支付额"):
            add(_ORDER, "pay_amount")
            operations.append("payment")
        if (
            has("退款流水|退款记录|分次退款")
            and has("退款金额|退款总额|退款额|退款合计")
            and not has("不扣|不计|不考虑")
        ):
            add(_REFUND, "refund_amount")
        for prefix, dim, topic in [
            ("category", "category_id", "(?:类目|品类)"),
            ("city", "city_code", "城市"),
        ]:
            if not has(topic):
                continue
            if has(topic + "(?:销售|经营)?日报"):
                spec = Source(prefix + "_day", (dim, "dt", "order_cnt", "net_sales_amount"), "dws")
                if has("订单量|订单数|单量"):
                    add(spec, "order_cnt")
                if has("净销售|净额"):
                    add(spec, "net_sales_amount")
                operations.append(spec.grain)
            elif has("大盘|业务看板") and has(topic + "(?:订单|净销售|指标)"):
                operations.append(prefix + "_day")
                if has("订单数|订单量|订单笔数"):
                    add(_PANEL, prefix + "_order_cnt")
                if has("净销售"):
                    add(_PANEL, prefix + "_net_sales")
    for pattern, code in [
        ("未匹配|没有.{0,6}也|即使.{0,10}也|查不到.{0,10}保留|一笔也没有", "population"),
        ("最常|频率最高|众数|出现次数最多", "mode"),
        ("最[早晚新]|第一笔|末笔|最后一|倒数第", "latest"),
        ("截至本|到本笔|到当前|历史最高|逐笔累计", "running"),
        ("上一笔|前一笔|前一单|上一次|前一次|相邻", "previous"),
        ("占比|比重|比例|占.{1,12}多少", "fraction"),
        ("单日|按天|按日|自然日|每天", "per_day"),
        ("先.{1,24}再|逐.{1,12}再|至少.{1,8}才|每.{1,10}均值", "separate_levels"),
        ("转入.{1,20}转出|转出.{1,20}转入|收款.{1,25}付款|付款.{1,25}收款", "two_sides"),
    ]:
        if has(pattern):
            operations.append(code)
    dims = list(plan.ir.dimensions)
    for pattern, k in [
        ("按(?:本方|资金)?账号", "account_no"),
        ("每(?:位|个)?(?:用户|买家)", "user_id"),
        ("每(?:款|个)?商品", "goods_id"),
        ("每(?:个|座)?城市", "city_code"),
        ("每(?:个)?类目", "category_id"),
    ]:
        if has(pattern):
            dims.append(k)
    return MetricContract(
        tuple(measures.values()),
        tuple(dict.fromkeys(dims)),
        tuple(dict.fromkeys(operations)),
        tuple(sorted(unknown)),
    )


def scoped_columns(query):
    """只记录绑定到物理关系的引用。子查询投影别名不能充当底表字段。"""
    tables = set()
    cols = set()
    for scope in traverse_scope(query):
        sources = scope.selected_sources
        actual = {
            k.lower(): t.name.lower() for k, (_, t) in sources.items() if isinstance(t, exp.Table)
        }
        tables.update(actual.values())
        for col in scope.columns:
            owner = col.table.lower()
            if not owner and len(actual) == len(sources) == 1:
                owner = next(iter(actual))
            if owner in actual:
                cols.add((actual[owner], col.name.lower()))
    return tables, cols


def source_evidence(query, contract):
    """要求能定位到实际表和列。只在明确使用了竞争指标时判定缺失。"""
    if not contract or not contract.measures:
        return
    tables, cols = scoped_columns(query)
    names = {k for _, k in cols}
    for ref in contract.measures:
        k = ref.field
        matched = (ref.source, ref.column) in cols
        conflicting = {
            "frozen_balance": {"freeze_amount"},
            "balance_after": {"balance"},
            "balance": {"balance_after"},
            "trans_amount": {"actual_amount"},
            "actual_amount": {"trans_amount"},
            "total_pay_amount": {"total_net_amount"},
            "support_tickets": {"trans_no", "trans_type"},
            "net_sales_amount": {"pay_amount", "category_net_sales", "city_net_sales"},
            "order_cnt": {"city_order_cnt", "category_order_cnt"},
        }.get(k, set())
        wrong = bool(conflicting & names)
        if (
            ref.grain in ("city_day", "category_day")
            and ref.source not in tables
            and "stat_date" in names
        ):
            # 另一层级的宽表可能先按日去重，保留这种等价写法。
            wrong = (
                wrong
                and len(list(query.find_all(exp.Select))) == 1
                and not query.find(exp.Distinct)
            )
        yield "source_" + k, True if matched else (False if wrong and not query.is_star else None)


def source_advice(key):
    if key.startswith("raw_"):
        return "输出原始编码，勿将编码改成描述文字。"
    return _HINTS.get(key.removeprefix("source_"), "核对要求的指标来源和基础行粒度。")


def _indicator_average(node):
    """AVG 的 0/1 表达式保留所有行作分母。省略 ELSE 或返回 NULL 则不能作证。"""
    if not isinstance(node, exp.Avg):
        return False
    value = node.this
    if isinstance(value, exp.Case):
        branches = value.args.get("ifs", ())
        if len(branches) != 1:
            return False
        yes, no = branches[0].args.get("true"), value.args.get("default")
    elif isinstance(value, exp.If):
        yes, no = value.args.get("true"), value.args.get("false")
    else:
        return False
    if not all(
        isinstance(x, exp.Literal) and not x.is_string and re.fullmatch(r"[01](?:[.]0+)?", x.this)
        for x in (yes, no)
    ):
        return False
    return yes.this[0] != no.this[0]


def structural_evidence(query, plan, contract):
    """确认输出运算的必要条件。仅对可以明确排除的反例返回 False。"""
    text = plan.ir.text

    def has(pattern):
        return re.search(pattern, text, re.I) is not None

    ops = set(contract.operations)
    nested = query.find(exp.Subquery, exp.CTE, exp.SetOperation)
    # 两种金额可能同时出现在同一张流水表。校验数值筛选与聚合的角色，
    # 不能用 WHERE 中的字段证明 SELECT 中的金额口径。
    amounts = {
        r.field: r.column for r in contract.measures if r.field in ("actual_amount", "trans_amount")
    }
    if len(amounts) == 2 and not nested and not query.find(exp.Join, exp.Window, exp.Case, exp.If):
        words = {
            "actual_amount": "实际(?:交易金额|收付额|收付金额|到账额)",
            "trans_amount": "(?:交易)?本金",
        }
        for key, word in words.items():
            other = next(k for k in amounts if k != key)
            if not has(word + "(?:的)?(?:合计|之和|总额|总和)") or not has(
                words[other] + "(?:大于|小于|超过|高于|低于|至少|[><=])"
            ):
                continue
            where = query.args.get("where")
            filters = {c.name.lower() for c in where.find_all(exp.Column)} if where else set()
            values = {
                node.this.name.lower()
                for item in query.selects
                for node in item.find_all(exp.Sum)
                if isinstance(node.this, exp.Column)
            }
            if (
                amounts[key] in filters
                and amounts[other] not in filters
                and amounts[other] in values
                and amounts[key] not in values
            ):
                yield "source_" + key, False
                yield "source_" + other, False
    if (
        "fraction" in ops
        and has("占比|比重|占.{1,15}(?:比例|百分比)")
        and not has("不要|无需|不用|不需要|不算|不显示|不求")
    ):
        # 用于 WHERE 或 HAVING 的比率不等于输出了比率。
        ratio = any(
            item.find(exp.Div) or any(_indicator_average(a) for a in item.find_all(exp.Avg))
            for item in query.selects
        )
        if ratio:
            yield "fraction", True
        elif (
            not nested
            and not query.find(exp.Anonymous, exp.Star, exp.Avg)
            and query.find(exp.AggFunc)
        ):
            yield "fraction", False
        else:
            yield "fraction", None
    if (
        "running" in ops
        and has("逐笔|每笔|每条|截至本|当前笔")
        and has("截至|历史最高|到当前|到本笔|逐笔累计")
        and not has("不看历史|无需累计|非累计")
    ):
        valid = any(
            w.args.get("order")
            and isinstance(w.this, (exp.Max, exp.Sum, exp.Min, exp.Count, exp.Avg))
            for w in query.find_all(exp.Window)
        )
        yield (
            "ordered_history",
            True if valid else (None if nested or query.find(exp.Join) else False),
        )
    if (
        "population" in ops
        and has("保留|也要|也列|也算|补[0零]")
        and not has("不要保留|不保留|不列|剔除|不包括|不用保留")
    ):
        joins = list(query.find_all(exp.Join))
        if joins:
            outer = any(j.side in ("LEFT", "RIGHT", "FULL") for j in joins)
            yield "population", True if outer else (None if nested else False)
    if (
        ("latest" in ops or plan.windows)
        and has("每[个类种户款]|各[自个类]|分别")
        and not has("最终只|总共只|最后只|全局|总体只|取前[0-9]")
    ):
        if (
            query.args.get("limit")
            and not nested
            and query.args["limit"].expression == exp.Literal.number(1)
        ):
            yield "per_group", False
        elif query.find(exp.Window, exp.Group):
            yield "per_group", True
    if (
        "per_day" in ops
        and has("按.{0,5}创建时间.{0,6}(?:天|日期|自然日)|日内先|单日最高")
        and any(m.grain == "transaction" for m in contract.measures)
    ):
        yield (
            "calendar_day",
            True
            if query.find(
                exp.Date, exp.TsOrDsToDate, exp.Substring, exp.DateTrunc, exp.TimeToStr, exp.Cast
            )
            else (None if query.find(exp.Anonymous) else False),
        )
    if (
        has("转入|转账收入")
        and has("转出|转账支出")
        and has("付款|收款|汇款")
        and has("每笔|逐笔|逐条")
        and has(
            "转入时|转出时|互换|相反|互调|支出时|收入时|包括转出|转入和转出|包括转入|转出和转入"
        )
        and not has("只看转入|只看转出|找不到|匹配不到|没有匹配|未匹配")
    ):
        yield (
            "reverse_roles",
            True if query.find(exp.Case, exp.If, exp.Union) else (None if nested else False),
        )
    if has("工单总数|工单总量|总工单数|工单合计") and not has(
        "人均|至少|平均|累计|工单总数.{0,3}(?:大于|少于|超过)"
    ):
        for ref in contract.measures:
            if ref.field != "support_tickets":
                continue

            def on_metric(node):
                return any(c.name.lower() == ref.column for c in node.find_all(exp.Column))

            if any(on_metric(n) for n in query.find_all(exp.Sum)):
                yield "sum_existing", True
            elif any(on_metric(n) for n in query.find_all(exp.Count)) and not nested:
                yield "sum_existing", False
