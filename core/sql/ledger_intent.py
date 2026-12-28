"""从结果列反推交易的行、分组及窗口。无法完整解释要求时不产生候选。"""

from __future__ import annotations

from dataclasses import replace
import re

from ..chain.query_plan import QueryPlan
from . import ledger_intent_roles as roles
from .candidate_plan import Candidate, Catalog
from .ledger_intent_scope import (
    AGGREGATES,
    BATCH,
    FEE,
    FREE,
    PAID,
    RAW,
    SAME,
    SHARES,
    Output,
    parse,
)
from .ledger_steps import _fraction, _success
from .ledger_steps_scope import ACCT, KIND, MAIN, N, OP, TOTAL, Request, require
from .relational import Layer, conditional, number, over
from .series_repair import _label
from .step_scope import project
from .transaction_candidates import _identifier_type
from .transaction_layers import _amount_test, _count, _rank_groups, amount
from .transaction_metrics import _DIMENSIONS, _detail, _subset

_POSITIVE = r"(?:为正数?|(?:大于|>)[0零])"
_OMITTED = r"(?:未填写?|没填写?|缺失)"
_BOTH_EMPTY = r"(?:NULL或空(?:字符)?串|空(?:字符)?串或NULL)"
_MERGE = r"(?:交易)?币种合并|跨币种|不分(?:交易)?币种"
_GROUPS = _DIMENSIONS.keys() - {"event_no"}


def _batch(e):
    columns = [
        v for k, v in e.fields.items() if k == "order_batch_no" or re.fullmatch(BATCH, _label(v))
    ]
    require(len(columns) == 1 and _identifier_type(columns[0]) == "text")
    return "t." + e[columns[0]["column_name"].lower()]


def _fee_test(q, *, optional):
    # “没收手续费”必须整体识别，不能再由其中的“收手续费”得到相反的约束。
    subset = set()

    def test(m):
        subset.add("free" if m[1] else "paid")
        return ","

    q.scope = re.sub(rf"({FREE})|{PAID}", test, q.scope)
    require(len(subset) == 1 or (optional and not subset))
    return subset.pop() if subset else None


def _detail_rows(q: Request, out: Output, e, where, *, explicit_kind):
    out.check(_GROUPS, RAW.keys() | {"event_no", "batch_no"}, "event_no")
    fields = _detail(e, out.names)
    fields.update({name: amount(e, RAW[name]) for name in out.measures & RAW.keys()})
    if subset := _fee_test(q, optional=explicit_kind):
        where += (_subset(e, subset),)
    if "batch_no" in out.names:
        fields["batch_no"] = _batch(e)
    if re.search(BATCH, q.scope):
        mode = q.take(rf"{BATCH}(?:是|为)?({_BOTH_EMPTY}|NULL|空(?:字符)?串)(?:都?算{_OMITTED})?")
        q.take(rf"{_OMITTED}{BATCH}|{BATCH}{_OMITTED}", optional=True)
        batch = fields.get("batch_no") or _batch(e)
        tests = []
        if "NULL" in mode[1].upper():
            tests.append(f"{batch} IS NULL")
        if "空" in mode[1]:
            tests.append(f"{batch} = ''")
        where += (" OR ".join(tests),)
    bound = q.take(
        rf"({MAIN}(?:{OP})(?:[0-9]{{1,12}}(?:[.][0-9]{{1,4}})?|{N}[百千万]?|零))(\(含\))?",
        optional=True,
    )
    if bound:
        comparison = _amount_test(bound[1], MAIN)
        require(not bound[2] or comparison.startswith((">=", "<=")))
        require(not q.has("大额") or comparison.startswith(">"))
        where += (f"{amount(e, 'trans_amount')} {comparison}",)
    else:
        require(not q.has("大额|门槛"))
    q.finish(r"明细|哪些|却|抽查|大额|只取|门槛按(?:交易)?币种")
    return Layer(
        e,
        project(out.names, fields),
        alias="t",
        where=where,
        label="分开核对交易类型、金额和批次号条件，按原列序输出明细",
    ).candidate("收费与否由手续费金额判断，交易类型仅采用明确指定的业务类型。")


def _rolling(q: Request, out: Output, e, where):
    """逐笔而非分组输出，排序、行框和有效记录数分别求证。"""
    out.check(_GROUPS, AGGREGATES.keys() | RAW.keys() | {"event_no"}, "event_no")
    measures = out.measures & AGGREGATES.keys()
    require(measures and out.axes)
    dims = out.flow_axes(q, e)
    order = q.order(e)
    width = number(q.take(rf"(?:最近|近)({N})笔")[1])
    require(width >= 2)
    preceding = q.take(rf"前面?(?:紧邻|相邻)?的?({N})笔")
    require(number(preceding[1]) == width - 1)
    q.take(r"(?:本笔|当前这?笔)(?:和|与|以及)(?:它的?|其)?")
    incomplete = q.take(
        rf"(?:不足|凑不够|不满)({N})笔的?(?:暂)?(不展示|不列出?|跳过|不显示|也展示|也保留|按实际笔数计算)"
    )
    require(number(incomplete[1]) == width)
    complete_only = incomplete[2] in ("不展示", "不列", "不列出", "跳过", "不显示")
    fields = _detail(e, out.names)
    fields.update({name: amount(e, RAW[name]) for name in out.measures & RAW.keys()})
    terms = []
    partition = tuple(dims.values())
    for name in measures:
        label = out.label(q, name)
        repeated = re.match(rf"(?:这|最近|近)({N})笔的?", label)
        require(not repeated or number(repeated[1]) == width)
        terms.append(re.escape(label[repeated.end() :] if repeated else label))
        op, field = AGGREGATES[name]
        fields[name] = over(
            f"{op}({amount(e, field)})",
            partition,
            order,
            f"ROWS BETWEEN {width - 1} PRECEDING AND CURRENT ROW",
        )
    q.finish(r"逐笔|每笔|排|时", *out.terms(*terms))
    fields = project(out.names, fields)
    if complete_only:
        fields["position_no"] = over("ROW_NUMBER()", partition, order)
    rows = Layer(
        e,
        fields,
        alias="t",
        where=where,
        label="在合格交易序列逐笔计算含当前行的滑动窗口",
    )
    if not complete_only:
        return rows.candidate("保留开头不足指定窗口宽度的记录，按已有笔数计算。")
    return rows.filter_rows(
        "w",
        out.names,
        f"w.position_no >= {width}",
        label="仅展示已凑满指定笔数的窗口",
    ).candidate("每笔按创建时间和同刻单号定位，窗口外过滤开头不足指定笔数的记录。")


def _account_counts(q, out, e):
    """收费与免费是各自独立的账号集合，二者可以相交。"""
    key = f"t.{e['account_no']}"
    require("acct" not in out.axes)
    values = {}
    for name, condition, label in (
        ("free_accounts", "free", FREE),
        ("paid_accounts", "paid", PAID),
    ):
        if name in out.measures:
            values[name] = _count(conditional(_subset(e, condition), key, "NULL"))
            q.take(rf"(?:又)?有?多少{ACCT}(?:享受过?)?{label}", optional=True)
    if len(values) == 2:
        q.take(rf"两种情况都有的{ACCT}(?:两边)?各算一次", optional=True)
    return values


def _rate(q, e):
    q.take(rf"{MAIN}{_POSITIVE}")
    q.take(rf"(?:每条|每笔|逐笔|单笔)(?:成功的?)?(?:交易|流水)?(?:用)?{FEE}除以{MAIN}")
    q.take(rf"{FREE}的?也(?:算一笔|参与|计入|计算)", optional=True)
    fee, principal = amount(e, "fee_amount"), amount(e, "trans_amount")
    return f"AVG({_fraction(fee, principal)})", f"{principal} > 0"


def _type_order(q, out, sums, dims):
    require("kind" in dims and len(dims) >= 2 and len(sums) == 1)
    key = next(iter(sums))
    value = FEE if AGGREGATES[key][1] == "fee_amount" else MAIN
    q.take(rf"(?:总{value}|{value}{TOTAL})")
    q.take(rf"(?:仅在|只看|只保留)(?:{value})?合计{_POSITIVE}的类型")
    order = q.take(rf"(?:取|选)(?:金额|合计)?(最大|最高|最小|最低)的?({N})(?:个|类|名)")
    tie = q.take(r"(?:同额|并列)(?:时)?(?:先选|优先|先取)(?:交易)?类型编码(?:较)?(小|大)的")
    limit = number(order[2])
    few = q.take(rf"只有({N})个达标就只报({N})个", optional=True)
    require(not few or number(few[1]) == number(few[2]) < limit)
    q.finish(r"给|做一张|分|贡献榜|排|算出|入选类型|类型|仅在", value, *out.terms())
    partition = tuple(k for k in dims if k != "kind")
    ordering = ((key, order[1] in ("最大", "最高")), ("kind", tie[1] == "大"))
    return partition, ordering, limit, (f"{sums[key]} > 0",)


def _share(q, out, dims, sums, name):
    key = SHARES[name]
    require(key in sums and "method" in dims and len(dims) >= 2)
    label = out.label(q, name)
    if label.startswith("它"):
        pos = out.names.index(name)
        require(pos > 0 and out.names[pos - 1] == key)
    partition = tuple(k for k, pattern in SAME.items() if re.search(pattern, label))
    require(set(partition) == dims.keys() - {"method"})
    q.take(r"分母(?:为|等于)[0零]时(?:比例|占比)?(?:留|返回|填)NULL")
    value = FEE if AGGREGATES[key][1] == "fee_amount" else MAIN
    if "kind" in dims:
        q.take("同一种业务", optional=True)
    q.finish(r"贡献了?多少|分开比较|有成功交易|渠道", value, *out.terms())
    return partition


def _summary(q: Request, out: Output, e, where):
    counts = {"acct_count", "paid_accounts", "free_accounts"}
    supported = counts | {"event_count", "mean_rate"} | AGGREGATES.keys() | SHARES.keys()
    out.check(_GROUPS, supported)
    require(out.axes)
    dims = out.flow_axes(q, e)
    if "unit_key" not in dims:
        q.take(_MERGE, optional=True)
    values = {"event_count": "COUNT(*)"}
    if out.measures & counts:
        values.update(_account_counts(q, out, e))
        values["acct_count"] = _count(f"t.{e['account_no']}")
    if "mean_rate" in out.measures:
        values["mean_rate"], positive = _rate(q, e)
        where += (positive,)
    sums = {}
    for name in out.measures & AGGREGATES.keys():
        op, field = AGGREGATES[name]
        values[name] = f"{op}({amount(e, field)})"
        if op == "SUM":
            sums[name] = values[name]
    shares = out.measures & SHARES.keys()
    rank = q.has("排名|榜|并列|优先")
    having = ()
    if rank:
        require(not shares)
        partition, ordering, limit, having = _type_order(q, out, sums, dims)
    elif shares:
        require(len(shares) == 1)
        share = next(iter(shares))
        partition = _share(q, out, dims, sums, share)
    else:
        extra = []
        if "mean_rate" in out.measures:
            extra += [r"实际|每单|承担|多少|得出|该笔|把|费率|直接|等权|平均"]
        q.finish(r"分", *out.terms(*extra))
    keys = tuple(k for k in out.names if k not in shares)
    totals = Layer(
        e,
        project(keys, {**dims, **values}),
        alias="t",
        where=where,
        group=tuple(dims.values()),
        having=having,
        label="按指定粒度计算金额、计数与条件指标",
    )
    if rank:
        ranked = _rank_groups(totals, partition, ordering)
        return ranked.filter_rows(
            "y",
            out.names,
            f"y.tier_no <= {limit}",
            label="分区内按合计和类型编码截取名次",
        ).candidate("先汇总每种类型，筛选合计为正的类型，再分区排名。")
    if shares:
        fractions = totals.with_share("s", SHARES[share], partition, output=share)
        return replace(fractions, columns=project(out.names, fractions.columns)).candidate(
            "分母按同范围内的各渠道合计再求和，金额以小数相除，分母为零时留空。"
        )
    return totals.candidate("在成功交易上分别计算每个指标，条件账号数在各自的子集内去重。")


def build(plan: QueryPlan, cat: Catalog) -> Candidate | None:
    if cat.dialect not in ("mysql", "sqlite") or not plan.has("交易|流水|转账"):
        return
    try:
        q, out = parse(plan.ir.text)
        e = cat.table("trans_no", "account_no", "trans_status", "is_deleted")
        if "listed" in out.names:
            return roles.listed(q, out, e, cat)
        if "present_avg" in out.names:
            return roles.balance_groups(q, out, e, cat)
        require(re.search(r"(?<![未没不非])成功", q.scope))
        if "risk" in out.axes:
            return roles.transfers(q, out, e, cat)
        if "trade_day" in out.axes:
            return roles.active_dates(q, out, e, cat)
        q.active()
        # 仅在用户点明类型时才把“手续费扣除”解释为枚举。
        explicit = q.take(rf"(?:交易|业务)类型(?:是|为|=)({KIND}|手续费扣除|退款)", optional=True)
        kind = explicit[1] if explicit else None
        if not explicit and (named := q.take(KIND, optional=True)):
            kind = named[0]
        require(not kind or "kind" not in out.axes or "event_no" in out.names)
        where = _success(e, kind)
        if "event_no" in out.names:
            if out.measures & AGGREGATES.keys():
                return _rolling(q, out, e, where)
            return _detail_rows(q, out, e, where, explicit_kind=bool(explicit))
        return _summary(q, out, e, where)
    except (ValueError, KeyError):
        return
