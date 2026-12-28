"""与表名、方言和候选实现无关的操作。只把可定位到作用域的要求归入约束。"""

from __future__ import annotations

from dataclasses import dataclass
import re


def number(s: str) -> int:
    """正整数，中文支持一至九十九。"""
    s = s.replace("两", "二")
    if re.fullmatch("[1-9][0-9]{0,8}", s):
        return int(s)
    digits = "一二三四五六七八九"
    if len(s) == 1 and s in digits:
        return digits.index(s) + 1
    if re.fullmatch(f"[{digits}]?十[{digits}]?", s):
        tens, ones = s.split("十")
        return (number(tens) if tens else 1) * 10 + (number(ones) if ones else 0)
    raise ValueError("无法确定正整数")


@dataclass(frozen=True, slots=True)
class Condition:
    scope: str
    field: str
    op: str
    value: int


@dataclass(frozen=True, slots=True)
class ShareThreshold:
    """以万分之一为单位，保留尚需编译器绑定的其余语义。"""

    op: str
    value: int
    remainder: str


@dataclass(frozen=True, slots=True)
class Metric:
    operation: str
    field: str
    partition: tuple[str, ...] = ()
    comparison: str = ""


_FIELDS = {
    "开户渠道": "open_channel",
    "支付渠道": "pay_channel",
    "账户类型": "account_type",
    "币种": "currency_code",
    "交易类型": "trans_type",
    "风险等级": "risk_level",
    "城市编码": "city_code",
    "类目ID": "category_id",
    "录入人": "create_operator",
}
_TERMS = {
    "没设到期时间": "没有到期时间",
    "不核对到期时间": "不看到期",
    "用户ID较小的排前面": "用户ID升序",
    "用户ID较大的排前面": "用户ID降序",
    "工单均值": "平均工单数",
    "月份去重数": "月份数",
    "抛开已删": "排除已删",
    "去除已删": "排除已删",
    "RFM分数": "RFM评分",
    "创建这条记录的人": "录入人",
    "创建人": "录入人",
    "其余户数": "剩余户数",
    "每日": "每天",
    "逐日": "每天",
    "可用金额": "可用余额",
    "份额": "占比",
    "户均值": "平均值",
    "户均余额": "平均余额",
    "户均可用余额": "平均可用余额",
    "资金帐号": "资金账号",
    "对象编号": "对象ID",
    "不考虑到期时间": "不看到期",
    "不考虑有效期": "不看到期",
    "不看有效期": "不看到期",
    "过期的也参与": "不看到期",
    "到期与否都算": "不看到期",
    "高出的金额": "高出的差额",
    "排在它前一位": "上一名",
    "前一户": "上一名",
    "上一户": "上一名",
    "前一位": "上一名",
    "上一位": "上一名",
    "删掉的记录不算": "排除已删",
    "经手人": "录入人",
    "录入人员": "录入人",
    "按类型和币种": "按账户类型和币种",
    "工单总量": "工单总数",
    "客户编号": "用户ID",
}
_WORDS = re.compile("|".join(sorted(_TERMS, key=len, reverse=True)))
_NUM = r"([一二两三四五六七八九十]{1,3}|[1-9][0-9]{0,5})"
_REL = {
    "至少": ">=",
    "不低于": ">=",
    "最少": ">=",
    "不超过": "<=",
    "最多": "<=",
    "超过": ">",
    "多于": ">",
    "大于": ">",
    "低于": "<",
    "不足": "<",
    "少于": "<",
    "小于": "<",
    "等于": "=",
}
_NEGATE = {">": "<=", ">=": "<", "<": ">=", "<=": ">", "=": "<>"}


def _bound(text, scope, field, prefix, unit):
    # 只接受一次、方向明确的数量，不从区间、示例和多个相互矛盾的条件中猜边界。
    rel = "|".join(_REL)
    matches = list(
        re.finditer(
            rf"(?:{prefix})(?:({rel}){_NUM}(?:{unit})|{_NUM}(?:{unit})(以上|或更多|及以上))", text
        )
    )
    if len(matches) != 1:
        return
    m = matches[0]
    try:
        v = number(m[2] or m[3])
    except ValueError:
        return
    op = _REL[m[1]] if m[1] else ">="
    before = re.split("[,。;!?]", text[: m.start()])[-1]
    after = re.split("[,。;!?]", text[m.end() :])[0]
    neg = "跳过|不要|剔除|排除|略过|不算|不计|去掉|忽略|过滤掉|不含"
    # “至少三张且不超过四张”是一个区间，不能截取其中一端。
    if re.match(rf"(?:并且|且|同时|和|或|到|至|~|-)?(?:{rel})?{_NUM}(?:{unit})", after):
        return
    prefix_neg = re.search(rf"(?:{neg})(?:所有|那些|其中)?$", before)
    postfix_neg = re.match(rf"(?:的)?(?:用户|客户|人)?(?:先|一律|都)?(?:{neg})", after)
    if (prefix_neg and postfix_neg) or re.search(
        rf"(?:不|别|勿|不要|不用|无需|并非|无须|没有)(?:再)?(?:{neg})", before + after
    ):
        return
    if (
        re.search("并非|不是|除了|未满|不满足|无需|不必|不要|排除|剔除|不含|忽略", before)
        and not prefix_neg
    ):
        return
    if prefix_neg or postfix_neg:
        op = _NEGATE[op]
    yield Condition(scope, field, op, v)


def _negated(t, phrase):
    exclusion = "(?:排除|忽略|不要|不计|剔除|不算|不含|不看|去掉|略过|跳过|过滤掉|不包括|除了)"
    subject = "(?:所有|全部|已经|已|那些|其中|状态是|状态为|交易|流水|的|标记为|标为|这类){0,3}"
    return re.search(
        rf"{exclusion}{subject}{phrase}|{phrase}(?:的)?(?:流水|交易|用户|客户|记录)?(?:都|先)?(?:{exclusion}|除外|不参与)",
        t,
    )


def _conditions(t, has):
    if has(
        "未删|排除(?:所有|全部)?已删|忽略已删|不看已删|剔除已删|已删.{0,10}(?:不算|排除|不计|不参与|除外|不要)"
    ) and not has("不排除|不剔除|包括已删|保留已删|只看已删|不是不看已删"):
        yield Condition("row", "is_deleted", "=", 0)
    if (
        has("成功")
        and not _negated(t, "成功")
        and has("交易|转账|流水|充值|提现")
        and not has(
            "未成功|不成功|成功率|非成功|从未|失败|状态不限|是否成功|成功与否|没有成功|没成功|不论|不分状态|不看成功"
        )
    ):
        # “其中成功的”只限制度量，不能直接下推到 WHERE。
        scope = "subset" if has("其中|占比|比例|分别|全部流水|所有流水|总笔数") else "row"
        yield Condition(scope, "trans_status", "=", 1)  # 1 表示逻辑成功，元数据决定实际状态编码
    if (
        has("流失")
        and not _negated(t, "流失")
        and has("客户|用户")
        and not has(
            "是否|流失率|按流失|所有用户|所有客户|流失人数|分别|其中|排除流失|不看流失|非流失|不是|或者|无论|不管|不限|除外|(?<!未)流失.{0,8}未流失|未流失.{0,8}(?<!未)流失"
        )
    ):
        active = has("未流失|还没流失|没有流失")
        if active or has("流失的?(?:用户|客户)"):
            yield Condition("row", "is_churned", "=", int(not active))
    score_text = re.sub(
        r"((?:RFM|rfm)评分(?:至少|不低于|大于|小于|不超过|超过|低于|等于)[0-9]{1,3})(?=的|[,。;!?]|$)",
        r"\1分",
        t,
    )
    yield from _bound(score_text, "row", "rfm_score", "(?:RFM|rfm)评分", "分")
    tickets = list(_bound(t, "row", "support_tickets", "(?:客服)?工单(?:量|数)?", "张|次|个"))
    yield from tickets
    if (
        not tickets
        and has("(?:提(?:交)?过|有过|有(?=客服工单的(?:人|用户|客户)))(?:客服)?工单")
        and not has(
            "没|未|无|排除|不含|不曾|是否|不要求|从来不|其中|占比|或者|工单(?:至少|超过|最多(?!的)|不到)|[0-9一二两三四五六七八九十]+张"
        )
    ):
        yield Condition("row", "support_tickets", ">", 0)
    if has("人数|多少人|几人|买家数|账户数|用户数|几户"):
        yield from _bound(
            t,
            "group",
            "frequency",
            "(?:录入|录|下单|下过|购买|买|交易|提交|办理)(?:过|了)?",
            "条|单|笔|次",
        )
    top = re.findall(rf"前{_NUM}(名|档|位)", t)
    if len(top) == 1 and not has("前一位|前一名|前一档|不取前|排除前|跳过前|除了前|不含前"):
        try:
            n = number(top[0][0])
        except ValueError:
            return
        yield Condition("window", "rank", "<=", n)


def _targets(t):
    """对象编码只绑定同一子句中的一个角色。双向描述均可，歧义时放弃。"""
    by_role = {}
    for part in re.split(r"[,。;、!?]|或者|或|以及|且", t):
        roles = [
            role
            for phrase, role in (("用户ID", "user_id"), ("资金账号", "account_no"))
            if phrase in part
        ]
        kinds = re.findall(r"类型(?:编码)?(?:为|是|等于)?([1-9]\d{0,2})(?!\d)", part)
        if len(roles) == len(kinds) == 1:
            by_role.setdefault(roles[0], set()).add(int(kinds[0]))
    return tuple((k, next(iter(v))) for k, v in by_role.items() if len(v) == 1)


def grouped_outputs(text, labels):
    """“按 A、B 列出指标”通常同时展示 A、B。仅在清单全为聚合指标时补齐。"""
    labels = tuple(labels)
    if re.search(
        r"只(?:需|要|列|返回|输出)|仅(?:要|列|返回|输出)|不(?:要|用|含|显示|列|输出|返回)|"
        r"省略|隐藏|无需|去掉|排除|合并|再按|(?:共|仅需).{1,3}列",
        text,
    ):
        return labels
    metric = (
        r"(?:不同|去重)?(?:用户|买家|顾客|客户|商品|订单|交易)(?:人|笔|款|种)?数"
        r"|(?:不同|去重)?(?:付款|收款)人数|(?:转账|交易)本金(?:合计|总额)"
        r"|订单量|人数|(?:支付|实付|付款|退款|交易|销售)(?:总额|金额合计|额合计)"
    )
    if not labels or not all(re.fullmatch(metric, part) for part in labels):
        return labels
    groups = re.findall(
        r"(?:^|[。;,!?]|请)按(?:照)?([^。;,!?]{1,32}?)(?:分组)?(?:列出|输出|返回|展示|给出)",
        text,
    )
    if len(groups) != 1:
        return labels
    dimensions = re.split("、|和|与", groups[0])
    patterns = (
        r"(?:买家|用户|顾客|客户)?性别", r"(?:商品)?(?:类目|品类|类别)(?:ID|编号)",
        r"(?:注册)?城市(?:编码|代码)", r"省份?(?:编码|代码)", r"(?:买家|用户)(?:ID|编号)",
        r"商品(?:ID|编号)", r"支付渠道", r"交易类型", r"账户类型",
        r"(?:(?:付款|收款)方)?开户渠道", r"(?:账户|交易)?币种",
    )
    kinds = {p for part in dimensions for p in patterns if re.fullmatch(p, part, re.I)}
    if len(kinds) != len(dimensions):
        return labels
    return (*dimensions, *labels)


def _outputs(text):
    # 只认可一处完整的输出清单，遇到说明性续句或组合条件不推断宽度。
    explicit = re.findall(
        r"(?:列出|输出|返回|给出|只列出?|请列出?|展示|列明|写明|要有)[:]?([^。!?;]+)", text
    )
    if len(explicit) != 1 or "、" not in explicit[0]:
        return ()
    phrase, _, rest = explicit[0].partition(",")
    if re.search(
        r"另外|同时|额外|另列|只需要|不用|不要|包括|不列|无需|只在|也列|改成|再加|再给|占[^、]*[和与][^、]*之和|和.*(?<![之总])和|既|各自|各有|以及.*以及",
        phrase,
    ) or re.search("^(?:及|和|以及|与|还有|另|并|加|再)", rest):
        return ()
    # “及”仅在两个独立聚合指标之间作分隔符，避免拆分“涉及、以及、以上”等短语。
    phrase = re.sub(r"(?<=数)及(?=(?:交易|转账)本金(?:合计|总额)$)", "、", phrase)
    if re.search(
        "参与|涉及|[二两三四五六七八九十](?:项|个|类|种)|[与和].{1,15}(?:的差|之差|比值|差距)|以及|及|、但|只取|至少|超过|先按|各列|合并",
        phrase,
    ):
        return ()
    parts = tuple(re.split(r"、|(?<![合之总])和|(?<!它)与", phrase))
    if len(set(parts)) != len(parts) or not all(
        0 < len(x) <= 24
        and not re.search(
            r"等$|[0-9]项|[一二三四五六七八九]列|各自|不含|除了|(?:一行|只选|要求)|合$|总$|之$|^计|^占|^及",
            x,
        )
        for x in parts
    ):
        return ()
    return grouped_outputs(text, parts)


@dataclass(frozen=True, slots=True)
class SemanticIR:
    text: str
    dimensions: tuple[str, ...]
    roles: tuple[tuple[str, int], ...]
    predicates: tuple[Condition, ...]
    metrics: tuple[Metric, ...]
    operations: tuple[str, ...]
    outputs: tuple[str, ...] = ()

    def condition(self, field, scope="row"):
        matches = [x for x in self.predicates if x.field == field and x.scope == scope]
        return matches[0] if len(matches) == 1 else None

    def share_threshold(self) -> ShareThreshold | None:
        """将一处明确的份额门槛转换为万分比。包含否定、第二边界或换算歧义时不猜测。"""
        ops = {
            **_REL,
            "达到": ">=",
            "高于": ">",
            "不高于": "<=",
            "大于等于": ">=",
            "小于等于": "<=",
            "不小于": ">=",
            "不大于": "<=",
        }
        literal = r"(?:[一二两三四五六七八九十1-9]成|10成|[1-9][0-9]?%|100%|0[.][0-9]{1,4})"
        t = self.text
        patterns = list(
            re.finditer(
                rf"({'|'.join(sorted(ops, key=len, reverse=True))})({literal})(?![0-9.半])", t
            )
        )
        if len(patterns) != 1 or len(re.findall(literal, t)) != 1:
            return
        m = patterns[0]
        if re.search(
            "(?:不|未|没|无|非|并非|没有|不到)$|无需|排除|去掉|不要|剔除|不是|未达到|达不到|不到|不满足|并非|忽略|未满",
            re.split("[,。;!?]", t[: m.start()])[-1],
        ):
            return
        if re.match(
            r"(?:的)?(?:用户|客户|人|买家)?(?:一律|全部|全都|都|先)?(?:不要|除外|不计|排除|忽略|不算|剔除|去掉|不列|略过|不含|多|左右|至|到|和|以下|以上|[~-])",
            t[m.end() :],
        ):
            return
        value = m[2]
        if value.endswith("成"):
            amount = number(value[:-1]) * 1000
        elif value.endswith("%"):
            amount = int(value[:-1]) * 100
        else:
            amount = int(value[2:].ljust(4, "0"))
        if amount > 0:
            return ShareThreshold(ops[m[1]], amount, t[: m.start()] + t[m.end() :])

    @classmethod
    def parse(cls, normalized: str):
        t = _WORDS.sub(lambda m: _TERMS[m[0]], normalized)

        def has(pattern):
            return re.search(pattern, t, re.I) is not None

        dims = tuple(dict.fromkeys(_FIELDS[m[0]] for m in re.finditer("|".join(_FIELDS), t)))
        metrics = []
        layers = []
        if has("按月|逐月|每月|归月|自然月|年月|YYYY-MM(?!-)") and not has(
            "不按月|不分月|无需归月"
        ):
            layers.append("month")
        if has("按天|每天|自然日|按日|当天"):
            layers.append("day")
        if has("至少.{1,3}(次|笔|单|条)|或更多|及以上|每笔.{0,8}都|每次.{0,8}都") and has(
            "人数|买家数|账户数|几人|多少人|用户数|每户"
        ):
            layers.append("qualify_group")
        if (
            has("(?:同一[个种]?|唯一的?|只有一[个种])(?:支付|交易|开户)?(?:渠道|类型|城市|币种)")
            and has("全部|所有|集中|都在|只用过")
            and has("渠道|类型|城市|币种")
        ):
            layers.append("unique_group")
        if (
            has("每笔|每次|每一笔")
            and has("都(?:要|大于|小于|超过|不低于|为正)|全都")
            and has("至少|才算|均需")
        ):
            layers.append("universal")
        if (
            has("同档|同一档|不跳号|密集排名|第.{0,2}个不同金额|连续编号")
            and has("前[一二两三四五六七八九十1-9]|第.{0,2}个不同|不跳号")
            and not has("不保留并列|并列.{0,6}按|(?<!不)跳号|同档只取|只取一条|同额.{0,5}按")
        ):
            layers.append("dense")
        if has("之后|后续|后来|剩余") and has("第几次|序号|第几笔") and has("几次|笔数|次数"):
            layers.append("remaining")
        if has("上一次|上一名|上一笔|前一笔|上一期|前一次|上一个") and has(
            "差距|差额|差值|多出|少了|相差|多了|少付|多付|差了多少"
        ):
            layers.append("previous_delta")
        if (
            has("余额|本金|金额|销售额|评分|工单")
            and has("平均|均值")
            and has("低于|高于|大于|小于|超过")
        ):
            field = next(
                k
                for pattern, k in [
                    ("可用余额", "balance"),
                    ("本金", "trans_amount"),
                    ("净销售额", "net_sales_amount"),
                    ("支付金额", "pay_amount"),
                    ("评分", "rfm_score"),
                    ("工单", "support_tickets"),
                    ("", ""),
                ]
                if has(pattern)
            )
            op = "<" if has("低于|小于") else ">"
            if field and not has("不低于|不超过|大于等于|小于等于|不高于|不大于"):
                whole = has("整体|总体|全部账户|全体") and has("该币种|同币种|每种币种")
                metrics.append(Metric("avg", field, ("currency_code",) if whole else dims, op))
                layers.append("group_baseline" if whole else "row_baseline")
        if (
            has("最常见|众数|出现(?:次数)?最多|下几单的(?:用户|人)最多")
            and has("流失")
            and has("近30天(?:的)?(?:订单数|下单次数|下几单)")
        ):
            metrics.append(Metric("mode", "orders_30d", ("is_churned",)))
        if (
            has("占比|比例")
            and has("可用余额(?:和|与|加上?|[+])冻结(?:余额|金额)")
            and has("(?:该|同|本|各|每种)币种")
        ):
            metrics.append(Metric("share", "assets", ("currency_code",)))
        if has("累计|逐笔累加|截至") and has("每笔|逐笔|每次|截至本|依次|顺序|之前"):
            layers.append("running")
        if has("去重|不同") and has("数|多少|几"):
            layers.append("distinct")
        if (
            has("按.+汇总|按.+统计|每.{0,6}列|每.{0,6}给出")
            and has("人均|平均|户均")
            and has("每人|每户|每个|每位")
            and has("等权|每人一票|先.{0,15}再.{0,15}平均")
        ):
            layers.append("nested_mean")
        if (
            has("全站|大盘")
            and has("多行|重复|多次|只算一遍|算一次|只取一次")
            and has("每天|按天|日期")
        ):
            layers.append("deduplicate_daily")
        if (
            has("分档|分层|档位|分段")
            and has("档|层|段")
            and has("累计支付金额|累计实付金额")
            and not has("不要|无需|不希望|不含|排除|除去|不列|不用")
        ):
            metrics.append(Metric("avg" if has("人均|平均") else "sum", "total_pay_amount"))
        if (
            has("每组|每种|每类|按|各")
            and has("不同|去重")
            and not has("不用去重|无需去重|不去重|相同|有几种不同金额|不同币种分别|多少个不同的")
        ):
            for phrase, k in (
                ("支付渠道", "pay_channel"),
                ("城市", "city_code"),
                ("交易类型", "trans_type"),
                ("买家", "user_id"),
                ("账号", "account_no"),
                ("用户", "user_id"),
                ("类目", "category_id"),
            ):
                if has(
                    rf"(?:不同的?(?:本方)?{phrase}(?:数|人数|数量)|{phrase}(?:ID)?去重数|去重{phrase}(?:数|人数|数量))"
                ):
                    metrics.append(Metric("distinct", k))
        return cls(
            t,
            dims,
            _targets(t),
            tuple(_conditions(t, has)),
            tuple(metrics),
            tuple(layers),
            _outputs(t),
        )

    def guidance(self):
        hints = {
            "nested_mean": "先按每个独立主体汇总，再在外层按分组等权计算平均，不按明细条数加权。",
            "deduplicate_daily": "重复出现的全站指标按统计日先保留一份，再跨日求和，不能对金额本身去重。",
            "universal": "先圈定有效明细，按主体汇总后验证整组都符合条件。不能提前过滤掉不符合的明细。",
            "remaining": "同一分区内先算 ROW_NUMBER 和无排序的 COUNT(*) OVER，后续次数用总数减当前序号。",
            "group_baseline": "先在完整总体算分区基准，再按更细维度分组比较，不要把同一组的两个均值相减。",
            "previous_delta": "分区内按题定顺序取 LAG 前值，最终输出要相减得到差额，首行按要求处理空值。",
        }
        return [hints[k] for k in self.operations if k in hints]
