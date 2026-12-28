"""按业务角色确定流水的计算范围，在行、账户、组和窗口各层编译指标。

清单中的字段先映射到逻辑名，输出顺序和投影由清单给出。所有 SQL 片段只使用
绑定后的字段、固定表达式和经过解析的数值，不拼接原问句。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re

from .aggregate_repair import _unique_key
from .detail_predicates import _numeric
from .relational import Join, Layer, conditional, number, over
from .series_repair import _label


# 在当前统计粒度有确定含义的结果名。开户渠道与支付渠道分别在所属关系绑定。
_FIELDS = {
    "event_no": r"(?:平台)?(?:交易单号|流水号)",
    "acct": r"(?:本方)?(?:资金)?账号",
    "owner_id": r"(?:账户)?(?:持有人)?用户ID",
    "unit_key": r"(?:交易|流水|账户)?币种(?:编码|代码)?",
    "method": r"(?:支付|开户|这个|该|唯一的?)?渠道(?:的?(?:名|名称))?",
    "kind": r"(?:交易|业务)类型(?:编码)?",
    "acct_type": r"账户类型(?:编码)?",
    "after_amount": r"(?:交易|流水)后(?:账户)?余额",
    "event_count": r"(?:全部|总)?(?:成功的?)?(?:交易|流水)?(?:总)?(?:笔数|次数|数)",
    "acct_count": r"(?:成功(?:交易|流水)涉及的)?(?:去重|不同的?)?(?:本方)?(?:资金)?账号(?:去重)?(?:数量|数)",
    "method_count": r"(?:成功(?:交易|流水)(?:用到|使用|涉及)的?)?(?:不同的?|去重的?)?(?:支付)?渠道(?:种类|去重)?(?:数量|数)",
    "type_count": r"(?:成功(?:交易|流水)的?)?(?:不同的?|去重的?)?(?:交易|业务)类型(?:去重)?(?:数量|数)",
}


_OUTPUT = re.compile(
    r"(?:列出|给出|给我|返回|展示|显示|输出|只列|仅列|列明|包括|要有|列为|(?:^|(?<=[,;。!?]))列)[:]?([^,;。!?]+)"
)
_SEPARATOR = r"、|以及|(?<!总)和|与|(?<!涉)及"


def _lists(text):
    """保留清单的原位置，可将投影里的角色或指标与范围描述分开。"""
    return [m for m in _OUTPUT.finditer(text) if re.search(_SEPARATOR, m[1])]


def _outputs(text, fields, **extra):
    """只接受完整的同一句输出清单，拒绝遗漏字段、重名及补充列。"""
    definitions = {**{key: _FIELDS[key] for key in fields}, **extra}
    choices = []
    for output in _lists(text):
        tail = output[1]
        keys = []
        for token in re.split(_SEPARATOR, tail):
            matches = [k for k, p in definitions.items() if re.fullmatch(p, token, re.I)]
            if len(matches) != 1 or matches[0] in keys:
                raise ValueError("结果清单缺少确定绑定")
            keys.append(matches[0])
        choices.append(tuple(keys))
    if len(choices) != 1:
        raise ValueError("需要唯一明确的输出清单")
    return choices[0]


def _project(keys, values):
    return {name: values[name] for name in keys}


def _ref(table, *keys, alias="t"):
    return tuple(f"{alias}.{table[k]}" for k in keys)


def amount(table, key, alias="t"):
    """逻辑名先绑定到唯一列，再检查金额存储类型，避免依赖隐式数值转换。"""
    if key == "actual_amount":
        # 实际收付额不能用本金或本金加减手续费推断。支持不同表上的同义列注释。
        names = [
            c["column_name"]
            for k, c in table.fields.items()
            if k == key or re.fullmatch(r"实际(?:到账(?:/|或|和)?扣减|收付|发生)?金额", _label(c))
        ]
        if len(names) != 1:
            raise ValueError("实际收付额缺失或不唯一")
        return f"{alias}.{_numeric(table, names[0])}"
    return f"{alias}.{_numeric(table, table[key])}"


def _count(expr):
    return f"COUNT(DISTINCT {expr})"


def _sum_if(test, expr="1"):
    return f"SUM({conditional(test, expr)})"


def by_account(event, where, measure, label):
    """仅按本方账号汇总。对端账号的活动需在外层与这个账号关联。"""
    key = f"t.{event['account_no']}"
    return Layer(
        event,
        dict(subject=key, n_values=measure),
        alias="t",
        where=(where,),
        group=(key,),
        label=label,
    )


def _rank_groups(values, partition, ordering, *, dense=False, total=None):
    """对已经归到目标粒度的行排序，筛选放在调用方外层。排序键必须来自该层。"""
    keys = tuple(partition) + tuple(k for k, _ in ordering)
    if (
        not partition
        or not ordering
        or len(set(keys)) != len(keys)
        or set(keys) - values.columns.keys()
    ):
        raise ValueError("分区或排序字段未绑定")
    tier = over(
        "DENSE_RANK()" if dense else "ROW_NUMBER()",
        tuple(f"x.{k}" for k in partition),
        tuple(f"x.{k}" + (" DESC" if desc else " ASC") for k, desc in ordering),
    )
    columns = {**{k: f"x.{k}" for k in values.columns}, "tier_no": tier}
    if total is not None:
        if total not in values.columns or total in partition or "overall" in columns:
            raise ValueError("排名分母缺少唯一指标")
        columns["overall"] = over(f"SUM(x.{total})", tuple(f"x.{k}" for k in partition))
    return Layer(
        values,
        columns,
        alias="x",
        label="按组内指标并列排名" if dense else "按分区依指定顺序选行",
    )


def _frequencies(e, where, axes, value, *, by_count, descending, tie_desc=False):
    """同一频次表支持按值大小找极值及其频次，或按频次找众数。"""
    data = Layer(
        e,
        {**axes, "observed": value, "frequency": "COUNT(*)"},
        alias="t",
        where=(where,),
        group=(*axes.values(), value),
        label="分组后逐值计算出现次数",
    )
    order = (
        (("frequency", descending), ("observed", tie_desc))
        if by_count
        else (("observed", descending),)
    )
    return _rank_groups(data, axes, order)


def _extreme_value(q, e, where):
    if not q.needs(
        "单笔|每笔|最[高低大小]的?一笔", "笔数|多少笔|次数", "最高|最大|最低|最小"
    ) or q.needs(
        "平均|合计|累计|价格|另|最近|时间|按日|日期|最低限|账户|持有人|去重|对方|订单|"
        "达到[0-9一二两三四五六七八九十]|大于|小于|至少|至多|等于[0零]|正手续费|收费|零手续费|无交易|"
        "同额只|只取一笔|不计|不包括|之前|之后|按.{0,8}排序|升序|降序|精度|四舍五入"
    ):
        return
    high = q.needs("最高|最大")
    fees = q.needs("手续费")
    if high == q.needs("最低|最小") or fees == q.needs("本金"):
        return
    field = "fee_amount" if fees else "trans_amount"
    if e.field(field).get("is_nullable"):
        return
    value_name = "(?:交易)?手续费" if fees else "(?:交易)?本金"
    edge = "(?:最高|最大)" if high else "(?:最低|最小)"
    keys = _outputs(
        q.text,
        ("method", "unit_key", "kind", "acct"),
        observed=rf"(?:单笔)?(?:{edge}的?(?:单笔|一笔)?{value_name}|{value_name}的?{edge}值?)",
        frequency=rf"(?:达到|等于|对应|是)?(?:这个|该|此)?(?:{edge}(?:值|{value_name})?)?(?:的|出现的?|对应的?)?(?:交易|流水)?(?:笔数|次数)",
    )
    if not {"observed", "frequency"} <= set(keys):
        return
    requested = {
        "method": ("支付渠道", "pay_channel"),
        "unit_key": ("币种", "currency_code"),
        "kind": ("交易类型", "trans_type"),
        "acct": ("本方账号|资金账号", "account_no"),
    }
    axes = {k: f"t.{e[field_key]}" for k, (word, field_key) in requested.items() if q.needs(word)}
    if not axes or set(axes) != set(keys) & requested.keys() or q.needs("不分|不区分|无论|不限"):
        return
    ranked = _frequencies(e, where, axes, amount(e, field), by_count=False, descending=high)
    return Layer(
        ranked,
        {k: f"r.{k}" for k in keys},
        alias="r",
        where=("r.tier_no = 1",),
        label="取极值及其全部出现次数",
    ).candidate("先按分组键和金额计数，再选出极值对应的那组笔数。")


def _mode(q, e, a, where, active):
    if not q.needs(
        "本方",
        "每(?:个|户)|各(?:个)?(?:资金)?账",
        "成功",
        "交易类型|支付渠道",
        "不(?:区?分|拆分?)(?:交易)?币种|所有币种|全部币种|跨币种|交易币种合并",
        "同样多|次数相同|笔数相同|同频|一样多|并列|次数一样",
    ) or q.needs(
        "未匹配|没有成功|无成功|没有交易|也要|也保留|并列都|全部保留|保留全部|并列保留|币种分开|按币种|对方|持有人|"
        "本金|余额|手续费|日期|时间|每天|至少|以上|低于|超过|升序排列|降序排列|排除某|只看有过多"
    ):
        return
    frequent = q.needs("最常|最频繁|次数最多|笔数最多")
    if frequent == q.needs("最少(?:见|使用|出现)|最不常|次数最少|笔数最少"):
        return
    method = q.needs("支付渠道")
    if method == q.needs("交易类型"):
        return
    value = "pay_channel" if method else "trans_type"
    if e.field(value).get("is_nullable"):
        return
    order_key = "字典序|渠道名" if method else "(?:类型)?编码|类型码"
    tie_desc = q.needs(rf"(?:{order_key})(?:最大|降序|大的)")
    if tie_desc == q.needs(rf"(?:{order_key})(?:最小|升序|小的)"):
        return
    observed = "支付渠道(?:名|名称)?" if method else "(?:交易)?类型(?:编码|码)?"
    keys = _outputs(
        q.text,
        ("acct", "unit_key"),
        opening=r"开户渠道(?:名|名称)?",
        observed=rf"(?:选定|胜出|最常(?:使用|出现|用|见)|最少(?:使用|出现)|次数最多|次数最少|笔数最多|笔数最少)?的?{observed}",
        frequency=r"(?:其|(?:这个|该|此)(?:交易类型|类型|支付渠道|渠道)的?)?(?:成功的?)?(?:交易|流水)?(?:笔数|次数)",
    )
    if not {"acct", "observed", "frequency"} <= set(keys) or (
        ("unit_key" in keys) != q.needs("账户币种")
    ):
        return
    values = {"acct": f"a.{a['account_no']}", "observed": "r.observed", "frequency": "r.frequency"}
    if "opening" in keys:
        values["opening"] = f"a.{a['open_channel']}"
    if "unit_key" in keys:
        values["unit_key"] = f"a.{a['currency_code']}"
    ranked = _frequencies(
        e,
        where,
        dict(acct=f"t.{e['account_no']}"),
        f"t.{e[value]}",
        by_count=True,
        descending=frequent,
        tie_desc=tie_desc,
    )
    return Layer(
        a,
        _project(keys, values),
        alias="a",
        joins=(Join(ranked, "r", f"r.acct = {values['acct']}"),),
        where=(active(a, "a"), "r.tier_no = 1"),
        label="将选中的取值和笔数关联到账户",
    ).candidate("按本方账号比较每个候选值的实际出现次数，频次相同时才看第二排序键。")


_INTEGER = r"(?:[1-9][0-9]{0,8}|[一二两三四五六七八九十]{1,3})"
_OPERATORS = {
    "不足": "<",
    "低于": "<",
    "小于": "<",
    "少于": "<",
    "<": "<",
    "不超过": "<=",
    "至多": "<=",
    "小于等于": "<=",
    "<=": "<=",
    "高于": ">",
    "超过": ">",
    "大于": ">",
    ">": ">",
    "不低于": ">=",
    "至少": ">=",
    "达到": ">=",
    "大于等于": ">=",
    ">=": ">=",
}


def _amount_test(text, subject):
    """一个明确的数值条件。范围、多阈值、缩写单位或排除句式须交回生成链。"""
    amount = r"(?:[0-9]{1,12}(?:[.][0-9]{1,4})?|[一二两三四五六七八九十]{1,3}[百千万]?|零)"
    token = "|".join(_OPERATORS)
    tests = re.findall(
        rf"{subject}({token})({amount})"
        r"(?![0-9A-Za-z.零一二两三四五六七八九十百千万亿%倍角分厘点]|,[0-9])",
        text,
    )
    if len(tests) != 1 or len(re.findall(rf"(?:{token})(?={amount})", text)) != 1:
        raise ValueError("缺少唯一金额条件")
    word, value = tests[0]
    units = {"百": 100, "千": 1000, "万": 10000}
    if value == "零":
        value = 0
    elif value[-1] in units:
        value = number(value[:-1]) * units[value[-1]]
    elif value[0].isdigit():
        value = format(Decimal(value), "f")
    else:
        value = number(value)
    return f"{_OPERATORS[word]} {value}"


def _balance_detail(q, e, where):
    if not q.needs("交易后|流水后", "余额", "交易单号") or q.needs(
        "可用|对方|用户|持有人|按账号|余额为|正数|非零|非负|不为|最多|最少|合计|平均|最小的|最大的|"
        "交易类型|渠道|每个账号|每户|不含|排除余额|不要|去掉|不查|人民币|日期|创建时间|或|升降|"
        "排除交易后|剔除交易后|忽略交易后|不包括交易后|跳过|只显示|限前|前[0-9一二两三四五六七八九十]|以下|以上|区间|"
        "仅[看选]币种|同一?账号|外部|等于零|按组|分组|账户币种"
    ):
        return
    labels = {
        "unit_key": r"(?:交易|流水)?币种",
        "after_amount": r"(?:(?:交易|流水)后(?:账户)?)?余额",
        "event_no": r"(?:平台)?交易单号",
    }
    ordering = r"(升序|降序|从小到大|从大到小|少的在前|低的在前|多的在前|高的在前)"
    fields = {}
    for key, label in labels.items():
        for m in re.finditer(label + ordering, q.text):
            if key in fields and fields[key][1] != m[1]:
                return
            fields[key] = (m.start(), m[1])
    if len(re.findall(ordering, q.text)) != len(fields):
        return
    if not fields and q.needs("排序|先后|优先|在前|从.{0,4}到|排在"):
        return
    cols = _outputs(q.text, ("unit_key", "acct", "event_no", "after_amount"))
    ticket, owner, unit = _ref(e, "trans_no", "account_no", "currency_code")
    balance = amount(e, "balance_after")
    values = dict(event_no=ticket, acct=owner, unit_key=unit, after_amount=balance)
    boundary = _amount_test(q.text, r"(?:交易|流水)后(?:账户)?余额")
    order = tuple(
        values[key] + (" DESC" if how in ("降序", "从大到小", "多的在前", "高的在前") else " ASC")
        for key, (_, how) in sorted(fields.items(), key=lambda item: item[1][0])
    )
    return Layer(
        e,
        _project(cols, values),
        alias="t",
        where=(where, f"{balance} {boundary}"),
        order=order,
        label="逐笔限定状态和余额，按要求稳定排序",
    ).candidate("交易后余额是流水字段，成功状态、删除状态和余额阈值必须在同一笔交易上同时满足。")


def _ordinal(q, e, where):
    if not q.needs(
        "创建时间|发生时间",
        "当天|当日|每天|逐日|自然日",
        "本方",
        "序号|第几次|第几笔|顺序号",
        "交易单号(?:按)?(?:升序|正序|由小到大)",
        "后续|还剩|后来|之后|剩余",
    ) or q.needs(
        "当天[前后][0-9]|包含本笔|含本笔|"
        "渠道|类型|降序|逆序|倒序|倒数|从晚到早|从大到小|从[0零]|对方|用户|起始为[0零]|仅首|最近"
    ):
        return
    if not _unique_key(e.fields, e["trans_no"].lower()) or e.field("create_time").get(
        "is_nullable"
    ):
        return
    cols = _outputs(
        q.text,
        ("event_no", "acct", "unit_key"),
        position_no=r"(?:当天|当日|日内)?(?:交易|成功)?(?:顺序号|序号|次序|第几次|第几笔)",
        remaining=r"(?:当天|当日|日内)?(?:后续|剩余|后来|之后)(?:成功)?(?:交易|流水)?(?:笔数|次数)",
    )
    merge = q.needs(
        "跨币种|不(?:区)?分(?:交易)?币种|币种.{0,4}(?:一起|合并|合计)|所有币种|全部币种"
    )
    split = q.needs(
        "每[种个](?:交易)?币种|按(?:交易)?币种|(?<!不)(?<!不区)分交易币种|同一?(?:交易)?币种"
    )
    if (
        merge == split
        or (split and "unit_key" not in cols)
        or not {"position_no", "remaining"} <= set(cols)
    ):
        return
    ticket, owner, stamp = _ref(e, "trans_no", "account_no", "create_time")
    partition = (owner, f"DATE({stamp})")
    unit = {"unit_key": f"t.{e['currency_code']}"} if "unit_key" in cols else {}
    if split:
        partition += (unit["unit_key"],)
    seq = Layer(
        e,
        dict(
            event_no=ticket,
            acct=owner,
            **unit,
            position_no=over("ROW_NUMBER()", partition, (stamp, ticket)),
            total_n=over("COUNT(*)", partition),
        ),
        alias="t",
        where=(where,),
        label="本方账号和自然日内计算交易序号与总笔数",
    )
    values = dict(
        event_no="s.event_no",
        acct="s.acct",
        unit_key="s.unit_key",
        position_no="s.position_no",
        remaining="s.total_n - s.position_no",
    )
    return Layer(
        seq, _project(cols, values), alias="s", label="按序号扣除本笔及之前交易"
    ).candidate("分区总笔数减去当前序号即后续笔数，同一时刻按交易单号确定顺序。")


def _single_value(q, e, where):
    if (
        not {"pay_channel", "trans_type"} <= set(q.ir.dimensions)
        or not q.needs(
            "不(?:区)?分(?:交易)?币种|所有币种|币种合并|跨币种",
            "去重|不同|不重复",
            "本方",
            "笔数|次数",
        )
        or q.needs(
            "对方|持有人|按币种|同一币种|(?<!不)(?<!不区)分币种统计|开户|用户|日期|金额|至少|不足|不止|不要求|两个|多种|每天|另|时间|每个账号|不是|并非|非同一"
        )
    ):
        return
    constraints = re.findall(
        r"(?:同一|唯一|仅一|只有一|只用过?一|只通过一|只在一|仅用过?一)[个种条]?(?:的)?(支付渠道|交易类型)",
        q.text,
    )
    if len(set(constraints)) != 1:
        return
    single, group = ("method", "kind") if constraints[0] == "支付渠道" else ("kind", "method")
    keys = _outputs(q.text, ("kind", "method", "acct_count", "event_count"))
    if group not in keys:
        return
    kind, channel, owner = _ref(e, "trans_type", "pay_channel", "account_no")
    dims = dict(kind=kind, method=channel)
    field = dims[single]
    if e.field("pay_channel" if single == "method" else "trans_type").get("is_nullable"):
        return
    values = {
        **dims,
        single: f"MIN({field})",
        "event_count": "COUNT(*)",
        "acct_count": _count(owner),
    }
    return Layer(
        e,
        _project(keys, values),
        alias="t",
        where=(where,),
        group=(dims[group],),
        having=(f"{_count(field)} = 1",),
        label="全组验证唯一值，统计组内笔数和不同账号",
    ).candidate("先按主体分组，用去重计数检查整组是否只有一种取值，避免按该值拆组。")


def _diversity(q, e, a, where, active):
    """账户分层。多种业务、多渠道等资格取各账号内的不同值数。"""
    if not q.needs(
        "本方",
        "账户数|账号数",
        "可用余额",
        "合计|总额|总和|加总",
        "没(?:有)?(?:成功)?(?:交易|流水)|无(?:交易|流水)",
        "全部|所有|总数|总账户|账户总数",
        "交易币种不限|不限交易币种|所有交易币种|不(?:区)?分交易币种|跨币种|交易币种合并",
    ) or q.needs(
        "同币种|币种相同|币种一致|按交易币种|分交易币种计算|对方|持有人|用户|"
        "只列有|只看有|只算有|只统计有|不含没|不计没|不算没|只计有|都不算|冻结|已注销|全部账户的可用余额|所有账户的可用余额|"
        "余额大于|高于|低于|小于|大于|超过|至多|账户状态|未成功|按日|每日|每天|日期|至少成功|总笔数"
    ):
        return
    thresholds = re.findall(
        rf"至少(?:有|用过|使用过)?({_INTEGER})[个种条]?(?:不同的?)?(交易类型|业务类型|支付渠道)",
        q.text,
    )
    if len(set(thresholds)) != 1:
        return
    value, label = thresholds[0]
    limit = number(value)
    if q.needs("不止一种|不止一个") and limit != 2:
        return
    kind = "pay_channel" if label == "支付渠道" else "trans_type"
    if (kind == "pay_channel" and q.needs("交易类型|业务类型")) or (
        kind == "trans_type" and q.needs("支付渠道")
    ):
        return
    # 逻辑维度从输出清单取顺序，要求分组描述中出现的维度完整匹配。
    keys = _outputs(
        q.text,
        ("method", "unit_key", "acct_type"),
        accounts=r"(?:全部|所有|总)?(?:资金)?账[户号](?:总数|数|数量)",
        qualified=r"(?:(?:成功(?:办理|使用|做)过?)?至少|多业务|多渠道|符合|其中).{0,25}账[户号](?:数|数量)",
        amount_sum=r"(?:这批|这些|多业务|多渠道|上述|符合|达标|其).{0,15}可用余额(?:合计|总额|加总)",
    )
    if not {"accounts", "qualified", "amount_sum"} <= set(keys):
        return
    axes = {
        "method": ("开户渠道", "open_channel"),
        "unit_key": ("账户币种", "currency_code"),
        "acct_type": ("账户类型", "account_type"),
    }
    dims = {
        k: f"a.{a[name]}"
        for k, (word, name) in axes.items()
        if name in q.ir.dimensions and q.needs(word)
    }
    if not dims or dims.keys() != set(keys) & axes.keys():
        return
    activity = by_account(e, where, _count(f"t.{e[kind]}"), f"按本方账号统计不同{label}数")
    test = f"x.n_values >= {limit}"
    values = dict(
        **dims,
        accounts="COUNT(*)",
        qualified=_sum_if(test),
        amount_sum=_sum_if(test, amount(a, "balance", "a")),
    )
    return Layer(
        a,
        _project(keys, values),
        alias="a",
        joins=(Join(activity, "x", f"x.subject = a.{a['account_no']}", left=True),),
        where=(active(a, "a"),),
        group=tuple(dims.values()),
        label="保留全部账户，按账户属性汇总达标数和余额",
    ).candidate("先按账号判断成功交易的覆盖种类，关联到账户全集后独立汇总达标子集。")


def _every_fee(q, e, a, where, active):
    if not q.needs(
        "本方",
        "用户ID",
        "成功.{0,5}(?:笔数|次数)",
        "所有币种|全部币种|不(?:区)?分(?:交易)?币种|跨币种|币种.{0,4}(?:合并|一起)",
        "所有交易类型|全部交易类型|不(?:区)?分交易类型|交易类型.{0,4}(?:合并|一起)|交易类型不限",
        "每一?[次笔条]|笔笔",
    ) or q.needs(
        "对方|金额合计|总额|平均|不为|至少一笔手续费|只(?:统计|计|看|算)(?:收费|手续费)|"
        "非正|不大于|不要求|不需要|免费|免手续费|手续费为[0零]|最[高低]|按币种|按渠道|分币种统计|每日|每天|开户|无交易|无流水|没交易|"
        "不计(?!已删)|剔除手续费|仅需一笔|含零|不都|只要一笔|任意一笔|不含[0零]|全都不"
    ):
        return
    frequency = rf"至少(?:有|成功过?|有成功)?({_INTEGER})(?:笔|次)"
    minimum = re.findall(frequency, q.text)
    if len(set(minimum)) > 1:
        return
    limit = number(minimum[0]) if minimum else 1
    keys = _outputs(q.text, ("acct", "owner_id", "event_count", "method_count", "type_count"))
    if not {"acct", "event_count"} <= set(keys):
        return
    acct, owner = _ref(a, "account_no", "user_id", alias="a")
    values = dict(acct=acct, owner_id=owner, event_count="COUNT(*)")
    for key, field in (("method_count", "pay_channel"), ("type_count", "trans_type")):
        if key in keys:
            values[key] = _count(f"t.{e[field]}")
    # 删除最少笔数约束后，在“每笔”修饰的范围内绑定单笔阈值。NULL 亦不算达标。
    text = re.sub(frequency, "", q.text).replace("为正", ">0")
    threshold = _amount_test(
        text, r"(?:每一?[次笔条]|笔笔)(?:成功的?)?(?:交易|流水)?的?手续费(?:金额)?(?:都|均|全都)?"
    )
    test = conditional(f"{amount(e, 'fee_amount')} {threshold}")
    return Layer(
        e,
        _project(keys, values),
        alias="t",
        joins=(Join(a, "a", f"{acct} = t.{e['account_no']}"),),
        where=(where, active(a, "a")),
        group=(acct, owner),
        having=(f"COUNT(*) >= {limit}", f"MIN({test}) = 1"),
        label="按账号验证每笔费用条件",
    ).candidate("先保留全部成功流水，再验证组内每笔手续费均满足要求。")


@dataclass(frozen=True)
class Parties:
    keys: dict[str, str]
    users: dict[str, str]
    joins: tuple[Join, ...]


def bind_parties(q, e, a, active, *, optional=None, direction=None):
    """角色映射须与方向和显式两端说明一致。支持两种陈述顺序，冲突时不编译。"""
    if direction and q.flow.kind and direction != q.flow.kind:
        return
    direction = direction or q.flow.kind
    if direction not in ("转账支出", "转账收入"):
        return
    role = r"([付收]款)(?:方|人|账户|账号)"
    side = r"(?:流水)?([本对]方)(?:(?:资金)?账[户号])?"
    via = r"(?:用|对应|取|按|通过|查|匹配到?|是|为|找|查找|关联到?|确定)"
    claims = set(re.findall(role + via + side, q.text))
    claims.update((r, s) for s, r in re.findall(side + via + role, q.text))
    primary = "付款" if direction == "转账支出" else "收款"
    sides = {"本方": "account_no", "对方": "opposite_account_no"}
    mapping = {r: ("本方" if primary == r else "对方") for r in ("付款", "收款")}
    if claims != set(mapping.items()) or q.needs(
        "不按|不用|不查|不找|不匹配|不要求|不对应|反过来|相反|互换|颠倒|双方任意|无需|仅一端"
    ):
        return
    keys = {r: f"t.{e[sides[s]]}" for r, s in mapping.items()}
    aliases = {"付款": "p", "收款": "r"}
    return Parties(
        keys,
        {r: f"{s}.{a['user_id']}" for r, s in aliases.items()},
        tuple(
            Join(
                a,
                s,
                f"{s}.{a['account_no']} = {keys[role]} AND {active(a, s)}",
                left=role == optional,
            )
            for role, s in aliases.items()
        ),
    )


def _directions(text):
    """收支方向、本对方、收付款角色三项组成一条声明。双向场景不允许忽略冲突。"""
    direction = r"(支出|收入|转出|转入)(?:时|中|流水中|记录中|的)?"
    endpoint = r"(本方|对方)(?:资金)?(?:账号|账户)?"
    verb = r"(?:是|为|当|作为|对应|取|按|用)"
    party = r"(付款|收款)(?:人|方)?"
    claims = set(re.findall(direction + endpoint + verb + party, text))
    claims.update((d, s, p) for d, p, s in re.findall(direction + party + verb + endpoint, text))
    directions = set()
    for word, side, role in claims:
        debit = word in ("支出", "转出")
        if (debit == (side == "本方")) != (role == "付款"):
            return False
        directions.add(debit)
    # “转入时角色相反”只在另一方向已给出明确关系时成立。
    inverse = re.findall(
        direction + r"(?:角色|双方|两端|本对方)?(?:正好|刚好|恰好)?(?:相反|互换|对调)", text
    )
    if inverse:
        if len(directions) != 1 or len(inverse) != 1 or re.search("不相反|不对调|不互换", text):
            return False
        debit = inverse[0] in ("支出", "转出")
        if debit in directions:
            return False
        for side, role in re.findall(endpoint + verb + party, text):
            if ((not debit) == (side == "本方")) != (role == "付款"):
                return False
        directions.add(debit)
    return len(directions) == 2


def _binary_labels(text):
    """仅删除已解析的标记说明。“否则”与上一个条件相反。"""
    flags = {}
    rule = r"(不一致|不相同|不同|一致|相同|同|否则)(?:时|则)?(?:记为?|填|写|是|为|用|标为|=)?([01])(?![0-9.])"
    same = None
    for tag, n in re.findall(rule, text):
        if tag == "否则":
            if same is None:
                raise ValueError("缺少标记条件")
            same = not same
        else:
            same = tag in ("一致", "相同", "同")
        if flags.setdefault(same, n) != n:
            raise ValueError("标记冲突")
    if set(flags.values()) != {"0", "1"}:
        raise ValueError("标记值不完整")
    return re.sub(rf"\({rule}[,、]{rule}\)", "", text), flags


def _mapped_endpoints(q, e, a, where, active):
    """逐笔核对双方属性。先证明两种交易方向下的角色，再分别按未删除账户关联。"""
    if not q.needs(
        "逐笔|每一?笔",
        "交易单号",
        "转账支出|转出",
        "转账收入|转入",
        "(?:两端|双方|两边|两个账[户号]).{0,10}(?:匹配|找到|查到|存在)",
        "标记|标志|标识",
        "是否|相同|一致",
    ) or q.needs(
        "本金|手续费|时间|日期|支付渠道|余额|合并|去重|排序|同一人|自转|同一用户|未匹配|同币种|"
        "也保留|查不到|找不到|没匹配|只保留|不要求|无需|不管|到账|不匹配|"
        "(?:只|仅|忽略|排除)(?:列出?|看|取|统计|计)?(?:开户渠道|账户币种|账户类型)?(?:不?相同|不同|不?一致)|"
        "(?:仅|只|忽略|排除|不看|不计|不能是)(?:看|统计|取|算)?(?:转账)?(?:支出|收入|转入|转出)"
    ):
        return
    if not _directions(q.text):
        return
    attributes = {
        "开户渠道": "open_channel",
        "账户类型": "account_type",
        "账户币种": "currency_code",
    }
    attrs = [(k, v) for k, v in attributes.items() if q.needs(k)]
    if len(attrs) != 1:
        return
    literal, field = attrs[0]
    if a.field(field).get("is_nullable"):
        return
    text, flags = _binary_labels(q.text)
    # 方向列举限定流水种类，不是“输出包括……”的结果清单。
    text = re.sub(
        r"包括(?=(?:转入|转出|转账支出|转账收入)[和与及、](?:转入|转出|转账支出|转账收入)(?:[。;!?]|$))",
        "",
        text,
    )
    text = re.sub(r",(?=以及|和|与|及)", "", text)
    keys = _outputs(
        text,
        ("event_no",),
        payer=r"付款(?:人|方)?的?(?:资金)?账[号户]",
        payee=r"收款(?:人|方)?的?(?:资金)?账[号户]",
        payer_id=r"付款(?:人|方)?的?用户ID",
        payee_id=r"收款(?:人|方)?的?用户ID",
        same_flag=rf"(?:双方|两端|两个账户)?(?:的)?{literal}(?:是否)?(?:相同|一致)的?(?:标记|标志|标识)",
    )
    if not {"event_no", "same_flag"} <= set(keys):
        return
    if not ({"payer", "payee"} <= set(keys) or {"payer_id", "payee_id"} <= set(keys)):
        return
    kind, own, peer, ticket = _ref(e, "trans_type", "account_no", "opposite_account_no", "trans_no")
    debit, credit = (e.code("trans_type", word) for word in ("转账支出", "转账收入"))
    if debit == credit:
        return
    is_out = f"{kind} = {debit}"
    own_key = f"l.{a['account_no']}"
    peer_key = f"r.{a['account_no']}"
    values = dict(
        event_no=ticket,
        same_flag=conditional(f"l.{a[field]} = r.{a[field]}", flags[True], flags[False]),
    )
    for suffix, attribute in (("", "account_no"), ("_id", "user_id")):
        local, remote = f"l.{a[attribute]}", f"r.{a[attribute]}"
        values["payer" + suffix] = conditional(is_out, local, remote)
        values["payee" + suffix] = conditional(is_out, remote, local)
    return Layer(
        e,
        _project(keys, values),
        alias="t",
        joins=(
            Join(a, "l", f"{own_key} = {own} AND {active(a, 'l')}"),
            Join(a, "r", f"{peer_key} = {peer} AND {active(a, 'r')}"),
        ),
        where=(where, f"{kind} IN ({debit}, {credit})"),
        label="分别验证本方和对方账户，按收支切换角色",
    ).candidate("逐笔限定成功转账，流水与两端账户均核对删除状态，收付款角色依方向映射。")


def _source_direction(q):
    """交易方向来自来源描述。收款方看到的转入笔数也可以由支出流水计算。"""
    lists = _lists(q.text)
    if len(lists) != 1:
        return
    output = lists[0]
    scope = q.text[: output.start()] + "。" + q.text[output.end() :]
    debit = bool(re.search("转账支出|转出", scope))
    credit = bool(re.search("转账收入|转入", scope))
    if debit == credit:
        return
    return "转账支出" if debit else "转账收入"


def _leader(q, e, a, where, active):
    rank = q.ir.condition("rank", "window")
    # “前几名”并列时会有跳号和不跳号两种解释。只对明确按档位排名的限制放宽到多档。
    if q.needs("前[一二两三四五六七八九十0-9]") and (
        not rank
        or rank.op != "<="
        or not q.needs(rf"前{_INTEGER}档")
        or q.needs("排除前|跳过前|不看前|(?<!不)跳号排名")
    ):
        return
    limit = rank.value if rank else 1
    if not q.needs(
        "本金",
        "合计|累计|汇总|总额",
        "本金(?:累计|合计|总额|总和)?(?:最高|最多|最大|最低|最少|最小)|(?:最高|最多|最大|最低|最少|最小)(?:的)?(?:累计|合计)?本金",
        "不同|去重|不重复|笔数|次数",
        "并列.{0,6}(?:都|保留|全|一并)",
        "(?:两端|双方|两边|两个账[户号]).{0,8}(?:匹配|找到|查到|存在)",
        "渠道|交易币种",
        "付款",
        "收款",
    ) or q.needs(
        "只取|只留|只选|不保留|打破并列|取其一|仅取|仅留|只列一|只要一个|不含|金额相同取|"
        "账户币种|开户|逐笔|类型|不同账号|去重账号|不同账户|未匹配|也保留|也计入|"
        "大于|至少|小于|超过|高于|低于|跨币种|同币种|自转|同一人|同一用户|同一持有人|剔除自己|同一账户|对方不存在|按天|每天|日期|时间|余额|各户独立|不合并|分户|按账号排名|不去重|不分币种|不拆币种|失败也计|不计转入|不计转出|按笔数|次数最多|笔数最多"
    ):
        return
    direction = _source_direction(q)
    if not direction:
        return
    parties = bind_parties(q, e, a, active, direction=direction)
    winners = set(re.findall("([付收]款)(?:方|人)的?用户ID", q.text, re.I))
    if not parties or len(winners) != 1:
        return
    winner = winners.pop()
    other = "收款" if winner == "付款" else "付款"
    peer_axis = rf"{other}(?:人|方)?(?:的)?(?:资金)?账[号户]"
    if q.needs(
        rf"哪(?:位|个){other}(?:人|方)|{winner}(?:人|方)?(?:资金)?账[号户](?:分开|分别|单独|各算|各自)"
    ):
        return
    keys = _outputs(
        q.text,
        ("method", "unit_key"),
        party_id=r"(?:(?:累计|合计|汇总)?(?:转出|转入|交易)?本金(?:最高|最多|最大|最低|最少|最小)的)?"
        + winner
        + r"(?:人|方)的?用户ID",
        total_amt=r"(?:(?:他|其|该用户)(?:在(?:本|该|这)?组(?:内|里))?的?)?(?:累计|合计|汇总)?(?:转出|转入|交易)?本金(?:合计|总和|总额)?",
        tier_no=r"档位|排名|名次",
        other_no=peer_axis,
        event_count=rf"(?:(?:该人|此人|该用户|其|他|{winner}(?:方|人))的?)?(?:成功)?(?:转入|转出|转账|交易|流水)?(?:笔数|次数)",
        peers=rf"(?:.{{0,22}}(?:不同的?|不重复的?|去重的?){other}(?:人|方)|{other}(?:人|方)去重)(?:数|人数|数量)",
    )
    if not {"party_id", "total_amt"} <= set(keys) or not {"event_count", "peers"} & set(keys):
        return
    columns = {"method": "pay_channel", "unit_key": "currency_code"}
    dims = {k: f"t.{e[columns[k]]}" for k in keys if k in columns}
    # 用户与账号不在同一层。排名主体按用户合并，另一方可独立作为账号分区。
    peer_group = q.needs(rf"(?:按|每个|各个?|对每个|和|与|、){peer_axis}")
    if peer_group != ("other_no" in keys):
        return
    if peer_group:
        dims["other_no"] = parties.keys[other]
    if (
        not dims
        or ("method" in keys) != ("pay_channel" in q.ir.dimensions)
        or ("unit_key" in keys) != q.needs("交易币种|流水币种")
    ):
        return
    person = parties.users[winner]
    peer = parties.users[other]
    metrics = dict(**dims, party_id=person, total_amt=f"SUM({amount(e, 'trans_amount')})")
    if "peers" in keys:
        metrics["peers"] = _count(peer)
    if "event_count" in keys:
        metrics["event_count"] = "COUNT(*)"
    totals = Layer(
        e,
        metrics,
        alias="t",
        joins=parties.joins,
        where=(where, f"t.{e['trans_type']} = {e.code('trans_type', direction)}"),
        group=(*dims.values(), person),
        label="按指定维度和用户汇总各笔转账，区分账号与持有人粒度",
    )
    descending = q.needs("最高|最多|最大")
    if descending == q.needs("最低|最少|最小"):
        return
    ranked = _rank_groups(totals, dims, (("total_amt", descending),), dense=True)
    return Layer(
        ranked,
        {k: f"y.{k}" for k in keys},
        alias="y",
        where=(f"y.tier_no <= {limit}",),
        label="排名后筛选，保留并列用户",
    ).candidate("按流水方向定位收付两端，按用户合并名下账号，在各分区累计后筛选并列名次。")


def compile_activity(q, e, where, accounts, active):
    """账户、流水或收付两端只能选择一种粒度。额外未绑定条件保留给生成链。"""
    if (
        q.flow.status != "成功"
        or q.flow.excluded_success
        or q.plan.numeric_filters
        or set(q.ir.operations) & {"month", "running", "previous_delta"}
        or (
            q.ir.condition("trans_status", "subset")
            and q.needs("其中|分别(?!按|比较|排名|排行)|全部流水|所有流水")
        )
        or q.needs(
            "已有SQL|跨库|租户|权限|示例|例如|改为|不是|排除成功|之外|以外|未成功|失败|不成功|处理中|"
            "最近|过去|近[0-9一二两三四五六七八九十]|截至|昨天|今天|本月|本周|季度|按月|年度|今年|上周|去年|范围内|[0-9]{4}[-年/]|[0-9]+月[0-9]+日|"
            "人民币|美元|港币|CNY|USD|EUR|微信|支付宝|银联|指定|另加|另外|额外|也列|再加|同时返回|顺便|另列|加一列|多列|"
            "正常账户|账户正常|企业账户|个人账户|账户状态|子账户|冻结|名单|风险|充值|提现|退款|红包|实际金额|实际到账|"
            "不要求|仅限|不需要|不必|未删除以外|不排除|不剔除|不忽略|包含已删|只看已删|不管删除|含已删|不是|非成功|或者|之一|"
            "不计成功|不统计成功|忽略成功|仅显示|不包括成功|不考虑成功|不管是否成功|是否成功|正数|不为空|非空|非零|只看本方|上月"
        )
    ):
        return
    if q.needs("转账|转入|转出|支出|收入"):
        if q.both and q.needs("本金", "并列") and not q.needs("手续费"):
            return _leader(q, e, accounts(True), where, active)
        if q.both and not q.flow.kind and q.needs("标记|标志|标识", "付款", "收款"):
            return _mapped_endpoints(q, e, accounts(True), where, active)
        return
    if "dense" in q.ir.operations or q.needs("前[一二两三四五六七八九十0-9]"):
        return
    if set(q.flow.active_roles) == {"event"} and q.needs(
        "本金|手续费", "单笔|每笔|最[高低大小]的?一笔"
    ):
        if extreme := _extreme_value(q, e, where):
            return extreme
    if q.both and q.needs("最常|最频繁|次数最多|笔数最多|最少", "交易类型|支付渠道"):
        if selected := _mode(q, e, accounts(False), where, active):
            return selected
    if q.needs("手续费"):
        if q.both and not q.needs("本金|余额"):
            return _every_fee(q, e, accounts(False), where, active)
        return
    if q.needs("本金"):
        return
    if q.both and q.needs("可用余额"):
        return _diversity(q, e, accounts(False), where, active)
    if set(q.flow.active_roles) == {"event"}:
        if q.needs("余额"):
            return _balance_detail(q, e, where)
        if "remaining" in q.ir.operations:
            return _ordinal(q, e, where)
        return _single_value(q, e, where)
