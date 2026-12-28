"""流水规划的基本步骤。先定资格和粒度，再组合投影、分组、窗口和筛选。"""

from __future__ import annotations

import re

from ..chain.query_plan import QueryPlan
from .candidate_plan import Candidate, Catalog
from .ledger_steps_scope import (
    ACCT,
    COUNT,
    ID,
    KIND,
    MAIN,
    N,
    OP,
    PARTY,
    TICKET,
    TOTAL,
    UNIT,
    Request,
    comparison,
    require,
)
from .relational import Join, Layer, conditional, number, over
from .transaction_candidates import _accounts, _active, _identifier_type
from .transaction_cohorts import compile_cohort
from .transaction_layers import _count, _project, _rank_groups, _sum_if, amount

_CHANNEL = r"(?:支付)?渠道(?:名称|名)?"
_OPEN = r"(?:开户)?渠道(?:名称|名)?"
_POSITIVE = r"(?:为正数?|大于[0零]|>0)"
_FIRST = r"(?:首笔|首次|第一笔|第一次)"
_LAST = r"(?:末笔|最后一笔|最近一笔)"
_RATIO = r"(?:小数)?(?:占比|比例|比率|覆盖率)"
_END = r"(?:交易|流水)后(?:的|账户)?余额"


def _fraction(top, bottom):
    return f"1.0 * {top} / NULLIF({bottom}, 0)"


def _kind(q):
    names = set(re.findall(KIND, q.text))
    require(len(names) == 1)
    return names.pop()


def _success(e, kind=None):
    tests = (_active(e, "t"), f"t.{e['trans_status']} = {e.code('trans_status', '成功')}")
    if kind:
        tests += (f"t.{e['trans_type']} = {e.code('trans_type', kind)}",)
    return tests


def _link(cat, source, target, keys):
    """不绕过已声明的关联条件。跨类型与复合关系交还普通生成链。"""
    left, right = source.name.lower(), target.name.lower()
    require(left != right)
    for edge in cat.schema.get("relationships") or ():
        src, dst = ((edge.get(k) or "").lower() for k in ("from_table", "to_table"))
        if {src, dst} != {left, right}:
            continue
        require(not any(edge.get(k) for k in ("condition", "conditions", "additional_conditions")))
        pair = (edge.get("from_column"), edge.get("to_column"))
        if src != left:
            pair = pair[::-1]
        require(any(pair == (source[k], target[v]) for k, v in keys))


def _account_source(cat, e, *, peer=False):
    a = _accounts(cat, e, peer=peer)
    require(not a.field("account_no").get("is_nullable"))
    _link(cat, e, a, (("account_no", "account_no"), ("opposite_account_no", "account_no")))
    return a


def _currency(e, a, alias):
    dtype = a.field("currency_code").get("column_type")
    require(dtype and dtype == e.field("currency_code").get("column_type"))
    return f"t.{e['currency_code']} = {alias}.{a['currency_code']}"


def _account_row(a, *attributes):
    """元数据须先证明账号唯一。另在查询中拒绝重复的有效账号，防止复制流水。

    HAVING 限定每个账号有且仅有一条有效记录，MAX 只读取这一行的属性，
    不对冲突记录任意取值。派生表明确暴露账号为键，便于验证关联基数。
    """
    key = a["account_no"]
    return Layer(
        a,
        {key: f"u.{key}", **{a[k]: f"MAX(u.{a[k]})" for k in attributes}},
        alias="u",
        where=(_active(a, "u"),),
        group=(f"u.{key}",),
        having=("COUNT(*) = 1",),
        label="按账号确认唯一有效的账户记录",
    )


def _owner(e, a, *attributes, same=True):
    on = f"t.{e['account_no']} = a.{a['account_no']}"
    if same:
        on += " AND " + _currency(e, a, "a")
        attributes += ("currency_code",)
    return Join(_account_row(a, *attributes), "a", on)


def _axes(q, e, *, account=False):
    """逐笔事件的分组键与账号持有人的属性不混用。"""
    choices = {
        "unit_key": ("币种", UNIT, "currency_code"),
        "method": ("支付渠道", _CHANNEL, "pay_channel"),
        "acct": ("(?:本方(?:资金)?|资金)账号", ACCT, "account_no"),
    }
    values, labels = {}, {}
    for name, (mention, pattern, key) in choices.items():
        if re.search(mention, q.scope):
            labels[name] = pattern
            values[name] = f"t.{e[key]}"
    require("unit_key" in values and ("acct" in values) == account)
    return labels, values


def _grouped(q, e, dims, labels, values, where, *, having=(), joins=(), reason):
    names = q.columns(labels, *dims)
    require(set(names) & values.keys())
    return Layer(
        e,
        _project(names, {**dims, **values}),
        alias="t",
        joins=joins,
        where=where,
        group=tuple(dims.values()),
        having=having,
        label=reason,
    ).candidate(reason)


def _coverage(q, e, a):
    """先按本方账号压成一行。覆盖分子和分母都以账户为单位。"""
    kind = _kind(q)
    require(q.has("本方(?:资金)?账号", "开户渠道", "所有|全部|每个", "也列|也要|保留|照样列"))
    q.active(accounts=True)
    q.take(r"(?:忽略|不限|不分|不区分|不看)(?:交易)?币种|跨币种")
    bound = rf"(?:至少|不低于)?成功{kind}过?(?:{N}(?:次|笔))?"
    names = q.columns(
        {
            "origin": _OPEN,
            "population": r"(?:所有|全部)?(?:未删除?的?)?(?:资金)?账[号户](?:总数|数|数量)",
            "reached": rf"(?:其中)?(?:有过?|曾)?{bound}的?(?:资金)?账[号户]数",
            "coverage": rf"(?:后者占前者的?|其|{kind})?{_RATIO}",
        },
        "origin",
        "population",
        "reached",
        "coverage",
    )
    if "后者占前者" in q.text:
        require(names.index("population") < names.index("reached") < names.index("coverage"))
    count = re.search(rf"成功{kind}过?({N})(?:次|笔)", q.items[names.index("reached")])
    n = number(count[1]) if count else 1
    require(not count or q.has(rf"(?:至少|不低于)成功{kind}"))
    if "后两项" in q.scope:
        require(set(names[-2:]) == {"reached", "coverage"})
    q.finish(
        rf"(?:没有|无|没)(?:成功{kind}|达标账号)的?(?:渠道|分组)(?:也列出?|也要|照样列出?|也保留)",
        r"(?:后两项|占比|比例|覆盖率)?(?:记|填|补|写|按)[0零]",
        r"不同|开户渠道|覆盖率|匹配|关联|凭|本方(?:资金)?账号",
        kind,
    )
    matches = Layer(
        e,
        dict(subject=f"t.{e['account_no']}"),
        alias="t",
        where=_success(e, kind),
        group=(f"t.{e['account_no']}",),
        having=(f"COUNT(*) >= {n}",),
        label="按账号汇总合格流水，每个达标账号只保留一行",
    )
    key = f"a.{a['account_no']}"
    origin = f"a.{a['open_channel']}"
    whole, part = _count(key), _count("m.subject")
    return Layer(
        _account_row(a, "open_channel"),
        _project(
            names,
            dict(origin=origin, population=whole, reached=part, coverage=_fraction(part, whole)),
        ),
        alias="a",
        joins=(Join(matches, "m", f"m.subject = {key}", left=True),),
        group=(origin,),
        label="按开户渠道计算全部和达标账号数",
    ).candidate("从账户全集左连达标账号集合，重复交易不增加覆盖人数，无命中渠道仍计入。")


def _fee_summary(q, e):
    """逐笔费率、分组金额占比和免手续费笔数分别绑定除法、筛选和聚合层次。"""
    labels, dims = _axes(q, e, account=q.has("(?:本方(?:资金)?|资金)账号"))
    fee = amount(e, "fee_amount")
    values = {"volume": "COUNT(*)"}
    labels["volume"] = rf"(?:参与|成功|全部成功)?{COUNT}"
    where = _success(e)
    having = ()
    if q.has("费率"):
        require(q.has("平均|均值", "每笔|逐笔|单笔", "手续费除以(?:交易)?本金"))
        q.take(MAIN + _POSITIVE)
        q.take(r"(?:每笔|逐笔)(?:先)?(?:用)?手续费除以(?:交易)?本金")
        q.finish(
            r"(?:零手续费|手续费为[0零])的?也(?:参加|参与|计入|算)",
            r"每笔(?:权重一样|等权)|(?:算术|等权)?平均|均值|这些|做|把|比率|单笔|手续费率|费率",
            r"本方(?:资金)?账号|支付渠道|币种",
        )
        principal = amount(e, "trans_amount")
        where += (f"{principal} > 0",)
        labels["mean_rate"] = r"平均(?:单笔)?(?:手续)?费率(?:的?小数值)?"
        values["mean_rate"] = f"AVG({_fraction(fee, principal)})"
        reason = "先对本金为正的流水逐笔计算费率，再按指定维度等权平均。"
    elif q.has(_RATIO):
        kind = _kind(q)
        q.take(rf"(?:合计的?手续费|手续费{TOTAL}|总手续费)(?:必须)?{_POSITIVE}")
        require(not re.search(rf"(?:只|仅)[^,。;]{{0,6}}{kind}", q.scope))
        q.finish(
            rf"(?:如果)?(?:这组里)?(?:连一笔{kind}也没有|没有{kind}|没成功{kind}过?)(?:的组)?",
            rf"手续费来自{kind}|照样列出|也列出|也要|(?:占比|比例)?(?:写|补|填|记)[0零]|小数",
            r"(?:本方)?(?:资金)?账号|支付渠道|一个|币种|手续费|有多少|组",
        )
        test = f"t.{e['trans_type']} = {e.code('trans_type', kind)}"
        total = f"SUM({fee})"
        having = (f"{total} > 0",)
        labels.update(
            total_fee=rf"(?:全部成功(?:交易|流水)的?)?手续费{TOTAL}",
            part_fee=rf"{kind}手续费{TOTAL}",
            contribution=rf"(?:其中)?(?:成功)?{kind}(?:手续费)?(?:贡献|占这个合计)?的?{_RATIO}",
        )
        values.update(
            total_fee=total,
            part_fee=_sum_if(test, fee),
            contribution=_fraction(_sum_if(test, fee), total),
        )
        reason = "按全部成功流水汇总，分子只累加指定类型的手续费，分母为正的组才计算占比。"
    else:
        kind = _kind(q)
        require(re.search(rf"成功的?{kind}|{kind}成功", q.scope))
        q.finish(
            r"(?:免费|未收费)(?:指|是)?手续费(?:等于|为|=)[0零]",
            r"对账|要看|本方(?:资金)?账号|支付渠道|币种|手续费",
            kind,
        )
        where = _success(e, kind)
        labels.update(
            volume=rf"(?:成功)?(?:{kind})?{COUNT}",
            waived=rf"(?:未收手续费|免手续费|免费|手续费(?:为|等于|=)[0零])的?{COUNT}",
            charged=rf"(?:收取手续费|手续费{_POSITIVE})的?{COUNT}",
            actual_total=rf"实际(?:到账|扣减|收付)金额{TOTAL}",
            total_fee=rf"手续费{TOTAL}",
        )
        values.update(
            waived=_sum_if(f"{fee} = 0"), charged=_sum_if(f"{fee} > 0"), total_fee=f"SUM({fee})"
        )
        if q.has("实际"):
            values["actual_total"] = f"SUM({amount(e, 'actual_amount')})"
        reason = "只在指定类型的成功流水中计算笔数和条件指标，实际收付额取自原始字段。"
    return _grouped(q, e, dims, labels, values, where, having=having, reason=reason)


def _fee_benchmark(q, e):
    labels, dims = _axes(q, e)
    fee = amount(e, "fee_amount")
    q.take(r"(?:平均每笔|单笔平均|平均)手续费(?:为标准)?")
    test = q.take(rf"(?:手续费)?(?:严格)?({OP})(?:本币种)?(?:标准|均值|平均值)")
    op = comparison(test[1])
    summary = q.take(rf"手续费({OP})平均水平", optional=True)
    require(not summary or comparison(summary[1]) == op)
    require(not (q.has("偏高") and "<" in op))
    q.finish(
        r"(?:手续费为[0零]|零手续费|免手续费)的?也(?:参与|计入|参加|算进去|算)",
        r"财务|抽查|找出|收费偏高|那几笔|支付渠道|币种|单|只要",
    )
    labels.update(
        event_no=TICKET,
        fee_value=r"(?:实际)?手续费",
        benchmark=r"(?:该币种的|对应的)?(?:平均手续费|标准值|均值)",
    )
    names = q.columns(labels, *dims, "event_no", "fee_value", "benchmark")
    basis = Layer(
        e,
        {
            **dims,
            "event_no": f"t.{e['trans_no']}",
            "fee_value": fee,
            "benchmark": over(f"AVG({fee})", tuple(dims.values())),
        },
        alias="t",
        where=_success(e),
        label="在所有成功流水上计算各分区均值",
    )
    return basis.filter_rows(
        "x", names, f"x.fee_value {op} x.benchmark", label="用同一均值逐笔筛选并展示"
    ).candidate("保留含零手续费的完整比较基准，在窗口外筛选流水。")


def _type_rank(q, e):
    labels, dims = _axes(q, e)
    q.take(r"(?:按|分)(?:交易|业务)类型(?:加总|汇总|合计)手续费")
    q.take(rf"(?:只|仅)保留(?:手续费)?合计{_POSITIVE}的类型")
    rank = q.take(
        rf"(?:总手续费|手续费{TOTAL})(从高到低|从低到高|升序|降序)(?:选|取)?前({N})(?:个|名|类)?"
    )
    tie = q.take(r"(?:同额|相同|并列)(?:时)?(?:优先|取)(?:交易)?类型编码(?:较)?(小|大)的")
    n = number(rank[2])
    for count in re.findall(rf"(?:哪|不足)({N})(?:类|个)", q.scope):
        require(number(count) == n)
    q.finish(rf"哪{N}类|不足{N}个|有几个给几个", r"支付渠道|币种|手续费|主要来自|然后")
    amount_key = amount(e, "fee_amount")
    total = f"SUM({amount_key})"
    kind = f"t.{e['trans_type']}"
    labels.update(
        kind_code=r"交易类型(?:编码)?",
        volume=rf"(?:该类型的)?(?:成功)?{COUNT}",
        total_fee=rf"手续费{TOTAL}",
    )
    names = q.columns(labels, *dims, "kind_code", "total_fee")
    sums = Layer(
        e,
        {**dims, "kind_code": kind, "volume": "COUNT(*)", "total_fee": total},
        alias="t",
        where=_success(e),
        group=(*dims.values(), kind),
        having=(f"{total} > 0",),
        label="分类型统计成功笔数与手续费，保留合计为正的类型",
    )
    ranked = _rank_groups(
        sums, dims, (("total_fee", rank[1] in ("降序", "从高到低")), ("kind_code", tie[1] == "大"))
    )
    return ranked.filter_rows(
        "y", names, f"y.tier_no <= {n}", label="按各组内的序号截取"
    ).candidate("在合格类型之间按手续费合计排名，类型编码仅用于同额时决定先后。")


def _parties(q, e, a, kind, unit_side):
    """先验证两个方向声明，再把各自缺失策略、删除范围和币种资格放入对应的 ON。"""
    require(kind in ("转账支出", "转账收入"))
    sides = {"本方": "account_no", "对方": "opposite_account_no"}
    primary = "付款" if kind == "转账支出" else "收款"
    both = q.take(
        r"(?:两端|双方|两边|两头|两个账户)?(?:均|都)(?:得|必须)?能?(?:查到|匹配到?|找到)",
        optional=True,
    )
    joins = []
    for role, alias in (("付款", "p"), ("收款", "r")):
        side = "本方" if role == primary else "对方"
        target = rf"{role}(?:方|人|账户|账号)"
        source = rf"{side}(?:(?:资金)?账[户号])?"
        via = r"(?:查|找|取|是|为|用|匹配|关联|对应|通过)"
        claim = rf"(?:{source}{via}?{target}|{target}{via}{source})"
        optional = False
        if both:
            q.take(claim)
        else:
            # 省略角色的“查不到”只能紧跟对应匹配说明。
            missing = q.take(
                rf"{claim},?(?:查不到|找不到|没找到|未匹配到?)(?:{target})?(?:也|仍|就)?"
                rf"(保留|跳过|略过|排除)(?:这笔|该笔)?(?:转账|流水|交易)?"
            )
            optional = missing[1] == "保留"
            require(not optional or role != unit_side)
        on = f"{alias}.{a['account_no']} = t.{e[sides[side]]}"
        attributes = ["user_id"]
        if unit_side == role:
            on += " AND " + _currency(e, a, alias)
            attributes.extend(("currency_code", "balance"))
        joins.append(Join(_account_row(a, *attributes), alias, on, left=optional))
    return tuple(joins)


def _transfers(q, e, a):
    q.active(accounts=True, parties=True)
    kind = _kind(q)
    require(re.search(rf"成功的?{kind}|交易成功的?{kind}|{kind}成功", q.scope))
    principal = amount(e, "trans_amount")
    where = _success(e, kind)
    member = q.take(rf"([付收]款){PARTY}(?:与|和)(?:交易|流水)(?:同币种|币种相同)", optional=True)
    role = member[1] if member else ""
    joins = _parties(q, e, a, kind, role)
    labels = dict(payer=rf"付款{ID}", recipient=rf"收款{ID}")
    payer, recipient = (f"{key}.{a['user_id']}" for key in ("p", "r"))
    if role:
        alias = "p" if role == "付款" else "r"
        balance = amount(a, "balance", alias)
        test = q.take(rf"(?:当前)?{role}{PARTY}的?可用余额({OP})(?:这笔|该笔)?{MAIN}")
        q.finish(
            rf"(?:收到|付出)一笔转账本金后|{role}{PARTY}(?:目前|当前)?的?可用余额",
            r"还够覆盖|这笔本金|吗|要求",
            kind,
        )
        names = q.columns(
            {
                **labels,
                "event_no": TICKET,
                "principal": MAIN,
                "available": role + PARTY + "的?可用余额",
            },
            "event_no",
            "available",
        )
        return Layer(
            e,
            _project(
                names,
                dict(
                    event_no=f"t.{e['trans_no']}",
                    payer=payer,
                    recipient=recipient,
                    principal=principal,
                    available=balance,
                ),
            ),
            alias="t",
            joins=joins,
            where=(*where, f"{balance} {comparison(test[1])} {principal}"),
            label="逐笔核对收付双方，只对指定账户核实币种和余额",
        ).candidate("按转账方向分别定位收付款账户，比较指定一方的当前可用余额和当笔本金。")

    require(q.has("交易币种|流水币种"))
    unit = f"t.{e['currency_code']}"
    labels.update(
        unit_key=UNIT,
        volume=rf"(?:这个人的|该人的?)?(?:收款|汇款|转账|转入)?{COUNT}",
        principal=rf"(?:收到的|转入的)?{MAIN}{TOTAL}",
    )
    values = {"volume": "COUNT(*)", "principal": f"SUM({principal})"}
    if not q.has("并列|第一名|排名"):
        require(not joins[1].left)
        q.take(rf"(?:按|分)收款{ID}(?:和|与|、){UNIT}")
        q.finish(r"收款人|资金来源", kind)
        dims = {"recipient": recipient, "unit_key": unit}
        labels.pop("payer")
        labels.update(
            payers=r"(?:能查到的|查到的)?(?:不同的?|去重的?)付款(?:人|方)(?:用户|用户ID)?数"
        )
        values.update(payers=_count(payer))
        return _grouped(
            q,
            e,
            dims,
            labels,
            values,
            where,
            joins=joins,
            reason="按收款用户和交易币种汇总，笔数计流水，付款人数只计匹配到的不同用户。",
        )

    require(not any(j.left for j in joins))
    q.take(r"(?:并列第一(?:全部|都)保留|第一名有几个给几个|并列(?:都|全部)(?:保留|列出))")
    score = q.take(rf"{MAIN}(?:{TOTAL})?(最多|最高|最少|最低)")
    q.take(rf"(?:每个|按|各)收款{PARTY}")
    q.finish(
        rf"收款{PARTY}|谁给它|转入|转给它|做依据|币种|评比|比较|对于|收过转账|资金账户",
        rf"(?:哪位)?付款人|多个付款{PARTY}|属于一个人|就?合并|按人|名下多户",
        kind,
    )
    labels.pop("recipient")
    labels["payee_key"] = rf"收款{PARTY}"
    names = q.columns(labels, "payee_key", "unit_key", "payer", "principal")
    dims = {"payee_key": f"r.{a['account_no']}", "unit_key": unit}
    totals = Layer(
        e,
        {**dims, "payer": payer, **values},
        alias="t",
        joins=joins,
        where=where,
        group=(*dims.values(), payer),
        label="按收款账号和交易币种合并同一付款人的转账",
    )
    ranked = _rank_groups(totals, dims, (("principal", score[1] in ("最多", "最高")),), dense=True)
    return ranked.filter_rows("z", names, "z.tier_no = 1", label="保留每组全部并列首名").candidate(
        "收款端按账号分区，付款端按用户合计本金，合并同一人名下的多个账号。"
    )


def _balance(q, e, a):
    q.active(accounts=True)
    q.take(
        r"本方(?:资金)?账号(?:、|和|与)币种(?:都)?(?:与资金账户)?(?:对得上|相同|一致)|本方(?:资金)?账号匹配且同币种"
    )
    current = r"(?:该户|本方账户)?(?:当前)?可用余额"
    money = rf"({current}|{_END})"
    test = q.take(rf"{money}({OP}){money}")
    difference = q.take(rf"{money}减去?(?:当笔)?{money}")

    def operands(left, right):
        balance, ending = amount(a, "balance", "a"), amount(e, "balance_after")
        a_first = bool(re.fullmatch(current, left))
        require(a_first != bool(re.fullmatch(current, right)))
        return (balance, ending) if a_first else (ending, balance)

    high, low = operands(*difference.groups())
    left, right = operands(test[1], test[3])
    require(q.has("风险等级", "币种"))
    q.finish(
        r"本方账户|资金账户|(?:账户)?风险等级|币种|情形|只核对|只比较|结果|差额用|有多少",
        r"无命中的组(?:不用报|不列)|只列有符合条件流水的组合",
    )
    labels = dict(
        risk_code=r"(?:风险)?等级(?:编码)?",
        unit_key=r"(?:账户)?币种",
        volume=rf"(?:这样的|符合条件的)?(?:流水有几笔|{COUNT})",
    )
    dims = {"risk_code": f"a.{a['risk_level']}", "unit_key": f"a.{a['currency_code']}"}
    metrics = {"volume": "COUNT(*)"}
    for op, word in (("MAX", "最大|最高"), ("MIN", "最小|最低"), ("AVG", "平均")):
        name = op.lower() + "_gap"
        labels[name] = rf"(?:{word})的?(?:单笔)?差(?:值|额)"
        metrics[name] = f"{op}({high} - {low})"
    where = (*_success(e), f"{left} {comparison(test[2])} {right}")
    return _grouped(
        q,
        e,
        dims,
        labels,
        metrics,
        where,
        joins=(_owner(e, a, "balance", "risk_level"),),
        reason="匹配本方账号与账户币种，逐笔比较余额后按给出的减法方向计算差额。",
    )


def _timeline(q, e):
    """有序分区总是先包含合格状态的全部交易，锚点条件不能裁掉相邻项。"""
    q.active()
    labels, dims = _axes(q, e, account=True)
    partition = tuple(dims.values())
    order = q.order(e)
    if q.has("紧接|下一笔"):
        kind = _kind(q)
        require(q.has(_FIRST + "成功" + kind, "紧接|下一笔", "成功交易|成功流水"))
        q.take(rf"(?:没有|无){_FIRST}{kind}或后续成功(?:交易|流水)的?(?:组合|分组)?(?:不列|跳过)")
        q.finish(
            rf"(?:后面那笔|下一笔)(?:仍|也)?(?:可以|可)是{kind}|{_FIRST}|{kind}",
            r"本方(?:资金)?账号|币种|找出|之后|紧接着?|那笔|排|时",
        )
        labels.update(
            anchor_id=rf"{_FIRST}{kind}(?:交易)?单号",
            following_id=rf"下一笔的?{TICKET}",
            following_kind=r"下一笔的?交易类型(?:编码)?",
        )
        names = q.columns(labels, *dims, "anchor_id", "following_id")
        event = f"t.{e['trans_no']}"
        field = f"t.{e['trans_type']}"
        code = e.code("trans_type", kind)
        running = over(
            _sum_if(f"{field} = {code}"),
            partition,
            order,
            "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW",
        )
        seq = Layer(
            e,
            {
                **dims,
                "anchor_id": event,
                "anchor_kind": field,
                "following_id": over(f"LEAD({event})", partition, order),
                "following_kind": over(f"LEAD({field})", partition, order),
                "seen": running,
            },
            alias="t",
            where=_success(e),
            label="在完整成功序列上找下一笔并累计指定类型出现次数",
        )
        return seq.filter_rows(
            "x",
            names,
            f"x.anchor_kind = {code}",
            "x.seen = 1",
            "x.following_id IS NOT NULL",
            label="取指定类型第一次出现且存在后续记录的行",
        ).candidate("先取得紧邻的下一笔成功交易，再筛选第一笔目标类型的交易。")

    low = q.take(rf"(?:凑不够|不足)({N})笔的?(?:跳过|不列)|至少(?:有)?(?:成功过?)?({N})(?:笔|次)")
    size = number(low[1] or low[2])
    require(size >= 2)
    q.finish(
        r"首尾两次|首末两笔|交易后余额|相差多少|吗|本方(?:资金)?账号|币种|单独|时|排|整个统计期|变化|组合",
    )
    labels.update(
        opening_value=_FIRST + r"(?:成功)?" + _END,
        closing_value=_LAST + r"(?:成功)?" + _END,
        volume=COUNT,
        change_up=rf"{_LAST}(?:余额)?减去?{_FIRST}(?:余额)?的?(?:余额)?差(?:值|额)?",
        change_down=rf"{_FIRST}(?:余额)?减去?{_LAST}(?:余额)?的?(?:余额)?差(?:值|额)?",
    )
    names = q.columns(labels, *dims, "opening_value", "closing_value")
    seq = Layer(
        e,
        {
            **dims,
            "observed": amount(e, "balance_after"),
            "idx": over("ROW_NUMBER()", partition, order),
            "volume": over("COUNT(*)", partition),
        },
        alias="t",
        where=_success(e),
        label="按完整交易顺序定位首末笔并计算每组笔数",
    )
    first = f"MAX({conditional('x.idx = 1', 'x.observed', 'NULL')})"
    last = f"MAX({conditional('x.idx = x.volume', 'x.observed', 'NULL')})"
    axes = {k: "x." + k for k in dims}
    return Layer(
        seq,
        _project(
            names,
            {
                **axes,
                "opening_value": first,
                "closing_value": last,
                "volume": "COUNT(*)",
                "change_up": f"{last} - {first}",
                "change_down": f"{first} - {last}",
            },
        ),
        alias="x",
        group=tuple(axes.values()),
        having=(f"COUNT(*) >= {size}",),
        label="筛选满足笔数的分区，按指定方向计算两端余额差",
    ).candidate("在每个分区按首末位置各取一次交易后余额，再按指定顺序相减。")


def _one_per(q, e, columns, partition, joins, where, *, latest=False):
    row = over("ROW_NUMBER()", (partition,), q.order(e, latest=latest))
    return Layer(
        e,
        {**columns, "position_no": row},
        alias="t",
        joins=joins,
        where=where,
        label="在已关联的合格流水中按主体、创建时间及同刻单号排序",
    )


def _owner_fees(q, e, a):
    q.active(accounts=True)
    q.take(r"本方(?:资金)?账号(?:关联|匹配)(?:资金账户)?")
    q.take(r"(?:交易|流水)币种(?:等于账户币种|与账户(?:币种)?相同)|同币种")
    require(q.has("开户渠道", "账户币种", _FIRST))
    rows = _one_per(
        q,
        e,
        dict(
            origin=f"a.{a['open_channel']}",
            unit_key=f"a.{a['currency_code']}",
            first_fee=amount(e, "fee_amount"),
        ),
        f"a.{a['account_no']}",
        (_owner(e, a, "open_channel"),),
        _success(e),
    )
    q.finish(
        r"如果|要给|资金账号|退回|返还|收|手续费|开户渠道|预算|需要准备|多少钱|只有|只认|才有资格|取|选|一笔|账户币种|时|为",
        r"(?:没有|无)符合条件(?:账户|交易)的(?:分组|组|组合)(?:不用出|不列)",
        _FIRST,
    )
    names = q.columns(
        dict(
            origin=_OPEN,
            unit_key=r"(?:账户)?币种",
            eligible=r"(?:符合条件的|有这类交易的)?(?:资金)?账[户号]数",
            charged=rf"(?:其中)?{_FIRST}(?:手续费|收费){_POSITIVE}的?(?:资金)?账[户号]数",
            rebate=rf"应退总金额|(?:应退|应返|{_FIRST})?手续费{TOTAL}",
        ),
        "origin",
        "unit_key",
        "rebate",
    )
    return Layer(
        rows,
        _project(
            names,
            dict(
                origin="x.origin",
                unit_key="x.unit_key",
                eligible="COUNT(*)",
                charged=_sum_if("x.first_fee > 0"),
                rebate="SUM(x.first_fee)",
            ),
        ),
        alias="x",
        where=("x.position_no = 1",),
        group=("x.origin", "x.unit_key"),
        label="每账号只取首笔，按开户渠道和账户币种统计首笔费用",
    ).candidate("先核对本方账号和币种，首笔手续费为正只限定条件计数，零费用组仍保留。")


def _listed(q, e, a, cat):
    q.active(accounts=True, listing=True)
    require(not q.has("成功|失败"))
    q.take(r"不限(?:交易)?状态和币种|不分(?:交易)?状态和币种")
    q.take(r"(?:名单)?是否过期不用管|不看到期|忽略到期|过期也算")
    require(q.has("本方", "持有人", "用户ID", "名下", "只列有交易|只看有流水", _LAST))
    target = q.take(r"(?:对象)?类型(?:为|是|=)?([0-9]+)的?对象ID")
    b = cat.table("target_id", "target_type", "is_deleted", "expire_time")
    _link(cat, b, a, (("target_id", "user_id"),))
    code = b.code("target_type", "用户")
    require(
        target[1] == code
        and _identifier_type(a.field("user_id")) == _identifier_type(b.field("target_id"))
    )
    members = Layer(
        b,
        dict(subject=f"b.{b['target_id']}"),
        alias="b",
        distinct=True,
        where=(_active(b, "b"), f"b.{b['target_type']} = {code}"),
        label="按对象类型筛选未删除的用户，按 ID 去重",
    )
    holder = f"a.{a['user_id']}"
    rows = _one_per(
        q,
        e,
        dict(
            owner_id=holder,
            acct=f"t.{e['account_no']}",
            event_no=f"t.{e['trans_no']}",
            state_code=f"t.{e['trans_status']}",
        ),
        holder,
        (_owner(e, a, "user_id", same=False), Join(members, "m", f"m.subject = {holder}")),
        (_active(e, "t"),),
        latest=True,
    )
    q.finish(
        r"知道|用户黑名单|名单|上|每位|持有人|是什么|用户ID|合并|他|名下|资金账号|本方|最近(?:一笔)?|取|有交易的人|每人",
        _LAST,
    )
    names = q.columns(
        dict(
            owner_id=r"(?:持有人)?用户ID",
            acct=rf"(?:{_LAST}交易的)?{ACCT}",
            event_no=TICKET,
            state_code=r"交易状态(?:编码)?",
        ),
        "owner_id",
        "event_no",
    )
    return rows.filter_rows(
        "x", names, "x.position_no = 1", label="每位持有人取最近一笔"
    ).candidate(
        "名单用户先去重，再合并该持有人名下所有账号以本方身份参与的流水，逐人选取最近一笔。"
    )


def build(plan: QueryPlan, cat: Catalog) -> Candidate | None:
    """仅在完整解析来源、过滤、分组、输出和顺序后提供独立候选。"""
    if cat.dialect not in ("sqlite", "mysql") or not plan.has("交易|流水|转账"):
        return
    if cohort := compile_cohort(plan, cat):
        return cohort
    try:
        q = Request.parse(plan.ir.text)
        e = cat.table("trans_no", "account_no", "trans_status", "is_deleted")
        if q.has("黑名单"):
            return _listed(q, e, _account_source(cat, e), cat)
        require(
            re.search("(?<![未不没非])成功", q.scope)
            or q.has("开户渠道", _RATIO)
            or q.has(r"全部成功(?:交易|流水)的?手续费", _RATIO)
        )
        if q.has("收款", "付款"):
            return _transfers(q, e, _account_source(cat, e, peer=True))
        if q.has("开户渠道"):
            a = _account_source(cat, e)
            if q.has(_RATIO):
                return _coverage(q, e, a)
            return _owner_fees(q, e, a)
        if q.has("可用余额"):
            return _balance(q, e, _account_source(cat, e))
        if q.has("创建时间|最早创建"):
            return _timeline(q, e)
        require(q.has("手续费"))
        q.active()
        if q.has("交易类型", "前" + N):
            return _type_rank(q, e)
        if q.has("交易单号|流水号", "平均|均值"):
            return _fee_benchmark(q, e)
        return _fee_summary(q, e)
    except (ValueError, KeyError):
        return
