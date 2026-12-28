"""从用户期望看到的结果反推计算层。仅用目录内能唯一定位的来源作证。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from ..chain.plan_schema import stages
from ..chain.semantic_ir import grouped_outputs
from .candidate_plan import Catalog, Candidate
from .relation_proof import trace


# 顺序保留复合业务名称，避免把“累计净额”拆成金额和累计两个无关条件。
_NAMES = {
    "stat_date": r"统计日期|统计日",
    "event_date": r"(?:画像)?事件日期",
    "expire_time": r"到期时间|解封时间",
    "dt": r"(?:下单|退款|分区|业务)?日期(?:字段)?(?:dt)|分区(?:日|日期)|dt",
    "user_id": r"(?:用户|买家|会员)(?:ID|编号)",
    "refund_id": r"退款单(?:ID|号|编号)",
    "refund_time": r"退款时间",
    "goods_name": r"商品名(?:称)?",
    "account_type": r"账户类型(?:码|编码)?",
    "trans_status": r"交易状态(?:码|编码)?",
    "account_status": r"账户状态(?:码|编码)?",
    "order_id": r"订单(?:ID|号|编号)",
    "goods_id": r"(?:商品|产品)(?:ID|编号)",
    "category_id": r"(?:商品)?类目(?:ID|编号|编码)",
    "city_code": r"(?:注册)?城市(?:代码|编码)",
    "province_code": r"省份?(?:代码|编码)",
    "open_channel": r"(?:(?:付款|收款)方)?开户渠道",
    "pay_channel": r"支付渠道(?:名)?",
    "currency_code": r"(?:本方|流水|交易|账户)?币种(?:代码|编码)?",
    "account_no": r"(?:资金|本方|本方资金)?账号",
    "opposite_account_no": r"(?:对方|交易对手)(?:资金)?账号",
    "block_scene": r"(?:限制|管控)场景",
    "target_type": r"对象类型(?:码|编码)?",
    "target_id": r"对象ID",
    "create_operator": r"录入人",
    "create_time": r"(?:交易|订单|账户)?创建时间",
    "trans_no": r"(?:平台)?交易单号|流水号",
    "trans_type": r"交易类型(?:码|编码)?",
    "risk_level": r"(?:账户)?风险等级(?:码|编码)?",
    "is_churned": r"流失(?:状态|标记|标志)(?:码|编码)?",
    "rfm_score": r"RFM(?:得分|分数|评分)",
    "orders_30d": r"(?:最近|近)30天(?:的)?(?:订单数|下单量|下单次数)",
    "support_tickets": r"(?:客服)?工单(?:数|量)",
    "fee_amount": r"手续费(?:金额)?",
    "trans_amount": r"(?:交易)?本金(?:金额)?",
    "actual_amount": r"实际(?:收付|交易|到账)(?:金额|额)",
    "balance_after": r"交易后(?:账户)?余额",
    "balance": r"可用余额",
    "frozen_balance": r"冻结余额",
    "day_pay_amount": r"当日(?:支付|实付)(?:总额|金额)",
    "day_order_cnt": r"当日订单数",
    "total_pay_amount": r"累计(?:支付|实付)(?:金额|额)",
    "total_net_amount": r"累计净(?:销售)?额",
    "pay_amount": r"(?:单笔)?(?:支付|实付)(?:金额|额)",
    "net_sales_amount": r"净销售额",
    "refund_amount": r"退款金额",
}
# 实体由列组合定位，不假定物理表名。ODS 与跨日预聚合表使用不同的签名。
_SOURCES = {
    "profile": ("用户画像|事件日期|RFM|工单", ("event_date", "user_id", "rfm_score"), None),
    "listing": ("黑名单|名单对象", ("target_type", "target_id", "block_scene"), None),
    "wallet": (
        "资金账户|开户渠道|可用余额|冻结余额|账户风险",
        ("account_no", "user_id", "open_channel"),
        None,
    ),
    "ledger": ("交易|流水|手续费|本方账号|本金", ("account_no", "trans_no", "trans_status"), None),
    "facts": ("订单明细|明细层", ("order_id", "net_sales_amount", "user_id"), "dwd"),
    "orders": ("原始订单|订单原表|订单基础表", ("order_id", "goods_id", "pay_amount"), "ods"),
    "refunds": (
        "退款流水|退款明细|退款记录|分次退款",
        ("order_id", "refund_id", "refund_amount"),
        "ods",
    ),
    "people": ("用户档案|用户资料|注册城市", ("user_id", "city_code", "register_time"), "ods"),
    "products": ("商品资料|商品信息|商品档案", ("goods_id", "category_id", "price"), "ods"),
    "cities": ("城市资料|城市信息|省份编码", ("city_code", "province_code", "city_name"), "ods"),
    "buyers": (
        "用户购买汇总|用户消费汇总|买家汇总",
        ("user_id", "total_order_cnt", "total_net_amount"),
        "dws",
    ),
    "dashboard": (
        "大盘宽表|业务大盘|全站",
        ("global_order_cnt", "stat_date", "city_order_cnt"),
        "ads",
    ),
    "category": (
        "类目销售日报|类目日报",
        ("dt", "category_id", "net_sales_amount", "buyer_cnt"),
        "dws",
    ),
    "city": ("城市销售日报|城市日报", ("dt", "city_code", "net_sales_amount", "buyer_cnt"), "dws"),
}
# 业务关系按自然键联通。反向搜索所需维表时可加入未直接点名的中间实体。
_LINKS = (
    ("refunds", "orders", "order_id"),
    ("orders", "products", "goods_id"),
    ("orders", "people", "user_id"),
    ("people", "cities", "city_code"),
    ("wallet", "ledger", "account_no"),
)
_AGGREGATE = r"去重|笔数|(?:订单|退款单|用户|商品|买家)数|人数|户数|个数|账户数|账号数|记录数|多少|合计|总额|总量|之和|总和|平均|均值|人均|户均|笔均|总笔|占比|比例|率$"
_COMPUTED = r"之差|相差|差额|减去|除以|加权|倍数|前一笔|上一笔|累计到|首次|末次|历史|排名|名次"
_RESULT = r"(?:依次)?(?:列出|输出|返回|给出|给我|只列|展示|列明|附上|写明|显示|每行要)[:]?"
_SPLIT = r"、|,?(?:以及|还有)|(?<![合总之])和(?!计)|(?<![参涉])及(?!以上)"


@dataclass(frozen=True)
class Slot:
    kind: str
    field: str = ""


def _outputs(text):
    # 显式清单比推测的列数优先。比较短语或括号内的并列项不是额外列。
    found = []
    for m in re.finditer(_RESULT + r"([^。;!?]+)", text):
        labels = re.sub(r"\([^()]*\)", "", m[1])
        raw = re.split(r",(?!(?:以及|还有))", labels, 1)[0]
        if re.search(
            "最后一列|再附上|另外|还要|再给|两项分列|也一并|再列|再加上|只给|这[一二三四五六]个|两个数量|起止两个",
            text,
        ):
            continue
        if "、" not in raw or re.search(
            r"这两|这[一二三四五六]项|等$|各自的|上述|分别是|一行|包括|另外|每(?:组|个|条)都", raw
        ):
            continue
        # 仅拆开明确独立的指标，保留“收入与支出的差”等复合指标。
        raw = re.sub(r"(?<=数)与(?=[^、与和]{1,16}(?:合计|总额|总数)$)", "、", raw)
        parts = re.split(_SPLIT, raw)
        if re.search(r"和.{1,12}(?:之和|中较大|中较小|两人|两者|相同|一致)", raw):
            continue
        if any(not v or len(v) > 44 for v in parts) or len(set(parts)) != len(parts):
            continue
        found.append(parts)
    if len(found) != 1:
        return ()
    slots = []
    for label in grouped_outputs(text, found[0]):
        field = next((k for k, pattern in _NAMES.items() if re.fullmatch(pattern, label, re.I)), "")
        if field:
            kind = "value"
        elif re.search("占比|比例|比率|比重|费率|每单对应", label):
            kind = "ratio"
        elif re.search(_COMPUTED, label):
            kind = "derived"
        elif re.search(_AGGREGATE, label):
            kind = "measure"
        elif re.search("年月|月份|YYYY-MM|自然日", label, re.I):
            kind = "date"
        else:
            kind = "unknown"
        slots.append(Slot(kind, field))
    return tuple(slots)


def _paths(plan, cat):
    refs = {}
    for name, (pattern, columns, layer) in _SOURCES.items():
        if plan.has(pattern):
            try:
                refs[name] = cat.table(*columns, layer=layer)
            except ValueError:
                continue
    endpoints = set(refs)
    if "refunds" in endpoints and endpoints.intersection({"products", "people", "cities"}):
        endpoints.add("orders")
    if {"orders", "cities"} <= endpoints:
        endpoints.add("people")
    for key in sorted(endpoints - refs.keys()):
        _, cols, layer = _SOURCES[key]
        try:
            refs[key] = cat.table(*cols, layer=layer)
        except ValueError:
            continue
    paths = []
    for lhs, r, key in _LINKS:
        if lhs in refs and r in refs:
            if key == "account_no" and plan.has("对方|收款|付款|交易对手"):
                continue
            paths.append((refs[lhs].name, refs[r].name, refs[lhs][key], refs[r][key]))
    return tuple(t.name for t in refs.values()), tuple(paths)


@dataclass(frozen=True)
class Goal:
    slots: tuple[Slot, ...] = ()
    grain: tuple[str, ...] = ()
    layers: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    edges: tuple[tuple[str, ...], ...] = ()
    checks: tuple[str, ...] = ()
    complexity: int = 0
    bounds: tuple[str, ...] = ()

    def record(self):
        return dict(
            fields=[s.field or s.kind for s in self.slots],
            group=list(self.grain),
            layers=list(self.layers),
            relationships=len(self.edges),
            checks=list(self.checks),
            complexity=self.complexity,
            numeric_bounds=len(self.bounds),
        )

    def advice(self, visible):
        """只用程序内术语与当前可见字段名生成提示。"""
        notes = []
        if self.slots:
            notes.append(
                f"核对最终{len(self.slots)}列及先后顺序。"
                + ", ".join(x.field or x.kind for x in self.slots)
            )
        if self.grain:
            notes.append(
                "最终每行对应的分组键为 " + ", ".join(self.grain) + "。不要把统计对象再加入分组。"
            )
        if self.layers:
            notes.append(
                "从结果向前规划，执行顺序为 " + " → ".join(self.layers) + "，各步保留后续需要的键。"
            )
        for a, b, x, y in self.edges:
            if a in visible and b in visible:
                notes.append(f"核对 {a}.{x} = {b}.{y}，多条匹配时先按指标粒度汇总。")
        notes.extend(_ADVICE[c] for c in self.checks)
        return tuple(notes)


_ADVICE = {
    "decimal": "比例或平均每笔使用 1.0 * 分子 / NULLIF(分母,0)，先做小数除法。",
    "weighted": "加权均值取 SUM(数值*权重) / NULLIF(1.0*SUM(权重),0)。不要先求平均。",
    "fee": "手续费的有无与大小取 fee_amount，不要自行增加交易类型。",
    "all_active": "分别核对每个来源的未删除约束，不能借用另一张表的同名条件。",
    "deleted": "逐一核对逻辑删除条件，外连接被保留一侧不可因右表限制丢失。",
    "distinct": "按指定主体去重，分组后的行数和原始记录数不同。",
    "bounds": "含截止日全天时，时间戳上界用次日零点的开区间。",
    "ordered": "先在完整分区中按题定顺序及决胜键计算名次，再在外层按序号取行。",
    "coverage": "保留未匹配主体，一对多关联按题定粒度汇总，避免重复计入分母。",
    "threshold": "逐项核对数值门槛及单位，区分明细、组内子集和汇总后的筛选。",
    "fields": "逐列核对投影中的实际字段，维度按原值和题定顺序返回。",
    "join": "逐一复核主体与明细的键，订单号、用户和商品标识不可互换。",
    "width": "最终列数与清单一致，辅助指标放在内层计算。",
    "prior": "只比较此前记录时，历史窗口在当前行的前一行结束。",
}


def infer(plan, cat: Catalog) -> Goal:
    slots = _outputs(plan.text)
    sources, edges = _paths(plan, cat)
    checks = []
    for tag, pattern in (
        ("decimal", "小数|占比|比例|比重|平均费率|比率"),
        ("weighted", "加权"),
        (
            "all_active",
            "(?:均|都|一律|两表|两边|双方|各表|所有表)(?:均|都|只看|只计|需|要|须|为|只保留|排除已|剔除已|未|不含已){1,4}删|排除(?:所有|全部)已删(?:除)?(?:记录|数据|项|$|[,。])",
        ),
        ("deleted", "未删|剔除已删|排除已删|没删|删除的.{0,6}不算"),
        ("distinct", "不同|去重|只算一次|只计一次"),
        ("bounds", "含当天|两天都算|含首尾|含当日|含两端"),
        ("prior", "此前|在此之前|不含本笔|不含当前|不含当天|不包括当天"),
        ("coverage", "覆盖率|命中率|没有.{0,7}也要|一笔都没|未匹配.{0,3}也|没有.{0,7}也列"),
    ):
        if plan.has(pattern):
            checks.append(tag)
    if plan.has("不排除|不剔除|包括已删|保留已删|只看已删|不是不看已删") and "all_active" in checks:
        checks.remove("all_active")
    if plan.has("手续费") and not plan.has(
        "交易类型|类型[码编]|扣费交易|手续费交易|转账|充值|提现|退款|消费|转出|转入"
    ):
        checks.append("fee")
    rank = any(w.operation == "rank" for w in plan.windows) or plan.has(
        "并列|同额|平局|仍相同|同一时刻"
    )
    if rank:
        checks.append("ordered")
    aggregate = any(v.kind in ("measure", "ratio") for v in slots)
    grain = []
    if aggregate and not rank:
        for col in slots:
            if col.field in {
                "stat_date",
                "user_id",
                "goods_id",
                "account_no",
                "account_type",
                "account_status",
                "pay_channel",
                "currency_code",
                "city_code",
                "open_channel",
                "risk_level",
                "is_churned",
                "block_scene",
                "target_type",
                "category_id",
                "trans_type",
                "province_code",
            }:
                grain.append(col.field)
    pipeline = stages(plan)
    if plan.has(r"逐笔|每笔只|每条明细|每单一行|逐条|每条记录") or (
        not plan.has("分组|汇总|分别|统计|每|各|按") and not aggregate
    ):
        grain.clear()
    if len(grain) != len(set(grain)) or any(x.kind == "unknown" for x in slots):
        grain.clear()
    if not pipeline and (plan.has("加权") or aggregate) and grain:
        pipeline = ("aggregate",)
    if not pipeline and plan.windows:
        pipeline = ("window",)
    # 计算依赖不以问句长度衡量。纯取列、单组统计均留在小模型。
    score = sum(
        (
            min(3, len(edges)),
            plan.has(r"加权|平均每|笔均|每单平均|占比|几成|比率|比重|所占|份额|比例|费率|每单对应"),
            plan.has(
                r"高于.{0,8}平均|低于.{0,8}平均|只算.{0,5}一次|同时.{0,6}满足|都要严格|转账支出和转账收入|两倍|前两|连续|上下两|排名|头一笔|倒数"
            ),
            plan.has(
                r"和.{0,8}的分开|未命中|未匹配|从未|没有.{0,12}(?:仍然|也要|照样)|既有.{0,15}又有|分开挑"
            ),
            plan.has(r"同一(?:时间|时刻)|时间相同|并列|前后|首.{0,10}末|按.{0,10}分开比较"),
            plan.has(r"两天都算|含首尾|含两端|之间.{0,14}也算|用.{1,12}判断|以.{1,12}为准"),
            plan.has(r"对应|名下|持有人|本方") and len(sources) >= 2,
            plan.has(r"手续费") and "fee" in checks,
            plan.has(r"按.{0,9}(?:汇总|分组|分别|统计)|每.{0,6}一行")
            and (len(slots) >= 4 or len(sources) > 1),
            (len(slots) >= 4 and ("deleted" in checks or "distinct" in checks)),
            len(sources) >= 3,
            bool(plan.windows or rank),
            len(pipeline) > 1,
            len(grain) > 1,
            len(slots) >= 5,
            "coverage" in checks,
            "weighted" in checks,
            "prior" in checks,
            plan.has(
                "两次|第二次|第一笔|第二笔|最早.{0,8}最晚|逐笔|上一|连续|前一|先按.{2,18}再按|滚动|分别.{0,6}去重|分次"
            ),
            plan.has(
                "同一.{0,6}只算|只计一次|每.{0,5}只.{0,3}一[次条户]|扣掉|扣除|按天.{0,10}再|每月.{0,6}累计"
            ),
            "decimal" in checks and ("distinct" in checks or len(sources) > 1),
            bool(aggregate and plan.has("至少|超过|达到|大于|高于|小于|低于|不低于|最多|最少")),
        )
    )
    # 对明示的数量门槛，若连相同常量都没有则存在遗漏。百分比、单位换算、日期不据此判断。
    bounds = tuple(
        dict.fromkeys(
            re.findall(
                r"(?:不超过|不少于|至少|至多|超过|高于|低于|大于|小于|为|等于|达到|不足|不低于|[<>]=?)([1-9]\d{0,9}(?:\.\d{1,6})?)(?![\d.万千百亿%年月日天倍:小时至-])",
                plan.text,
            )
        )
    )
    return Goal(slots, tuple(grain), pipeline, sources, edges, tuple(checks), score, bounds)


def align_projection(sql, goal, schema, dialect):
    """当且仅当用户给出了完整的原始字段清单，重新排列单表明细中的裸列。"""
    if not goal or len(goal.slots) < 2 or not all(v.field for v in goal.slots):
        return
    tree = parse_one(sql, read=dialect)
    if not isinstance(tree, exp.Select) or len(tree.expressions) != len(goal.slots):
        return
    if tree.find(
        exp.Join,
        exp.Subquery,
        exp.With,
        exp.Group,
        exp.AggFunc,
        exp.Window,
        exp.Distinct,
        exp.Having,
        exp.Qualify,
    ) or any(t.comments for t in tree.walk()):
        return
    tables = list(tree.find_all(exp.Table))
    if len(tables) != 1 or tables[0].db or tables[0].catalog:
        return
    table = tables[0]
    rel = Catalog(schema, dialect).table(source=table.name)
    outputs = {}
    for item in tree.expressions:
        if not isinstance(item, exp.Column) or (
            item.table and item.table.lower() != table.alias_or_name.lower()
        ):
            return
        outputs[item.name.lower()] = item
    order = tree.args.get("order")
    if order and any(not isinstance(x.this, exp.Column) for x in order.expressions):
        return
    wanted = [rel[v.field].lower() for v in goal.slots]
    if len(set(wanted)) != len(wanted) or set(wanted) != outputs.keys() or wanted == list(outputs):
        return
    tree.set("expressions", [outputs[x] for x in wanted])
    return Candidate(
        tree.sql(dialect=dialect),
        "按明确列出的字段顺序调整单表投影。",
        len(wanted),
        ("核对来源及列集合", "按原值重排"),
    )


def advice(code):
    return _ADVICE.get(code)


def inspect(sql, goal, schema, dialect):
    return tuple(sorted(k for k, v in evidence(sql, goal, schema, dialect).items() if v is False))


def evidence(sql, goal, schema, dialect):
    """确认、冲突和未知分开。缺口消失并不证明候选已经修好。"""
    if not goal or not sql:
        return {}
    try:
        tree = parse_one(sql, read=dialect) if isinstance(sql, str) else sql
        if not isinstance(tree, exp.Select):
            return {}
        result = {}
        raw = {
            slot.field
            for slot in goal.slots
            if slot.field
            and slot.field not in {"total_net_amount", "total_pay_amount", "net_sales_amount"}
        }
        if (
            goal.slots
            and not any(x.is_star for x in tree.expressions)
            and all(v.kind != "unknown" for v in goal.slots)
        ):
            result["width"] = len(tree.expressions) == len(goal.slots)
            if (
                raw
                and result["width"]
                and (path := trace(tree, schema, dialect))
                and len(path.columns) == len(goal.slots)
            ):
                # 只比较在查询来源中确实存在的物理字段。同义列名不推定为错误。
                tables = {t.name.lower() for t in tree.find_all(exp.Table)}
                mapped = {
                    c.get("column_name", "").lower()
                    for c in schema.get("columns", ())
                    if c.get("table_name", "").lower() in tables
                }
                observations = []
                for slot, origin in zip(goal.slots, path.columns.values(), strict=True):
                    if slot.field not in raw:
                        continue
                    names = {col for _, col in origin.values}
                    if slot.field not in mapped or not names:
                        observations.append(None)
                    else:
                        observations.append(slot.field in names)
                if False in observations or all(observations):
                    result["fields"] = all(observations)
        if "weighted" in goal.checks:
            if not tree.find(exp.Mul):
                result["weighted"] = False
            elif tree.find(exp.Div) and any(
                agg.this.find(exp.Mul) for agg in tree.find_all(exp.Sum)
            ):
                result["weighted"] = True
        if any(s.kind == "ratio" for s in goal.slots):
            result["decimal"] = bool(tree.find(exp.Div))
        if "fee" in goal.checks:
            if any(
                t.name.lower() == "trans_type"
                for w in tree.find_all(exp.Where)
                for t in w.find_all(exp.Column)
            ):
                result["fee"] = False
            elif any(c.name.lower() == "fee_amount" for c in tree.find_all(exp.Column)):
                result["fee"] = True
        if goal.bounds:
            constants = {
                Decimal(v.this)
                for v in tree.find_all(exp.Literal)
                if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", v.this)
            }
            wanted = {Decimal(v) for v in goal.bounds}
            if not wanted <= constants:
                # 整数的严格与非严格相邻边界可能等价，缺乏证据时不发出否定结论。
                if any(
                    x not in constants and x - 1 not in constants and x + 1 not in constants
                    for x in wanted
                ):
                    result["threshold"] = False
            else:
                result["threshold"] = True
        confirmed = set()
        for scope in traverse_scope(tree):
            sources = {
                a.lower(): s.name
                for a, (_, s) in scope.selected_sources.items()
                if isinstance(s, exp.Table)
            }
            if not isinstance(scope.expression, exp.Select):
                continue
            for j in scope.expression.args.get("joins", ()):
                on = j.args.get("on")
                if not on or on.find(exp.Or):
                    continue
                pairs = set()
                for eq in on.find_all(exp.EQ):
                    lhs, r = eq.this, eq.expression
                    if not isinstance(lhs, exp.Column) or not isinstance(r, exp.Column):
                        continue
                    if not lhs.table or not r.table:
                        continue
                    left, right = sources.get(lhs.table.lower()), sources.get(r.table.lower())
                    if (
                        left
                        and right
                        and left != right
                        and {lhs.name.lower(), r.name.lower()}
                        in (
                            {"order_id", "user_id"},
                            {"goods_id", "user_id"},
                            {"order_id", "goods_id"},
                        )
                    ):
                        result["join"] = False
                    if left and right and left != right:
                        pairs.add((left, right, lhs.name, r.name))
                        pairs.add((right, left, r.name, lhs.name))
                for a, b, x, y in goal.edges:
                    if (a, b, x, y) in pairs:
                        confirmed.add((a, b, x, y))
                    elif any(edge[:2] == (a, b) for edge in pairs):
                        result["join"] = False
        if confirmed and confirmed == set(goal.edges):
            result.setdefault("join", True)
        return result
    except (KeyError, TypeError, ValueError, SqlglotError, RecursionError, AttributeError):
        return {}
