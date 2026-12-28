"""将流水指标绑定到明细、时间窗口或预聚合。金额的条件、统计值和排序键共享字段绑定。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re

from .aggregate_repair import _unique_key
from .relational import Join, Layer, conditional, number, over
from .transaction_layers import (
    _FIELDS,
    _SEPARATOR,
    _lists,
    _OPERATORS,
    _count,
    _outputs,
    _project,
    _rank_groups,
    _sum_if,
    amount,
    bind_parties,
)

_DIMENSIONS = {
    "unit_key": "currency_code",
    "method": "pay_channel",
    "kind": "trans_type",
    "acct": "account_no",
    "event_no": "trans_no",
}


def _detail(event, cols):
    return {k: f"t.{event[_DIMENSIONS[k]]}" for k in cols if k in _DIMENSIONS}


@dataclass(frozen=True)
class _Amount:
    name: str
    label: str


_AMOUNTS = (
    _Amount("actual_amount", r"(?:交易)?实际(?:到账(?:/|或|和)?扣减|收付|发生)?金额"),
    _Amount("trans_amount", r"(?:交易)?本金(?:金额)?"),
    _Amount("fee_amount", r"(?:交易)?手续费(?:金额)?"),
    _Amount("balance_after", r"(?:交易|流水)后(?:的|账户)?余额"),
)

_ORDER = r"升序|降序|从小到大|从大到小|由高到低|由低到高|从低到高|从高到低"
_RANGE = "|".join(sorted(_OPERATORS, key=len, reverse=True))
_NUMBER = r"[0-9]{1,12}(?:[.][0-9]{1,4})?(?![0-9A-Za-z.,百千万亿%倍角分厘点])"


def _interval(text, measure):
    """区间的两端必须指向同一字段，不能把正数与非零混为一谈。"""
    text = re.sub(r"(?<=\d),(?!\d)", "。", text)
    label = measure.label
    if re.search(
        r"或|不含(?:[1-9]|[0零]以外)|负数|不为正|以下|以上|包含零|零也|不限|排除(?!已删)|不计正|不(?:取|算|看)正|忽略正|无需|不是",
        text,
    ):
        return
    constraints = []
    # 只看相邻金额条件，不从其他数值猜测阈值。
    token = rf"(?:{label}|(?:并?且|同时|但)(?:{label})?)({_RANGE})({_NUMBER})"
    for m in re.finditer(token, text):
        if re.search(
            "不含|忽略|去掉|剔除|不看|排除|不必|不要|不取|并非|除了",
            text[max(0, m.start() - 3) : m.start()],
        ):
            return
        constraints.append((_OPERATORS[m[1]], Decimal(m[2])))
    if len(constraints) != len(re.findall(_RANGE, text)):
        return
    if re.search(rf"正{label}|{label}(?:为正|是正数|须为正)", text):
        if not any(op == ">" and n >= 0 or op == ">=" and n > 0 for op, n in constraints):
            constraints.append((">", Decimal(0)))
    low = [(op, v) for op, v in constraints if op.startswith(">")]
    high = [(op, v) for op, v in constraints if op.startswith("<")]
    if len(low) != 1 or len(high) != 1 or low[0][1] >= high[0][1]:
        return
    if (low[0] == (">=", 0)) and re.search("不为[0零]|非零|不含零", text):
        return
    residual = re.sub(token, "", text)
    if re.search(
        r"[0-9]|[零一二三四五六七八九十]元|千|万|亿|分币|倍|%", re.sub(r"不为0|非0", "", residual)
    ):
        return
    return tuple(f"{op} {n:f}" for op, n in constraints)


def _bounded_detail(q, e, where, measure):
    if (
        measure.name == "balance_after"
        or not q.needs("交易单号|流水号", _RANGE)
        or q.needs(
            "笔数|总额|合计|汇总|累计|前[一二两三四五六七八九十]|时间|日期|按天|平均|每个|去重|只计|非空|"
            "最高|最低|第一|排名|可用|开户|收付|渠道为|类型为|币种为|按月|按日|区分|[正负]余额"
        )
    ):
        return
    interval = _interval(q.text, measure)
    if not interval:
        return
    labels = {k: _FIELDS[k] for k in _DIMENSIONS}
    labels["amount_value"] = measure.label
    cols = _outputs(q.text, (), **labels)
    if not {"event_no", "amount_value"} <= set(cols):
        return
    value = amount(e, measure.name)
    fields = {**_detail(e, cols), "amount_value": value}
    order = []
    for key, label in labels.items():
        for m in re.finditer(rf"(?:{label})(?:按)?({_ORDER})", q.text):
            if key not in fields or any(k == key for _, k, _ in order):
                return
            desc = m[1] in ("从大到小", "降序", "由高到低", "从高到低")
            order.append((m.start(), key, " DESC" if desc else " ASC"))
    if len(order) != len(re.findall(_ORDER, q.text)) or q.needs("倒序|先后|逆序|正序|优先|在前"):
        return
    if not order and q.needs("排名|排序"):
        return
    return Layer(
        e,
        _project(cols, fields),
        alias="t",
        where=(where, *(f"{value} {bound}" for bound in interval)),
        order=tuple(fields[k] + direction for _, k, direction in sorted(order)),
        label="在同一笔流水上同时校验上下界",
    ).candidate("金额区间和交易类型分别绑定，仅对指定金额字段应用上下界。")


def _running_gap(q, e, where, measure):
    """截至某笔的峰值或谷值，先固定完整的顺序键和行边界，再按题意确定减数。"""
    if not q.needs(
        "逐笔|每一?笔",
        "创建时间",
        "截至本笔|截至当前|到本笔为止|到当前这?笔|含本笔",
        "本方账号|资金账号",
        "交易单号(?:按)?(?:升序|正序|由小到大)",
        "交易币种|流水币种",
    ) or q.needs(
        "单日|日期|每天|当日|按天|按月|分日|跨币种|不(?:区)?分(?:交易)?币种|合并|下一|同额|渠道|并列|"
        "降序|倒序|从晚到早|从大到小|不含本笔|本笔之前|不包括本笔|绝对|去重|分交易类型|可用|[0-9]|"
        + _RANGE
    ):
        return
    if not _unique_key(e.fields, e["trans_no"].lower()) or e.field("create_time").get(
        "is_nullable"
    ):
        return
    peak = q.needs("最高|最大|峰值")
    if peak == q.needs("最低|最小|谷值"):
        return
    edge = r"(?:最高|最大|峰值)" if peak else r"(?:最低|最小|谷值)"
    here = r"(?:本笔|当前(?:这笔)?|该笔)"
    noun = rf"(?:{measure.label}|余额)" if measure.name == "balance_after" else measure.label
    edge_term = rf"(?:{edge}(?:的)?(?:{noun})?|{noun}的?{edge}值?)"
    current = rf"{here}(?:的)?{noun}"
    diff = rf"{edge_term}减去?{current}"
    inverse = rf"{current}减去?(?:(?:截至|截止|到){here}(?:为止)?的?)?{edge_term}"
    if q.needs(diff) == q.needs(inverse):
        return
    cols = _outputs(
        re.sub(r",(?=以及|和|与|及)", "", q.text),
        ("event_no", "acct", "unit_key"),
        amount_value=rf"(?:{here}的?)?{measure.label}",
        gap=rf"(?:(?:截至|截止|到){here}(?:为止)?的?)?(?:{diff}|{inverse})(?:的?(?:差值|差额|结果))?",
    )
    if not {"event_no", "gap"} <= set(cols):
        return
    fields = _detail(e, (*cols, "acct", "unit_key"))
    value = amount(e, measure.name)
    stamp = f"t.{e['create_time']}"
    edge_value = over(
        f"{'MAX' if peak else 'MIN'}({value})",
        (fields["acct"], fields["unit_key"]),
        (stamp, fields["event_no"]),
        "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW",
    )
    fields.update(
        amount_value=value,
        gap=f"{edge_value}-{value}" if q.needs(diff) else f"{value}-{edge_value}",
    )
    return Layer(
        e, _project(cols, fields), alias="t", where=(where,), label="在账号和币种内逐笔计算累计极值"
    ).candidate("按创建时间和交易单号确定窗口边界，计算截至当前流水的极值差。")


def _leaders(q, e, where):
    """以维度内的成功笔数选出领先组，账号数独立去重，不参与并列判断。"""
    if not q.needs(
        "笔数|次数",
        "最多|最少|最高|最低|排(?:名)?第一",
        "并列.{0,6}(?:全|都|保留)|同时胜出.{0,7}(?:全|都)|同样多.{0,5}都",
        "每[个种]?|各|按",
    ) or q.needs(
        "金额|合计|至少|超过|少于|前[一二两三四五六七八九十0-9]|强制|仅取|一条|只留|只取|只选|排序|升序|降序|"
        "时间|日期|开[户通]|不(?:区)?分|每天|每月|按日|按月|按天|每户|账号最多|账号数最多|平均|账号数最少|"
        "只看渠道|[0-9]|同一个|不保留|排除并列|去掉并列|打破|按账号|渠道为|类型为"
    ):
        return
    high = q.needs("最多|最高|排(?:名)?第一")
    if high == q.needs("最少|最低"):
        return
    if not q.needs(
        r"(?:笔数|次数)(?:(?:为|是|排)?最[少多高低]|排(?:名)?第一)|最[少多高低]的?(?:成功)?(?:交易|流水)?(?:笔数|次数)"
    ):
        return
    dims = {"method": "支付渠道", "kind": "交易类型", "unit_key": "(?:交易|流水)?币种"}
    keys = [key for key, pattern in dims.items() if q.needs(pattern)]
    if len(keys) != 2:
        return
    partitions = [key for key in keys if q.needs(rf"(?:每[个种]?|各[个种]?|按|分){dims[key]}")]
    if len(partitions) != 1:
        return
    cols = _outputs(
        q.text,
        (*keys, "event_count"),
        acct_count=r"(?:(?:通过|用)(?:该|这个)?渠道(?:在(?:该|本)?币种下|成功(?:办理|完成)?(?:该|本)?币种交易的))?(?:交易成功的|成功交易的|涉及的)?(?:(?:不同的?|去重的?)(?:本方|资金)?账号|(?:本方|资金)?账号去重)(?:数量|数)",
    )
    if not {*keys, "event_count"} <= set(cols):
        return
    axes = _detail(e, keys)
    values = dict(**axes, event_count="COUNT(*)")
    if "acct_count" in cols:
        values["acct_count"] = _count(f"t.{e['account_no']}")
    aggregates = Layer(
        e,
        values,
        alias="t",
        group=tuple(axes.values()),
        where=(where,),
        label="按完整维度统计笔数与独立账号数",
    )
    ranked = _rank_groups(aggregates, partitions, (("event_count", high),), dense=True)
    return ranked.filter_rows(
        "leaders", cols, "tier_no=1", label="在指定维度内保留全部并列组"
    ).candidate("先分组计数，再按指定维度分区，只以笔数确定并列名次。")


def _periodic(q, e, where, measure, accounts, active):
    """周期的定义同时约束时间键、统计期数和极值的粒度。"""
    monthly = q.needs("每月|自然月|按月|单月")
    if monthly == q.needs("每日|每天|自然日|按日|按天|单日"):
        return
    unit = "月" if monthly else "日"
    count = r"(?:自然月数|月数|月份数)" if monthly else r"(?:自然日数|天数|日期数)"
    span = rf"(?:单{unit}|每{unit}|{unit})"
    if (
        measure.name == "balance_after"
        or not q.needs(
            "创建时间",
            "本方账号",
            "合计|总额|汇总|总和",
            count,
            "最高|最低|最大|最小",
            "(没有|无|没发生).{0,10}(?:也|保留|仍)",
            "填[0零]|补[0零]|记[0零]",
            "交易币种.{0,5}账户(?:币种)?(?:一致|相同|匹配)|账户币种.{0,5}交易币种(?:一致|相同|匹配)|同币种",
        )
        or q.needs(
            "不同币种|不(?:区)?分|合并币种|跨币种|多币种|忽略币种|对方|用户|开户|账号数|并列|日期升序|单笔|"
            "按周|少于|超过|至少|最多|正手续费|大于|小于|不为|非零|笔数|平均|排序|升序|降序|[1-9]|NULL|支付渠道|交易类型|年度|更新时间"
        )
    ):
        return
    peak = q.needs("最高|最大")
    if peak == q.needs("最低|最小"):
        return
    func = "MAX" if peak else "MIN"
    edge = "(?:最高|最大)" if peak else "(?:最低|最小)"
    cols = _outputs(
        q.text,
        ("acct", "unit_key"),
        period_count=rf"(?:发生过?|有)?(?:这类|此类|符合条件的?)?(?:成功)?(?:交易|流水)?的?(?:不同)?{count}|活跃{count}",
        edge_amount=rf"(?:{edge}的?{span}?(?:成功)?(?:{measure.label})?(?:总额|合计|总和)|{span}(?:{measure.label})?(?:总额|合计|总和)的?{edge}值?)",
    )
    if set(cols) != {"acct", "unit_key", "period_count", "edge_amount"}:
        return
    a = accounts(False)
    if e.field("create_time").get("is_nullable") or e.field("currency_code").get(
        "column_type"
    ) != a.field("currency_code").get("column_type"):
        return
    stamp = f"t.{e['create_time']}"
    keys = {
        **_detail(e, ("acct", "unit_key")),
        "period_key": f"SUBSTR({stamp},1,7)" if monthly else f"DATE({stamp})",
    }
    periods = Layer(
        e,
        {**keys, "period_total": f"SUM({amount(e, measure.name)})"},
        alias="t",
        where=(where,),
        group=tuple(keys.values()),
        label=f"按本方账号、流水币种和自然{unit}预聚合",
    )
    dims = dict(acct=f"a.{a['account_no']}", unit_key=f"a.{a['currency_code']}")
    joined = " AND ".join(f"{expr}=d.{k}" for k, expr in dims.items())
    values = {
        **dims,
        "period_count": "COUNT(d.period_key)",
        "edge_amount": f"COALESCE({func}(d.period_total),0)",
    }
    return Layer(
        a,
        _project(cols, values),
        alias="a",
        joins=(Join(periods, "d", joined, left=True),),
        where=(active(a, "a"),),
        group=tuple(dims.values()),
        label="保留完整账户集，再计算有流水的期数和周期极值",
    ).candidate(f"同币种流水按自然{unit}先合计再比较，空账户按要求补零。")


def _optional_party(q, e, where, accounts, active):
    if not q.needs("每一?笔|逐笔", "交易单号", "NULL|留空|空值", "用户ID") or q.needs(
        "同币种|相同币种|同一人|自转|本人|按天|按日|排序|升序|降序|只看本方|时间|日期|"
        "正常|风险等级为|风险等级是|高风险|中风险|低风险|不保留|两端都|双方都能|[0-9]|合并|去重|累计|总数|汇总"
    ):
        return
    # 分别解析“查不到某角色”和“某角色查不到”。同一角色不能既是必需又是可选。
    role = r"([收付]款)(?:方|人|账户)"
    missing = r"(?:查不到|找不到|(?:没(?:有)?|未)(?:查|找|匹配)到|匹配不到)"
    found = r"(?:必须|需要)(?:能)?(?:查到|找到|匹配到)"
    mandatory = set(re.findall(found + role, q.text) + re.findall(role + found, q.text))
    optional = set()
    for pattern in (missing + role, role + missing):
        for name, disposition in re.findall(
            pattern
            + r"(?:的|时|就|则|也|仍然?|依旧|还要|要|该笔){0,5}(不列|不显示|不算|跳过|排除|保留|列出?|显示|也要)",
            q.text,
        ):
            (
                mandatory if disposition in {"不列", "不显示", "不算", "跳过", "排除"} else optional
            ).add(name)
    if len(optional) != 1 or len(mandatory) != 1 or mandatory == optional:
        return
    a = accounts(True)
    parties = bind_parties(q, e, a, active, optional=optional.pop())
    if not parties:
        return
    attrs = {
        "risk_level": "风险等级",
        "open_channel": "开户渠道",
        "account_type": "账户类型",
        "currency_code": "账户币种",
    }
    labels = {}
    expressions = {"event_no": f"t.{e['trans_no']}"}
    for alias, role in zip(("p", "r"), ("付款", "收款")):
        labels[alias + "_id"] = rf"{role}(?:人|方|账户)?的?用户ID"
        expressions[alias + "_id"] = parties.users[role]
        for field, word in attrs.items():
            if q.needs(word):
                key = alias + "_" + field
                labels[key] = rf"{role}(?:方|人)?(?:的?账户)?的?{word}(?:编码|代码)?"
                expressions[key] = f"{alias}.{a[field]}"
    cols = _outputs(q.text, ("event_no",), **labels)
    if not {"event_no", "p_id", "r_id"} <= set(cols):
        return
    return Layer(
        e,
        _project(cols, expressions),
        alias="t",
        joins=parties.joins,
        where=(where, f"t.{e['trans_type']}={e.code('trans_type', q.flow.kind)}"),
        label="按收入支出映射主体，对非必需的一端保留未匹配行",
    ).candidate("必需的一端必须匹配，可缺的一端只在连接条件中检查删除状态。")


def compile_metrics(q, e, where, accounts, active):
    """账务筛选与聚合分别绑定，匹配不到完整的操作时沿用原生成器。"""
    if (
        q.flow.excluded_success
        or q.plan.numeric_filters
        or q.needs(
            "失败|非成功|未成功|不成功|不含成功|之一|不统计成功|不计成功|忽略成功|无论是否成功|包括已删|只看已删|不排除已删|"
            "另列|另外|还要|还需|再加|再列|附上|另加|加一列|增加一列|按周|每周|每年|按年|上月|本月|今年|季度|最近|过去|近[0-9]|"
            "本周|今天|昨天|明天|上周|人民币|美元|港币|CNY|USD|EUR|微信|银联|支付宝|指定|四舍五入|保留.{0,3}位|"
            "子账户|个人账户|企业账户|账户状态|冻结|可用余额|实际|到账|扣减|订单|黑名单|外部|撤销|处理中|退款|充值|提现|红包|"
            "排除(?!已删)|剔除(?!已删)|忽略(?!已删)|不需要|无需|不要求|不要|只统计部分|不计算|不考虑|不筛|不含成功"
        )
    ):
        return
    measures = [m for m in _AMOUNTS if q.needs(m.label)]
    if q.flow.kind or q.needs("转账|转出|转入|支出|收入"):
        if q.both and q.flow.kind and not measures:
            return _optional_party(q, e, where, accounts, active)
        return
    if len(measures) > 1 or q.needs("对方|持有人|收款|付款|用户|风险|最早|最晚|第一次|最后一次"):
        return
    if q.both:
        if measures and q.needs("天数|日期数|月数|月份数"):
            return _periodic(q, e, where, measures[0], accounts, active)
        return
    if set(q.flow.active_roles) != {"event"} or q.needs("账户币种|账户类型|开户渠道|账户总数"):
        return
    if not measures:
        return _leaders(q, e, where)
    measure = measures[0]
    if "running" in q.ir.operations:
        return _running_gap(q, e, where, measure)
    return _bounded_detail(q, e, where, measure)


_AGGREGATIONS = {
    "SUM": ("合计|总|累计", "合计|总额|总和|之和"),
    "AVG": ("平均", "平均值|均值"),
    "MIN": ("最低|最小", "最小值|最低值"),
    "MAX": ("最高|最大", "最大值|最高值"),
}

_SUBSETS = {
    "paid": r"收费|正手续费|手续费(?:为正(?:数)?|大于0|>0)",
    "free": r"免手续费|免费|零手续费|手续费(?:为|等于|=)[0零]",
    "success": "成功",
    "failed": "失败",
    "deposit": "充值",
    "withdrawal": "提现",
    "refund": "退款",
    "credit": "转账收入",
    "debit": "转账支出",
}


@dataclass(frozen=True)
class _Column:
    pattern: str
    field: str
    op: str
    subset: str = ""


def _columns(status, text, channels, owner):
    """条件计数、金额和比例共用一个子集，分母仍是该列的完整基础范围。"""
    yield "day_key", _Column(r"(?:交易|创建|流水)?(?:日期|自然日)", "create_time", "dimension")
    yield "month_key", _Column(r"(?:交易|创建|流水)?(?:年月|月份)", "create_time", "dimension")
    yield "created_at", _Column("创建时间", "create_time", "dimension")
    if owner:
        yield "origin", _Column("开户渠道", "open_channel", "owner")
        yield "acct_type", _Column(_FIELDS["acct_type"], "account_type", "owner")
        yield "risk", _Column(r"(?:账户)?(?:风险|风控)等级(?:编码|代码)?", "risk_level", "owner")
    for key, field in _DIMENSIONS.items():
        label = _FIELDS[key]
        if owner and key == "method":
            label = r"支付渠道"
        yield key, _Column(label, field, "dimension")
    for key, field in (
        ("acct_count", "account_no"),
        ("type_count", "trans_type"),
        ("method_count", "pay_channel"),
    ):
        label = _FIELDS[key]
        if len(channels) == 1 and status and key == "acct_count":
            names = "|".join(re.escape(name) for name in channels)
            label = rf"(?:(?:在|通过)(?:{names}|这个渠道|该渠道){status}过?的)?{label}"
        yield key, _Column(label, field, "distinct")
    # 只有全局状态已经确定时，才允许用同一状态修饰普通聚合。
    scope = rf"(?:(?:全部|所有|这些|上述|该)?{status}的?(?:交易|流水)?的?)?" if status else ""
    measures = [m for m in _AMOUNTS if re.search(m.label, text)]
    for m in measures:
        yield m.name, _Column(m.label, m.name, "raw")
        for op, (prefix, suffix) in _AGGREGATIONS.items():
            if m.name == "balance_after" and op == "SUM":
                continue
            name = f"{op.lower()}_{m.name}"
            pattern = (
                rf"{scope}(?:(?:{prefix})(?:单笔)?{m.label}|(?:单笔)?{m.label}(?:的)?(?:{suffix}))"
            )
            yield name, _Column(pattern, m.name, op)
    counts = r"(?:全部|总)?(?:交易|流水)?(?:总)?(?:笔数|次数)"
    yield (
        "event_count",
        _Column(_FIELDS["event_count"] if status == "成功" else counts, "", "count"),
    )
    for key, label in _SUBSETS.items():
        if status and key in ("success", "failed") or not re.search(label, text):
            continue
        prefix = rf"(?:{status})?" if status else ""
        subset = rf"(?:其中|全部|所有)?{prefix}(?:{label})(?:的)?(?:交易|流水)?"
        for m in measures:
            if m.name == "balance_after":
                continue
            amount_name = rf"{subset}(?:的)?{m.label}"
            yield (
                key + "_" + m.name,
                _Column(rf"{amount_name}(?:合计|总额|总和)", m.name, "sum_if", key),
            )
            basis = rf"(?:这个|该|全部|所有|本组)?(?:{scope}{m.label})?(?:合计|总额|总和)"
            ratio = rf"{amount_name}(?:总额|合计)?(?:占比|占{basis}的?(?:小数)?(?:比例|比重|比值))"
            yield key + "_" + m.name + "_rate", _Column(ratio, m.name, "value_share", key)
        yield key + "_count", _Column(rf"{subset}(?:笔数|次数)", "", "subset", key)
        rate = rf"{subset}(?:笔数|次数)?(?:占比|比例|率|占(?:全部|总)?(?:交易|流水)?总?笔数的?(?:比例|比值|比重))"
        yield key + "_rate", _Column(rate, "", "share", key)


def _subset(e, key):
    if key in ("paid", "free"):
        return f"{amount(e, 'fee_amount')} {'>' if key == 'paid' else '='} 0"
    field = "trans_status" if key in ("success", "failed") else "trans_type"
    return f"t.{e[field]} = {e.code(field, _SUBSETS[key])}"


def _channel_filter(text, e, where):
    """逐一绑定展示名称和用户明确写出的编码，不能把枚举注释中的名称当作编码。"""
    if not re.search(r"\([a-zA-Z]", text):
        return text, ()
    field = e.field("pay_channel")
    if not re.match(r"(?:N?VAR)?CHAR|TEXT|STRING", field.get("column_type") or "", re.I):
        raise ValueError("渠道编码要求字符类型")
    names = re.split(r"[:：]", field.get("column_comment") or "", 1)
    known = re.split(r"[/、,，|]", names[-1]) if len(names) == 2 else []
    labels = [
        re.escape(x.strip()) for x in known if re.fullmatch(r"[\u4e00-\u9fff]{1,12}", x.strip())
    ]
    if not labels:
        return text, ()
    token = r"(" + "|".join(labels) + r")\(([a-zA-Z][a-zA-Z_0-9]{0,31})\)"
    pairs = re.findall(token, text)
    if not pairs:
        return text, ()
    codes = {k: v for k, v in pairs}
    if len(codes) != len(pairs) or len(set(codes.values())) != len(codes):
        raise ValueError("渠道名称和编码存在冲突")
    group = rf"{token}(?:(?:、|以及|和|与|或|及|,){token})*"
    match = re.search(
        rf"(?:(?:支付)?渠道(?:是|为|包括))?{group}(?:这?(?P<size>[一二两三四五六七八九十]|[0-9]+)?个?(?:支付)?渠道)?",
        text,
    )
    if not match or len(re.findall(token, match[0])) != len(pairs):
        raise ValueError("必须是一个完整的渠道集合")
    if match["size"] and number(match["size"]) != len(pairs):
        raise ValueError("渠道数量和枚举清单冲突")
    # 编码经收窄后的语法只允许 ASCII 标识符，不接受引号、注释或表达式。
    literals = ", ".join(f"'{v}'" for v in codes.values())
    where.append(f"t.{e['pay_channel']} IN ({literals})")
    return text[: match.start()] + text[match.end() :], tuple(codes)


_REF = re.compile(r"^(?:这|上述|前述)([一二两三四五六七八九十0-9])(?:个|项)?(?:字段|维度|列)")


def _projection_scope(text):
    """明确列出的维度可以被“上述几列”回指，名词和个数都必须吻合。"""
    lists = _lists(re.sub(r"只要(?=[^,。;!?]*、)", "只列", text))
    if len(lists) != 1:
        raise ValueError("需要唯一清单")
    segment = lists[0]
    items = segment[1]
    before = text[: segment.start()]
    ref = _REF.match(items)
    if ref:
        clause = re.search(r"按([^,。;!?]{1,45}?)(?:分别|分组)?$", before)
        if not clause:
            raise ValueError("缺少明确的回指维度")
        axes = re.split(_SEPARATOR, clause[1])
        dimensions = [_FIELDS[key] for key in (*_DIMENSIONS, "acct_type")]
        if len(axes) != number(ref[1]) or not all(
            any(re.fullmatch(pattern, axis) for pattern in dimensions) for axis in axes
        ):
            raise ValueError("回指字段数量或角色不一致")
        items = "、".join(axes) + items[ref.end() :]
    return items, before + "。" + text[segment.end() :]


def _group_thresholds(scope, e, cols):
    """合计阈值作用于整组。只接受投影中有同口径全量值的金额来源。"""
    predicates = []
    for m in _AMOUNTS:
        if "sum_" + m.name not in cols:
            continue
        term = rf"(?:只|仅)(?:列出?|保留|取|看)(?:全部|总)?{m.label}(?:合计|总和|总额)({_RANGE})({_NUMBER})的?(?:分组|组合|组)"
        for match in re.finditer(term, scope):
            predicates.append(
                f"SUM({amount(e, m.name)}) {_OPERATORS[match[1]]} {Decimal(match[2]):f}"
            )
        scope = re.sub(term, "", scope)
    if len(predicates) > 1:
        raise ValueError("分组阈值不唯一")
    return scope, tuple(predicates)


def _ratio_scope(scope, items, cols, labels):
    """“没有发生某类业务”指分子为空，不能下推为全表资格或要求分母为空。"""
    tokens = re.split(_SEPARATOR, items)
    for i, key in enumerate(cols):
        slot = labels[key]
        if slot.op not in ("share", "value_share"):
            continue
        subset = _SUBSETS[slot.subset]
        if slot.subset == "withdrawal":
            subset = r"(?:提现|提过现)"
        elif slot.subset == "deposit":
            subset = r"(?:充值|充过值)"
        noun = (
            "交易"
            if slot.op == "share"
            else next(m.label for m in _AMOUNTS if m.name == slot.field)
        )
        if slot.op == "value_share" and re.search("占(?:这个|该)(?:合计|总额|总和)", tokens[i]):
            if i == 0 or cols[i - 1] != "sum_" + slot.field:
                raise ValueError("分母未指向同一金额的全量合计")
        scope = re.sub(rf"(?:有|其中有)?多少{noun}(?:来自|源于)(?:成功)?(?:{subset})", "", scope)
        qualifier = rf"(?:没有|没|无|从未)(?:成功)?(?:{subset})过?(?:交易|流水)?的?(?:组|账号|组合)?也(?:要|统计|计入|列出|保留)"
        scope = re.sub(
            qualifier + r"(?:[,、]?(?:占比|比例|比重)(?:记为?|填|补|按)[0零])?", "", scope
        )
    # 分母为零和分子没有记录是两个独立的情况。多个金额占比时必须另行消歧。
    rule = r"分母(?:为|等于|是)[零0](?:时|则)?(?:比例|占比)?(记为?[0零]|填[0零]|补[0零]|跳过|不列|留空)"
    zero = re.findall(rule, scope)
    if not zero:
        return scope, ""
    if len(zero) != 1 or sum(labels[k].op == "value_share" for k in cols) != 1:
        raise ValueError("分母为零的处理方式不明确")
    return re.sub(rule, "", scope), zero[0]


def _owner_scope(scope, q, e, accounts, active, channels, status):
    """活动范围由流水筛选决定。只在本方账号明确匹配、且要求有活动的组时做内连接。"""
    if (
        not status
        or not q.needs("本方(?:资金)?账号", "匹配|对应|关联|对照", "开户渠道|账户类型|风险等级")
        or q.needs(
            "同币种|币种一致|币种相同|账户币种|没有交易|也保留|也要|也列|没成功|无交易|全部账户|所有账户|"
            "付款|收款|对方|正常账户|账户状态|持有人|名下|别的渠道|跨渠道|其他渠道|所有渠道|任何渠道|全部渠道"
        )
    ):
        raise ValueError("账户与流水的统计范围不明确")
    requirement = (
        rf"(?:只|仅)(?:看|列出?|保留|取)有(?:过)?{status}的?(?:交易|流水)的(?:组合|组|账户|账号)"
    )
    if not re.search(requirement, scope):
        raise ValueError("未指定只看有活动的组合")
    if channels:
        if re.search("用过|使用过", scope) and not re.search(
            "该(?:支付)?渠道|这个(?:支付)?渠道|这些(?:支付)?渠道|上述(?:支付)?渠道", scope
        ):
            raise ValueError("历史使用资格不能代替当前渠道过滤")
        scope = re.sub(
            r"(?:使用过|用过|通过|这个(?:支付)?渠道|这些(?:支付)?渠道|上述(?:支付)?渠道|该(?:支付)?渠道)",
            "",
            scope,
        )
    scope = re.sub(requirement, "", scope)
    scope = re.sub(
        r"(?:用|按|通过)?本方(?:资金)?账号(?:匹配|关联|对应|对照)(?:资金账户)?", "", scope
    )
    scope = re.sub(r"(?:资金)?账户(?!类型)|想了解|了解|它们|这些|情况|都|均|项", "", scope)
    a = accounts(False)
    join = Join(a, "a", f"t.{e['account_no']}=a.{a['account_no']} AND {active(a, 'a')}")
    return scope, (join,), a


def compile_summary(q, e, active, accounts, active_filter):
    """单层流水查询。整个范围只接受已知的分组、状态和数值比较，其他条件交给后续规划。"""
    owner = q.both
    if (
        (not owner and set(q.flow.active_roles) != {"event"})
        or q.flow.excluded_success
        or q.needs("账户币种|对方|持有人|用户")
        or (not owner and q.needs("开户"))
    ):
        return
    try:
        items, scope = _projection_scope(q.text)
    except ValueError:
        return
    # 排序、分子有无记录和分子状态都不能被误当作全量状态。
    base = re.sub(rf"按[^,。;!?、]{{0,18}}(?:{_ORDER})", "", scope)
    base = re.sub(r"(?:没有|没|无|从未)(?:成功|失败)(?=充值|提现|退款|充过值|提过现)", "", base)
    statuses = set(re.findall("成功|失败", base))
    unrestricted = re.search(
        r"状态不限|不限状态|不区分(?:交易)?状态|(?:全部|所有)(?:未被?删除?的?)?(?:流水|交易)", base
    )
    if not unrestricted:
        statuses.update(re.findall(r"(?:全部|所有)(成功|失败)的?(?:交易|流水)", items))
    if len(statuses) > 1 or (statuses and unrestricted):
        return
    status = next(iter(statuses), "")
    if not status and not unrestricted:
        return
    where = [active]
    joins = ()
    account = None
    try:
        scope, channels = _channel_filter(scope, e, where)
        if owner:
            scope, joins, account = _owner_scope(
                scope, q, e, accounts, active_filter, channels, status
            )
        labels = dict(_columns(status, items, channels, owner))
        cols = _outputs("列出" + items, (), **{k: v.pattern for k, v in labels.items()})
        scope, having = _group_thresholds(scope, e, cols)
        scope, zero = _ratio_scope(scope, items, cols, labels)
    except ValueError:
        return
    aggregate = any(labels[k].op not in ("dimension", "owner", "raw") for k in cols)
    if owner and not aggregate:
        return
    if status:
        where.append(f"t.{e['trans_status']} = {e.code('trans_status', status)}")
    scope = re.sub(r"(?<=\d),(?!\d)", "。", scope)
    for m in _AMOUNTS:
        test = rf"{m.label}({_RANGE})({_NUMBER})"
        for match in re.finditer(test, scope):
            where.append(f"{amount(e, m.name)} {_OPERATORS[match[1]]} {Decimal(match[2]):f}")
        scope = re.sub(test, "", scope)
    # 对排序表达式也要求唯一绑定，不把排序列当成新的统计维度。
    order = []
    for key in cols:
        label = labels[key].pattern
        for term in re.finditer(rf"(?:按)?(?:{label})(?:按)?({_ORDER})", scope):
            if any(k == key for _, k, _ in order):
                return
            descending = term[1] in ("从大到小", "降序", "由高到低", "从高到低")
            order.append((term.start(), key, " DESC" if descending else " ASC"))
    if len(order) != len(re.findall(_ORDER, scope)):
        return
    for _, key, _ in order:
        scope = re.sub(
            rf"(?:按)?(?:{labels[key].pattern})(?:按)?(?:{_ORDER})(?:排序|排列?|输出)?", "", scope
        )
    values = {}
    axes = []
    if "day_key" in cols and "month_key" in cols:
        return
    if "day_key" in cols:
        scope = re.sub("按(?:交易|流水)?创建时间取(?:自然日|日期)|按日|按天|每天|每日", "", scope)
    if "month_key" in cols:
        scope = re.sub("按(?:交易|流水)?创建时间取(?:年月|月份)|按月|每月", "", scope)
    for key in cols:
        slot = labels[key]
        label, field, op = slot.pattern, slot.field, slot.op
        if op in ("dimension", "owner"):
            expr = f"a.{account[field]}" if op == "owner" else f"t.{e[field]}"
            if key == "day_key":
                expr = f"DATE({expr})"
            if key == "month_key":
                expr = f"SUBSTR({expr},1,7)"
            axes.append(expr)
            scope = re.sub(label, "", scope)
        elif op == "raw":
            if aggregate:
                return
            expr = amount(e, field)
        elif op == "count":
            expr = "COUNT(*)"
        elif op == "distinct":
            if (
                status != "成功"
                and "成功" in items
                and re.search("成功(?:交易|流水)(?:涉及|用到|使用|的)", items)
            ):
                return
            expr = _count(f"t.{e[field]}")
        elif op in ("sum_if", "value_share"):
            value = amount(e, field)
            expr = _sum_if(_subset(e, slot.subset), value)
            if op == "value_share":
                denominator = f"SUM({value})"
                expr = f"1.0*{expr}/NULLIF({denominator},0)"
                if zero in ("跳过", "不列"):
                    having += (f"{denominator}<>0",)
                elif zero and zero != "留空":
                    expr = conditional(f"{denominator}=0", "0", expr)
        elif op in ("subset", "share"):
            expr = f"COUNT({conditional(_subset(e, slot.subset), otherwise='NULL')})"
            if op == "share":
                expr = f"1.0*{expr}/NULLIF(COUNT(*),0)"
        else:
            expr = f"{op}({amount(e, field)})"
        values[key] = expr
    if not aggregate and re.search("按|分组|各|每个|分开|统计", scope):
        return
    if aggregate and re.search("每一?笔|逐笔", scope):
        return
    if status and re.search("状态不限|不限状态|不区分", scope):
        return
    # 逐词消费剩余的范围说明，不跳过未解析的筛选、排序、补列或否定词。
    if re.sub(
        r"排除已删除?|忽略已删除?|剔除已删除?|未被?删除?|状态不限|不限状态|不区分(?:交易)?状态|"
        r"分别|分组|分开|统计|汇总|每[个种]|各[个种]?|按|只看|只取|只要|仅看|仅取|查询|导出|帮我|请|"
        r"全部|所有|每一?笔|逐笔|明细|交易|流水|记录|状态为|成功|失败|并且|以及|[查从在中的里且和与及、,。;?!]",
        "",
        scope,
    ):
        return
    return Layer(
        e,
        values,
        alias="t",
        where=tuple(where),
        joins=joins,
        group=tuple(axes) if aggregate else (),
        having=having,
        order=tuple(values[key] + direction for _, key, direction in sorted(order)),
        label="按流水指标的来源和统计范围绑定投影与分组",
    ).candidate(
        "先限定流水范围，再按输出维度汇总。条件笔数及其占比在组内计算。"
        if aggregate
        else "保留单笔流水粒度，按指定字段顺序返回明细。"
    )
