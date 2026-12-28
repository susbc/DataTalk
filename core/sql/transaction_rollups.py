"""流水统计的分层算子。先确定基础流水与账户范围，再按投影逐项选择运算。

金额来源、差额方向和分组键分别解析。行筛选、条件统计和窗口后选行不能互换。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re

from .aggregate_repair import _unique_key
from .relational import Join, Layer, conditional, number, over
from .transaction_layers import (
    _FIELDS,
    _INTEGER,
    _OPERATORS,
    _count,
    _outputs,
    _project,
    _rank_groups,
    _sum_if,
    amount,
)
from .transaction_metrics import _AGGREGATIONS, _AMOUNTS, _NUMBER, _RANGE


@dataclass(frozen=True)
class _Axis:
    mention: str
    output: str
    field: str


# 分组描述必须能证明输出中的角色。例如“渠道”需要有开户或支付渠道的范围说明。
_FLOW_AXES = {
    "method": _Axis("支付渠道", _FIELDS["method"], "pay_channel"),
    "kind": _Axis("交易类型|业务类型", _FIELDS["kind"], "trans_type"),
    "unit_key": _Axis("币种", _FIELDS["unit_key"], "currency_code"),
    "acct": _Axis("本方账号|资金账号", _FIELDS["acct"], "account_no"),
    "month_key": _Axis(
        "每月|按月|创建月份|创建年月|自然月",
        r"(?:交易|创建|流水)?(?:年月|月份|自然月)(?:\(YYYY-MM\))?",
        "create_time",
    ),
    "day_key": _Axis(
        "每天|每日|自然日|按天|按日|创建日期", r"(?:交易|创建|流水)?(?:日期|自然日)", "create_time"
    ),
}
_OWNER_AXES = {
    "origin": _Axis("开户渠道", _FIELDS["method"], "open_channel"),
    "risk": _Axis("(?:风险|风控)等级", r"(?:账户)?(?:风险|风控)?等级(?:编码|代码)?", "risk_level"),
    "acct_type": _Axis("账户类型", _FIELDS["acct_type"], "account_type"),
    "unit_key": _FLOW_AXES["unit_key"],
}


def _axes(q, source, *, owner=False):
    groups = {}
    labels = {}
    alias = "a" if owner else "t"
    for key, axis in (_OWNER_AXES if owner else _FLOW_AXES).items():
        if not q.needs(axis.mention):
            continue
        value = f"{alias}.{source[axis.field]}"
        if axis.field == "create_time":
            if source.field(axis.field).get("is_nullable") or not q.needs("创建"):
                raise ValueError("未指定取日期的时点")
            value = f"SUBSTR({value},1,7)" if key == "month_key" else f"DATE({value})"
        groups[key] = value
        labels[key] = axis.output
    if "unit_key" in groups and q.needs(
        "不(?:区?分|拆分?|区分开)(?:交易|账户)?币种|合并币种|跨币种|不同币种一起|所有币种一起"
    ):
        raise ValueError("合并币种和币种分组冲突")
    if "acct" not in groups and q.needs(
        "(?:按|分|各|每个)(?:本方|资金)?账号(?:再|分别)?(?:统计|计算|汇总|分组|求和)"
    ):
        raise ValueError("缺少账号维度")
    if not groups or {"month_key", "day_key"} <= groups.keys():
        raise ValueError("无法确定分组层级")
    return groups, labels


def _projection(q, labels, metrics):
    """一次完整绑定所有结果列，拒绝在输出中丢掉分组键。"""
    cols = _outputs(q.text, (), **labels, **metrics)
    if not labels.keys() <= set(cols) or not metrics.keys() & set(cols):
        raise ValueError("分组维度和结果不匹配")
    return cols


def _aggregate(layer, groups, cols, values, *, where=(), having=(), label):
    """从中间结果投影分组键，只有聚合表达式可以引用未分组的列。"""
    keys = {k: f"x.{k}" for k in groups}
    return Layer(
        layer,
        _project(cols, {**keys, **values}),
        alias="x",
        where=where,
        group=tuple(keys.values()),
        having=having,
        label=label,
    )


def _measure(q):
    matches = [m for m in _AMOUNTS if q.needs(m.label)]
    if len(matches) != 1 or matches[0].name == "balance_after":
        raise ValueError("复合指标需要唯一可加金额来源")
    return matches[0]


def _differences(first, second):
    """把“甲比乙多”和“乙比甲少”解释为同一减法，保留差值符号。"""
    return rf"(?:{first}(?:减去?|扣除){second}|{first}比{second}多(?:收|出|付)?|{second}比{first}少(?:收|付)?)"


def _adjustment(q, e, where):
    """每行先计算超额或不足额，再求受影响笔数和金额。未触发调整的组不会丢失。"""
    if not q.needs(
        "每笔|单笔|逐笔|每一笔", "上限|下限|封顶|保底|最多收|最少收|最多按|最少按|最高收|最低收"
    ) or q.needs(
        "只(?:算|计|看|统计)(?:高于|低于|超过|超限|超出|受影响)|非零|正数|只收费|免收|不收|按比例|[％%]|"
        "舍入|取整|分段|阶梯|全免|减半|每人|每户|每个账户|每个账号|没有交易|不封顶|不限额|无上限|无下限|"
        "仅列|只列|不列|不保留|不包含|不同上限|调整前后分别|每月累计|余额|汇率|换算"
    ):
        return
    cap = q.needs("上限|封顶|最多收|最多按|最高收")
    if cap == q.needs("下限|保底|最少收|最少按|最低收"):
        return
    m = _measure(q)
    limit_word = "上限|封顶|最多收|最多按|最高收" if cap else "下限|保底|最少收|最少按|最低收"
    text = re.sub(r"(?<=\d),(?!\d)", "。", q.text)
    matches = re.findall(rf"(?:{limit_word})(?:为|按|是|设为|改为|收|在|到)?({_NUMBER})", text)
    if len(matches) != 1:
        return
    cutoff = Decimal(matches[0])
    # 其余数字只能是同一边界的复述或空组补零。免收范围和上下两段不能猜。
    residual = re.sub(r"(?:填|按|算|补|记为?)0(?![.0-9])", "", text)
    if cutoff <= 0 or any(Decimal(n) != cutoff for n in re.findall(r"\d+(?:\.\d+)?", residual)):
        return
    # 若另写未调整的一侧，比较方向和边界也须吻合。
    comparisons = re.findall(
        rf"({_RANGE})({_NUMBER})(?:个本币单位|元)?的?(照旧|不变|照常|维持原样|不调整)?", text
    )
    if len(comparisons) != len(re.findall(_RANGE, text)) or any(
        not same or (_OPERATORS[operator].startswith("<") != cap)
        for operator, _, same in comparisons
    ):
        return
    if re.search(r"\d(?:百|千|万|亿|角|分|倍)|不超过.{0,6}才|超过.{0,6}免|不低于.{0,6}免", text):
        return
    groups, labels = _axes(q, e)
    delta = "少收|减少|节省|减免|减少了|减收" if cap else "多收|增加|增收|补收|补足"
    delta_subject = rf"(?:{m.label}|费用)" if m.name == "fee_amount" else m.label
    metrics = {
        "original_sum": rf"(?:原(?:来|有)?|调整前的?){m.label}(?:合计|总和|总额)",
        "adjusted_sum": rf"(?:调整后|新的?|调整后的?|封顶后的?|保底后的?){m.label}(?:合计|总和|总额)",
        "affected_count": r"(?:受影响|受到影响|发生变化|被调整|调整)的?(?:交易|流水)?笔数",
        "delta_sum": rf"(?:(?:{delta})的?(?:{delta_subject})?(?:合计|总和|总额|金额)|(?:{m.label})?(?:{delta})额)",
        "event_count": _FIELDS["event_count"],
    }
    cols = _projection(q, labels, metrics)
    if not {"affected_count", "adjusted_sum", "delta_sum"} & set(cols):
        return
    amount_value = amount(e, m.name)
    bound = f"{cutoff:f}"
    test = f"{amount_value} {'>' if cap else '<'} {bound}"
    diff = f"{amount_value}-{bound}" if cap else f"{bound}-{amount_value}"
    values = {
        **groups,
        "event_count": "COUNT(*)",
        "original_sum": f"SUM({amount_value})",
        "affected_count": _sum_if(test),
        "delta_sum": _sum_if(test, diff),
        "adjusted_sum": f"SUM({conditional(test, bound, amount_value)})",
    }
    return Layer(
        e,
        _project(cols, values),
        alias="t",
        where=(where,),
        group=tuple(groups.values()),
        label="逐笔应用金额边界和差额，再按投影维度汇总",
    ).candidate("使用原金额和单笔边界计算条件笔数、调整金额与差额，完整保留基础组。")


_FLOWS = {
    "credit": ("转账收入", r"(?:转入|转账收入)"),
    "debit": ("转账支出", r"(?:转出|转账支出)"),
    "deposit": ("充值", r"充值"),
    "withdrawal": ("提现", r"提现"),
    "refund": ("退款", r"退款"),
}


def _compare_kinds(q, e, where):
    if (
        not q.needs("合计|总额|总和|笔数", "比|减|差额|差值")
        or q.needs(_RANGE)
        or q.needs(
            "类型编码|按交易类型|占比|比例|比重|绝对|抵消|正数|高于|只计|只取|仅计|仅取|只有.{0,4}才|同时存在|都有才|两种都|"
            "均有|都出现|两种都有|同时有|只列|不列|按正负|正负号|单笔|平均|[1-9]|不包括|不含|只(?:算|看)(?!(?:未删(?:除)?的?)?成功(?:的)?转账(?:[,。;]|$))"
        )
    ):
        return
    kinds = {key: label for key, (name, label) in _FLOWS.items() if q.needs(label)}
    if len(kinds) != 2:
        return
    # 仅当两种交易方向都已明确时，差额中的“支出、收入”才有唯一的类型来源。
    if set(kinds) == {"debit", "credit"}:
        kinds.update(credit="(?:转入|转账收入|收入)", debit="(?:转出|转账支出|支出)")
    count_only = not any(q.needs(m.label) for m in _AMOUNTS)
    if count_only and not q.needs("笔数"):
        return
    if count_only:
        quantity = "笔数"
        value = "1"
    else:
        m = _measure(q)
        quantity = rf"{m.label}(?:合计|总和|总额)?"
        value = amount(e, m.name)
    groups, labels = _axes(q, e)
    metrics = {key: rf"{kind}的?{quantity}" for key, kind in kinds.items()}
    # 比较方向独立于列举顺序，不能以 SELECT 的先后决定减数。
    keys = list(kinds)
    for k, j in (keys, keys[::-1]):
        left = rf"{kinds[k]}(?:的?{quantity})?"
        right = rf"{kinds[j]}(?:的?{quantity})?"
        metrics[k + "_gap"] = (
            rf"{_differences(left, right)}(?:的)?(?:{quantity})?(?:的?差额|差值|金额|笔数|结果)?"
        )
    cols = _projection(q, labels, metrics)
    if sum(k.endswith("_gap") for k in cols) != 1:
        return
    codes = {k: e.code("trans_type", _FLOWS[k][0]) for k in keys}
    if len(set(codes.values())) != 2:
        return
    kind = f"t.{e['trans_type']}"
    allowed = f"{kind} IN ({', '.join(codes.values())})"
    measures = {k: f"COALESCE({_sum_if(f'{kind}={code}', value)},0)" for k, code in codes.items()}
    stage = Layer(
        e,
        {**groups, **measures},
        alias="t",
        where=(where, allowed),
        group=tuple(groups.values()),
        label="在相同范围内对两种业务分别汇总，未出现的一侧补零",
    )
    outer = {k: f"x.{k}" for k in stage.columns}
    for k, j in (keys, keys[::-1]):
        outer[k + "_gap"] = f"x.{k}-x.{j}"
    return Layer(stage, _project(cols, outer), alias="x", label="按有序操作数计算差额").candidate(
        "按交易类型分别汇总，用问句中的比较方向绑定减数和被减数。"
    )


def _ranked_summary(q, e, where):
    """先按明细维度求和，后算分母和排名；两者共享分区、均先于选优。"""
    if not q.needs(
        "并列.{0,5}(?:都|全|保留)|同时第一",
        "最高|最大|最多|最低|最小|最少",
        "合计|总和|总额|加总|笔数",
    ) or q.needs(
        "百分|绝对|净额|收支相抵|全月合并|总额相同只|去重|只取|只留|取一行|单笔|平均|"
        "不保留|去掉并列|不是第一|分开排名|前[一二三四五六七八九十0-9]|[1-9]|倒序|升序|降序|只算正|比例高于|"
        "转出|转入|转账|充值|提现|退款|只选|去掉负|不含负|冲抵|折算|换算|总额大于"
    ):
        return
    if re.search(
        "抵消|抵扣|相抵|相减|带符号|负号",
        re.sub(r"不(?:做|作|进行)?(?:抵消|抵扣|相抵|相减|带符号|加负号)", "", q.text),
    ):
        return
    groups, labels = _axes(q, e)
    ranked_axes = {
        "kind": "业务(?:类型)?|交易类型",
        "method": "支付渠道|渠道",
        "acct": "本方账号|资金账号|账号",
        "unit_key": "交易币种|币种",
    }
    leaders = [
        k
        for k, word in ranked_axes.items()
        if k in groups
        and q.needs(
            rf"(?:哪(?:个|种|些|一[种个])?|什么)(?:{word})|(?:最多|最高|最少|最低)的?(?:{word})"
        )
    ]
    if len(leaders) != 1:
        return
    parts = [key for key in groups if key != leaders[0]]
    if not parts or q.needs("不分|不区分|不拆|忽略币种|合并|跨币种"):
        return
    highest = q.needs("最高|最大|最多")
    if highest == q.needs("最低|最小|最少"):
        return
    if q.needs("笔数"):
        if any(q.needs(m.label) for m in _AMOUNTS):
            return
        measure = "COUNT(*)"
        name = r"(?:成功)?(?:交易|流水)?笔数"
    else:
        m = _measure(q)
        measure = f"SUM({amount(e, m.name)})"
        name = rf"{m.label}(?:合计|总和|总额)"
    cols = _projection(
        q,
        labels,
        {
            "subtotal": rf"(?:(?:该|此|本)(?:业务|渠道|账号|类型|币种)的?)?{name}",
            "share": rf"(?:它|该项|其|{name})?(?:组内|本组|该组)?(?:占(?:当月|当天|该月|该日|当日|该币种|该渠道|本组|组内|同币种|该账号|同月|同日|全部|的)*?(?:{name})?的?)?(?:小数)?(?:占比|比例|比重|份额)",
        },
    )
    share = "share" in cols
    if "subtotal" not in cols or share != q.needs("占比|比例|比重|份额"):
        return
    # 分区分母不能跨越显式维度；未写明同期同组时不推定。
    common = q.needs("组内|本组|该组|分区内")
    scopes = {
        "unit_key": "该币种|同币种|本币种",
        "method": "该渠道|同渠道",
        "month_key": "当月|同月|该月",
        "day_key": "当日|同日|当天|该日",
        "acct": "该账号|同一账号",
        "kind": "该类型|同类型",
    }
    if share and not common and not all(q.needs(scopes[key]) for key in parts):
        return
    zero = r"(?:总和|总额|分母|合计)(?:为|等于|是)[零0]"
    skip = q.needs(zero + r".{0,6}(?:跳过|不列|忽略|排除|不显示)")
    if q.needs(zero) and (not skip or not share):
        return
    grouped = Layer(
        e,
        {**groups, "subtotal": measure},
        alias="t",
        where=(where,),
        group=tuple(groups.values()),
        label="按分区和竞争维度计算组内小计",
    )
    numbered = _rank_groups(
        grouped, parts, (("subtotal", highest),), dense=True, total="subtotal" if share else None
    )
    if not share:
        return numbered.filter_rows("r", cols, "r.tier_no=1", label="保留每组全部并列项").candidate(
            "按指定来源和维度计算小计，再在各个分区挑选全部并列组。"
        )
    result = {
        **{key: f"r.{key}" for key in grouped.columns},
        "share": "1.0*r.subtotal/NULLIF(r.overall,0)",
    }
    filters = ("r.tier_no=1", "r.overall<>0") if skip else ("r.tier_no=1",)
    return Layer(
        numbered,
        _project(cols, result),
        alias="r",
        where=filters,
        label="最后保留全部并列项并计算占比",
    ).candidate("分母包含所在分区的全部小计，名次筛选只作用于最终输出。")


def _match_source(q, e, a, active):
    """把同币种资格限定在排序、计数和求差之前。"""
    if not q.needs(
        "本方(?:资金)?账号",
        "交易币种.{0,4}账户(?:币种)?(?:一致|相同|匹配)|同币种|币种(?:都|均)?与资金账户一致|账户币种.{0,4}交易币种(?:一致|相同)",
    ) or q.needs(
        "不同币种|不一致|不相同|不限币种|混合币种|忽略币种|跨币种|不区分|对方|付款|收款|转账|用户|持有人|"
        "支付渠道|已注销|账户状态|正常账户|可用账户|高风险|中风险|低风险|仅个人|企业账户|子账户|"
        "只用正常|余额大于[零0]|同名|没有交易的也|(?:没有|无).{0,12}也(?:要|列|保留|统计)|保留没有|"
        "先(?:取|选|找).{0,6}(?:首笔|末笔|第一笔|最后一笔).{0,7}再.{0,5}币种"
    ):
        raise ValueError("需要本方同币种账户资格")
    currency = e.field("currency_code").get("column_type")
    if not currency or currency != a.field("currency_code").get("column_type"):
        raise ValueError("币种类型不一致")
    on = " AND ".join(f"t.{e[field]}=a.{a[field]}" for field in ("account_no", "currency_code"))
    return Join(a, "a", f"{on} AND {active(a, 'a')}")


def _balance_groups(q, e, where, a, active):
    if not q.needs("交易后|流水后", "可用余额", "笔数", "差额|差值") or q.needs(
        "本金|手续费|绝对|最早|最近|最后|交易日期|创建时间|同一时刻|降序|升序|[0-9]|负值|非负|只选|"
        "账户余额合计|不同币种|按交易类型|按天|每月|每日|全量|并列"
    ):
        return
    join = _match_source(q, e, a, active)
    record = r"(?:交易|流水)后(?:的|账户)?余额"
    owner = r"(?:(?:本方|资金)?账户的?)?(?:当前|现在|现有)?(?:的)?可用余额"
    expressions = {record: amount(e, "balance_after"), owner: amount(a, "balance", "a")}
    tests = set()
    gaps = set()
    for x, y in ((record, owner), (owner, record)):
        for op in re.findall(rf"{x}({_RANGE}){y}", q.text):
            tests.add(f"{expressions[x]} {_OPERATORS[op]} {expressions[y]}")
        if q.needs(_differences(x, y)):
            gaps.add(f"{expressions[x]}-{expressions[y]}")
    if len(tests) != 1 or len(gaps) != 1 or len(re.findall(_RANGE, q.text)) != 1:
        return
    groups, labels = _axes(q, a, owner=True)
    metrics = {"event_count": r"(?:符合条件|达标|满足条件|符合要求)?的?(?:成功)?(?:交易|流水)?笔数"}
    values = {**groups, "event_count": "COUNT(*)"}
    gap = gaps.pop()
    for op, word in (
        ("MAX", "最大|最高"),
        ("MIN", "最小|最低"),
        ("AVG", "平均"),
        ("SUM", "总|累计|合计"),
    ):
        key = f"{op.lower()}_gap"
        metrics[key] = rf"(?:{word})的?(?:单笔)?差(?:额|值)"
        values[key] = f"{op}({gap})"
    cols = _projection(q, labels, metrics)
    if not any(key.endswith("_gap") for key in cols):
        return
    return Layer(
        e,
        _project(cols, values),
        alias="t",
        joins=(join,),
        where=(where, tests.pop()),
        group=tuple(groups.values()),
        label="按本方账号和币种关联账户，比较每笔余额后再汇总",
    ).candidate("用记录时的交易后余额和当前可用余额逐行筛选，再按显式减法方向汇总差额。")


def _sequence_order(q, e, *, both_ends=False):
    """窗口需要一个明确时点和唯一的并列排序键。"""
    if not q.needs(
        "创建时间",
        "交易单号",
        "同一时刻|同一时间|同刻|同时间|时间相同|时间一样|同一秒|相同时按(?:平台)?交易单号",
    ) or q.needs(
        "更新时间|时间为空|没有时间|日期相同|单号相同|都保留|并列|随机|任意一笔|(?<![0-9])[1-9][0-9]*(?![0-9次笔])"
    ):
        raise ValueError("缺少完整的时序")
    if not _unique_key(e.fields, e["trans_no"].lower()) or any(
        e.field(k).get("is_nullable") for k in ("create_time", "trans_no")
    ):
        raise ValueError("并列时未必能唯一选行")

    def orientation(key, forward, backward):
        leading = q.needs(rf"{key}(?:按|取|是|为|的)?(?:{forward})")
        trailing = q.needs(rf"{key}(?:按|取|是|为|的)?(?:{backward})")
        if leading == trailing:
            raise ValueError("排序键方向不明")
        return " ASC" if leading else " DESC"

    stamp = orientation("创建时间", "最早|升序|由早到晚|从早到晚|正序", "最晚|降序|从晚到早|倒序")
    ticket = orientation("交易单号", "最小|升序|从小到大|正序", "最大|降序|从大到小|倒序")
    if both_ends:
        if stamp != " ASC":
            raise ValueError("首末差额须按正向时间排序")
    elif (q.needs("首笔|第一笔|首次|最早") and stamp != " ASC") or (
        q.needs("末笔|最后一笔|最晚") and stamp != " DESC"
    ):
        raise ValueError("首末笔与指定时序冲突")
    return (f"t.{e['create_time']}" + stamp, f"t.{e['trans_no']}" + ticket)


def _transition_metric(q, e):
    """求相邻记录的比较条件，列类型和自然语言极性共同确定运算。"""
    names = {
        "pay_channel": "支付渠道",
        "trans_type": "交易类型",
        **{m.name: m.label for m in _AMOUNTS},
    }
    keys = [k for k, label in names.items() if q.needs(label)]
    if len(keys) != 1:
        raise ValueError("需要唯一的相邻值来源")
    key = keys[0]
    numeric = key not in ("pay_channel", "trans_type")
    value = amount(e, key) if numeric else f"t.{e[key]}"
    field = e.fields[value.split(".")[1].lower()]
    if field.get("is_nullable"):
        raise ValueError("相邻空值的处理方式未指定")
    words = r"(?:切换|变更|变化|更换)"
    op = "<>"
    if numeric and q.needs("上升|下降|增加|减少"):
        if q.needs("上升|增加") == q.needs("下降|减少"):
            raise ValueError("相邻变化的方向不唯一")
        greater = q.needs("上升|增加")
        op = ">" if greater else "<"
        words = r"(?:上升|增加)" if greater else r"(?:下降|减少)"
        current = rf"(?:本笔|当前这?笔?|这笔)(?:的?{names[key]})?"
        prior = rf"(?:上一笔|上笔|前一笔)(?:的?{names[key]})?"
        comparison = "高于|大于|超过" if greater else "低于|小于|少于"
        opposite = "低于|小于|少于" if greater else "高于|大于|超过"
        if not q.needs(rf"{current}(?:{comparison}){prior}|{prior}(?:{opposite}){current}"):
            raise ValueError("无法判断相邻差值的方向")
    elif not q.needs("不同|不一致|不一样|不相同") or q.needs("上升|增加|下降|减少"):
        raise ValueError("无法确认相邻比较条件")
    label = names[key] + "|渠道" if key == "pay_channel" else names[key]
    return value, op, rf"(?:{label})?{words}(?:的)?次数"


def _sequence_axes(q, e):
    merged = q.needs("不(?:区?分|拆分?)(?:交易)?币种|币种合并|合并币种|所有币种一起")
    split = q.needs("按(?:交易)?币种|每种(?:交易)?币种|不同币种分开|同一(?:交易)?币种")
    if split == merged or not q.needs("本方账号|资金账号"):
        raise ValueError("必须明确账号和是否拆分币种")
    axes = {"acct": f"t.{e['account_no']}"}
    if split:
        axes["unit_key"] = f"t.{e['currency_code']}"
    return axes


def _size_requirement(q, *, value_compare=False):
    """笔数限定只属于整个分区。其他数量、频率或金额条件不当作笔数。"""
    pattern = rf"({_RANGE})(?:有|发生)?(?:成功过?)?({_INTEGER})(?:次|笔)"
    counts = re.findall(pattern, q.text)
    if len(counts) > 1 or len(re.findall(_RANGE, q.text)) != len(counts) + int(value_compare):
        raise ValueError("笔数和行条件未能分离")
    if counts:
        if q.needs(
            r"(?:切换|变更|变化|更换|增加|减少|降|升)(?:次数)?(?:至少|达到|超过|不少于|不低于)"
        ):
            raise ValueError("不能用流水笔数限制相邻值的变化次数")
        op, n = counts[0]
        return (f"COUNT(*) {_OPERATORS[op]} {number(n)}",)
    if q.needs("多次|两笔以上|多笔|不能只有|不含单笔|只有一笔不|超过一次|只看至少"):
        raise ValueError("不明确的笔数阈值")
    return ()


def _endpoints(q, e, where):
    """将时间轴上的首末值作为两个有序操作数。金额极值不等价于时间极值。"""
    if q.needs(
        "充值|提现|转出|转入|转账|收款|付款|退款|账户|支付渠道|交易类型|每月|按月|按天|每日|当天|单日|"
        "最小金额|最大金额|最大值|最小值|绝对|并列|排序后|正数|非零|上一笔|下一笔|同额|最近|只统计有|"
        "首次达到|最后一次达到|累计|平均|合计|非空|不含首|不含末|第一笔之后|去重|若相同则|多于|至少有过"
    ):
        return
    axes = _sequence_axes(q, e)
    measures = [m for m in _AMOUNTS if q.needs(m.label)]
    if len(measures) != 1:
        return
    m = measures[0]
    # 余额只能由已经明确的交易后余额指代，不能映射为当前账户余额。
    noun = rf"(?:{m.label}|余额)" if m.name == "balance_after" else m.label
    first = rf"(?:首笔|第一笔|初笔)(?:成功)?的?{noun}"
    last = rf"(?:末笔|最后一笔)(?:成功)?的?{noun}"
    labels = {"opening_value": first, "closing_value": last}
    for name, high, low in (("increase", last, first), ("decrease", first, last)):
        labels[name] = rf"{_differences(high, low)}(?:的)?(?:差额|差值|差|变化量|结果)?"
    cols = _outputs(q.text, (*axes, "event_count"), **labels)
    if (
        not {*axes, "opening_value", "closing_value"} <= set(cols)
        or len({"increase", "decrease"} & set(cols)) > 1
    ):
        return
    partition = tuple(axes.values())
    position = over("ROW_NUMBER()", partition, _sequence_order(q, e, both_ends=True))
    rows = Layer(
        e,
        {
            **axes,
            "observed": amount(e, m.name),
            "pos": position,
            "event_count": over("COUNT(*)", partition),
        },
        alias="t",
        where=(where,),
        label="在完整流水分区计算稳定序号和总笔数",
    )
    # 每个分区的两个位置各命中一行。按位置取值时不能用零填充未命中行。
    opening = f"MAX({conditional('x.pos=1', 'x.observed', 'NULL')})"
    closing = f"MAX({conditional('x.pos=x.event_count', 'x.observed', 'NULL')})"
    values = {
        "event_count": "COUNT(*)",
        "opening_value": opening,
        "closing_value": closing,
        "increase": f"{closing}-{opening}",
        "decrease": f"{opening}-{closing}",
    }
    return _aggregate(
        rows,
        axes,
        cols,
        values,
        having=_size_requirement(q),
        label="按笔数判定组资格，再按指定顺序做首末差",
    ).candidate("按创建时间及并列键取首末两笔，差额按问句中的减法方向计算。")


def _transition(q, e, where):
    adjacent = q.needs("上一笔|上笔|前一笔", "本笔|当前|这笔") or q.needs(
        "前后两笔|相邻(?:的)?两笔|相邻(?:成功)?流水"
    )
    if (
        not adjacent
        or not q.needs("笔数|次数")
        or q.needs(
            "账户|持有人|用户|对方|转账|转入|转出|充值|提现|退款|天|每日|日期|按日|每月|按月|"
            "不计第一笔|不含首笔|第一笔.{0,5}(?:算|记|计)|只统计有|仅统计有|只看有|不列|"
            "非空|上上笔|去重|跳过|连续|下一笔|累计|先后两笔|按渠道|分渠道|按交易类型|分交易类型|倒序|降序|"
            "同币种时|币种相同时|跨币种不|不同币种.{0,5}不算|切换之后|不同用户|按用户|最近一笔"
        )
    ):
        return
    axes = _sequence_axes(q, e)
    value, op, label = _transition_metric(q, e)
    cols = _outputs(q.text, (*axes, "event_count"), changes=label)
    if not {"changes", *axes} <= set(cols):
        return
    previous = over(f"LAG({value})", tuple(axes.values()), _sequence_order(q, e))
    rows = Layer(
        e,
        {**axes, "current_key": value, "prior_key": previous},
        alias="t",
        where=(where,),
        label="先限定有效流水，再按账号与完整顺序查找相邻值",
    )
    values = {"event_count": "COUNT(*)", "changes": _sum_if(f"x.current_key{op}x.prior_key")}
    return _aggregate(
        rows,
        axes,
        cols,
        values,
        having=_size_requirement(q, value_compare=op != "<>"),
        label="在窗口之外汇总相邻值比较成立的次数",
    ).candidate("首笔没有前驱，不计入相邻比较。窗口函数和聚合函数在不同层求值。")


def _endpoint_metrics(q, e, choice):
    """列出允许在同一选行结果上组合的指标，汇总和条件计数可引用不同金额字段。"""
    labels = {
        "participants": r"(?:(?:有|发生)(?:这类|此类|符合条件|成功)(?:交易|流水)的)?(?:资金)?账号数"
    }
    values = {"participants": "COUNT(*)"}
    inputs = {}
    checks = q.text
    for m in _AMOUNTS:
        if not q.needs(m.label):
            continue
        inputs[m.name] = amount(e, m.name)
        field = f"x.{m.name}"
        noun = rf"(?:{m.label}|收费)" if m.name == "fee_amount" else m.label
        positive = (
            rf"{choice}(?:成功)?(?:交易|流水)?的?{noun}(?:为正|大于[0零]|>0)的?(?:资金)?账号数"
        )
        labels["positive_" + m.name] = positive
        values["positive_" + m.name] = _sum_if(f"{field}>0")
        # 子集条件必须完全落在投影中。剩余比较会改变首末笔的选择资格。
        checks = re.sub(positive, "", checks)
        for op, (prefix, suffix) in _AGGREGATIONS.items():
            if m.name == "balance_after" and op == "SUM":
                continue
            key = f"{op.lower()}_{m.name}"
            position = rf"{choice}(?:成功)?(?:交易|流水)?的?"
            if op == "SUM" and m.name == "fee_amount":
                position = rf"(?:{position}|(?:应|需)?(?:返还?|退还))"
            labels[key] = rf"(?:{position})?(?:(?:{prefix}){m.label}|{m.label}的?(?:{suffix}))"
            values[key] = f"{op}({field})"
    if not inputs or re.search(_RANGE + "|为正|非零|大于零|不为零|少于|取整", checks):
        raise ValueError("首末笔条件没有完整绑定")
    return labels, inputs, values


def _endpoint_summary(q, e, where, a, active):
    if not q.needs("首笔|末笔|第一笔|最后一笔|首次", "账号数") or q.needs(
        "所有记录|每笔|逐笔|正手续费|按天|按月|每天|每月|单日|非零|首次收费|首笔收费交易|首笔正|"
        "首笔.{0,5}为正的(?:交易|流水)|仅收费|只算收费|只计收费|非空|汇率|最贵|第二笔|费用为零的账户"
    ):
        return
    join = _match_source(q, e, a, active)
    groups, labels = _axes(q, a, owner=True)
    choice = r"(?:首笔|第一笔|首次)" if q.needs("首笔|第一笔|首次") else r"(?:最后一笔|末笔)"
    metrics, inputs, values = _endpoint_metrics(q, e, choice)
    cols = _projection(q, labels, metrics)
    if not (set(cols) & (metrics.keys() - {"participants"})):
        return
    position = over("ROW_NUMBER()", (f"t.{e['account_no']}",), _sequence_order(q, e))
    rows = Layer(
        e,
        {**groups, **inputs, "position_no": position},
        alias="t",
        joins=(join,),
        where=(where,),
        label="按本方账号在符合币种的流水中排序",
    )
    return _aggregate(
        rows,
        groups,
        cols,
        values,
        where=("x.position_no=1",),
        label="每个账号只取选定的一笔，再按账户属性汇总",
    ).candidate("先验证账户和流水的币种资格再确定首末笔，金额条件仅用于账号子集计数。")


def _contacts(q, e, a, where, active):
    """把无向往来展开到每个有效端点。从账户全集开始可保留没有往来的账户。"""
    if (
        q.flow.kind not in ("转账支出", "转账收入")
        or q.needs(_RANGE)
        or not q.needs(
            "本方(?:账号)?和对方|双方|两端",
            "两边都算|两端都算|双方都算|双向|双方都参与|两端都参与|互算|互为|互相算",
            "都.{0,6}(?:查到|找到|匹配|存在|关联到)",
            "自转.{0,3}不算|(?:自己转|转给)自己不算|不计自转|排除自转|不含自转|排除自己|不算自转|不含自己",
            "不同|去重|只(?:算|计|数)一",
            "所有|全部|每个",
            "[0零]",
            "往来|交易对手|联系人",
        )
        or q.needs(
            "只看本方|只计本方|只算付款|仅算一方|同一用户|同一持有人|用户去重|同币种|按币种|分币种|同一币种|"
            "跨币种不|不计跨币种|不同币种不|交易日期|创建时间|每天|每日|按月|每月|风险|账户类型|开户|支付渠道|"
            "手续费|本金|金额|余额|笔数|不同用户|升序|降序|按用户|相同用户|本人|[1-9]|只列有|"
            "才(?:统计|列|显示|计算)|仅(?:看|按|算|列)|只(?:看|算|计|列出?)(?:作为|当|做|有|本方|付款|收款)|不排除自转|包含自转|"
            "不同币种分|往来.{0,6}不(?:列|显示|保留)|分开算|持有人去重|不计入账"
        )
    ):
        return
    if re.search(
        "次数", re.sub(r"(?:无论|不论|不看|不管)(?:(?:方向|次数|币种)[、和与及]?)+", "", q.text)
    ):
        return
    if not q.needs("(?:填|补|记为?|显示|写|按)[0零]"):
        return
    if q.needs("转账收入|转入") == q.needs("转账支出|转出"):
        return
    cols = _outputs(
        q.text,
        ("owner_id",),
        acct=r"(?:所有|全部|每个)?(?:资金)?账号",
        peer_count=r"(?:不同的?|去重的?)?(?:(?:往来|交易对手|对手|关联)(?:资金)?账号|联系人)(?:去重)?(?:数|数量)",
    )
    if not {"acct", "peer_count"} <= set(cols):
        return
    own = f"a.{a['account_no']}"
    source = f"t.{e['account_no']}"
    other = f"t.{e['opposite_account_no']}"
    kind = f"t.{e['trans_type']}={e.code('trans_type', q.flow.kind)}"
    # 在两端分别匹配有效账号，CASE 选择与当前账号相对的那一端。
    membership = f"({own}={source} OR {own}={other}) AND {source}<>{other} AND {where} AND {kind}"
    counterparty = conditional(f"{own}={source}", other, source)
    peer = f"p.{a['account_no']}"
    matches = f"{peer}={counterparty} AND {active(a, 'p')}"
    joins = (Join(e, "t", membership, left=True), Join(a, "p", matches, left=True))
    keys = {"acct": own}
    if "owner_id" in cols:
        keys["owner_id"] = f"a.{a['user_id']}"
    return Layer(
        a,
        _project(cols, {**keys, "peer_count": _count(peer)}),
        alias="a",
        joins=joins,
        where=(active(a, "a"),),
        group=tuple(keys.values()),
        label="将转账两端映射到相对账号并去重",
    ).candidate("按有效账号统计双向往来，排除自转，重复和互转只计一次。未匹配账号的计数为零。")


def compile_rollups(q, e, where, accounts, active):
    """只在流水成功范围、实体角色和其他资格均能确定时增加候选。"""
    if (
        q.flow.excluded_success
        or q.plan.numeric_filters
        or q.needs(
            "失败|非成功|未成功|不成功|不统计成功|不计成功|忽略成功|无论是否成功|包括已删|不排除已删|"
            "只看已删|未删除以外|不剔除|不忽略|删除不限|另外|还要|还需|再加|再列|附上|另加|加一列|增加一列|"
            "按周|每周|每年|按年|上月|本月|今年|季度|最近|过去|近[0-9]|本周|今天|昨天|明天|上周|去年|年度|"
            "人民币|美元|港币|CNY|USD|EUR|微信|银联|支付宝|指定|四舍五入|保留.{0,3}位|"
            "子账户|个人账户|企业账户|账户状态|冻结|订单|黑名单|外部|撤销|处理中|红包|"
            "不需要|无需|不要求|不要|只统计部分|不计算|不考虑|不筛|不含成功|用户画像|示例|已有SQL|跨库|租户|权限|"
            "不含已删以外|只保留|追加|级别为|等级为|类型为|渠道为|有风险|[0-9]{4}[-年/]|[0-9]+月[0-9]+日|"
            "再按.{0,8}排序|指定渠道|匿名|外币|本币折算|属于|为NULL|都为空|空值|非空|"
            "正手续费|零手续费|免手续费|负手续费|手续费(?:为负|不为零|非零)|[一二三四五六七八九十0-9]折|百分|折扣|打折|"
            "不计(?:入)?(?:正|负|零|自有|收费|免费)|只计(?:正|负|收费)|没有上限|任何状态|不限状态|无论状态|不含(?:负|零|正)|"
            "第[二三四五六七八九十]笔|(?:以后|之前|之后|以内|以外)的?(?:交易|流水)|除(?:了|去)|计算范围内的部分|"
            "分开算|首笔之后|不是(?:首笔|末笔)|额外|补一列|保留.{0,4}小数|其余不|只认(?:高|中|低)风险"
        )
    ):
        return
    if q.both:
        if q.needs("往来|交易对手|联系人"):
            return _contacts(q, e, accounts(True), where, active)
        if q.needs(
            "转账|转出|转入|支出|收入|充值|退款|提现|另列|排除(?!已删)|剔除(?!已删)|忽略(?!已删)"
        ):
            return
        if q.needs("可用余额", "笔数", "差额|差值"):
            return _balance_groups(q, e, where, accounts(False), active)
        if q.needs("首笔|末笔|第一笔|最后一笔", "账号数"):
            return _endpoint_summary(q, e, where, accounts(False), active)
        return
    if set(q.flow.active_roles) != {"event"} or q.needs(
        "对方|付款|收款|用户|风险|账户币种|账户类型|开户渠道|账户总数|可用余额|持有人|"
        "另列|排除(?!已删)|剔除(?!已删)|忽略(?!已删)|为负|低于[0零]|高于[0零]|大于[0零]|小于[0零]|非零"
    ):
        return
    if q.needs("首笔|第一笔|初笔", "末笔|最后一笔", "创建时间"):
        return _endpoints(q, e, where)
    if q.needs("上一笔|上笔|前一笔|相邻|前后两笔", "切换|更换|变更|变化|上升|下降|增加|减少"):
        return _transition(q, e, where)
    if q.needs("上限|下限|封顶|保底|最多收|最少收|最多按|最少按|最高收|最低收"):
        if not q.needs("转账|转出|转入|充值|退款|提现|交易类型为"):
            return _adjustment(q, e, where)
        return
    if q.needs("占比|比例|比重|份额|合计|总额|总和", "并列|同时第一"):
        return _ranked_summary(q, e, where)
    if q.needs("转账|转出|转入|充值|退款|提现"):
        return _compare_kinds(q, e, where)
