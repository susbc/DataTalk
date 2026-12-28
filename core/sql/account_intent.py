"""从输出列绑定画像、名单和资金账户的行粒度，再构造聚合、窗口和关联。"""

from __future__ import annotations

from datetime import date
import re

from ..chain.query_plan import QueryPlan
from .account_candidates import _flag
from .account_steps import (
    _ACCOUNT,
    _LIST,
    _NO,
    _NUM,
    _OWNER,
    _SCORE,
    _TICKETS,
    _UNIT,
    _Scope,
    _calendar,
    _check_kind,
    _check_targets,
    _metric,
    _period,
    _require,
    _target,
    _unique,
)
from .candidate_plan import Candidate, Catalog
from .field_candidates import Boundary
from .ledger_steps import _fraction
from .relational import Join, Layer, number, over
from .step_scope import project

_ORDERS = r"(?:订单数|下单量|下单次数)"
_RECENT = rf"(?:最近|近)(?:30|三十)天的?{_ORDERS}"
_COUNT = rf"{_TICKETS}(?:量|数)"
_CHURN = r"流失(?:状态|标记|标志)"
_MONTH = r"(?:每个?月|各月|按月|逐月)"
_TICKET_AVG = rf"(?:人均{_COUNT}|平均{_COUNT})"
_FIRST = r"(?:首位|首个|第一位|第一个)"
_LAST = r"(?:末位|末个|最后一位|最后一个)"
_PK = r"(?:(?:黑)?名单)?(?:记录)?主键(?:id)?"
_EXPIRY = r"(?:到期|解封|过期)时间"
_HIGH = r"(?:最高|最大)"
_LOW = r"(?:最低|最小)"
_EARLIER = r"(?:此前|之前|更早|以往)"
_PRIOR = rf"{_EARLIER}(?:月份?的?)?"
_GAPS = {
    op + "_" + key: (key, label, direction, expr)
    for op, direction, expr in (
        ("increase", rf"{_LAST}减去?{_FIRST}", "last_n-first_n"),
        ("decrease", rf"{_FIRST}减去?{_LAST}", "first_n-last_n"),
    )
    for key, label in (
        ("orders_30d", _RECENT),
        ("support_tickets", _COUNT),
        ("rfm_score", r"RFM评分"),
    )
}
_LABELS = {
    "uid": "用户ID",
    "orders": _RECENT,
    "tickets": _COUNT,
    "per_order": rf"每单(?:对应|平均)?的?{_COUNT}",
    "churn": rf"{_CHURN}|标记",
    "mean_score": r"(?:(?:包含?|包括)[零0]单用户的?)?(?:普通|算术)?(?:平均分|平均(?:RFM)?评分)",
    "weighted": r"(?:按?订单数?)?加权(?:平均分|平均(?:RFM)?评分|均分)",
    "month_key": r"(?:年月|月份)(?:\(YYYY-MM\))?",
    "first_id": rf"{_FIRST}用户ID",
    "last_id": rf"{_LAST}用户ID",
    **{
        name: rf"{direction}的?{label}(?:差值)?" for name, (_, label, direction, _) in _GAPS.items()
    },
    "current_mean": rf"(?:当月|本月)的?{_TICKET_AVG}",
    "prior_high": rf"{_PRIOR}{_HIGH}(?:月均值|{_TICKET_AVG})",
    "prior_low": rf"{_PRIOR}{_LOW}(?:月均值|{_TICKET_AVG})",
    "to_high": r"(?:当月|本月)(?:均值)?减去?(?:该|历史)?高点的?差(?:值|额)?",
    "to_low": r"(?:当月|本月)(?:均值)?减去?(?:该|历史)?低点的?差(?:值|额)?",
    "record_id": _PK,
    "kind": "对象类型(?:编码|码)?",
    "target": "对象ID",
    "expiry": _EXPIRY,
    "scene": "(?:限制)?场景",
    "n_accounts": rf"(?:(?:查到|匹配|符合条件|涉及)的?)?{_ACCOUNT}(?:数|数量)",
    **{
        op + "_risk": rf"(?:(?:这批|这些|匹配的?)?{_ACCOUNT}的?)?{pat}风险等级(?:编码)?"
        for op, pat in (("max", _HIGH), ("min", _LOW))
    },
    "acc": rf"(?:本户|入选的?|优先复查的?)?{_NO}",
    "unit": _UNIT,
    "total": rf"(?:(?:这些|这批|匹配的?){_ACCOUNT}的?)?可用余额(?:总和|合计|之和)",
    "author": "录入人",
    "amount": "(?:它的|对应的?)?可用余额",
}


def _ordered(q, value, tie, field, key, *, temporal=False):
    sizes = "升序|降序|从小到大|从大到小"
    directions = "从早到晚|从晚到早" if temporal else "从高到低|从低到高"
    primary = q.take(rf"{value}({sizes}|{directions})", optional=True)
    if not primary:
        return ()
    secondary = q.take(rf"{tie}({sizes})")
    _require(primary.start() < secondary.start())
    desc = ("降序", "从大到小", "从晚到早", "从高到低")
    return tuple(
        k + (" DESC" if m[1] in desc else "") for k, m in ((field, primary), (key, secondary))
    )


def _profile(cat, *measures):
    u = cat.table("user_id", *measures)
    _unique(u, "user_id")
    for key in measures:
        _require(not u.field(key).get("is_nullable"))
    return u


def _frequency(q, names, cat):
    q.take(rf"{_RECENT}(?:必须|要|须)?(?:大于[0零]|为正数?|>[0零])")
    bound = q.take(
        rf"{_COUNT}(?:要|须)?(达到|至少是?|不低于|超过|大于)(?:{_RECENT}|{_ORDERS})的?{_NUM}倍(或更多|以上)?"
    )
    strict = bound[1] in ("超过", "大于")
    _require(not strict or not bound[3])
    u = _profile(cat, "orders_30d", "support_tickets")
    orders, tickets = _metric(u, "orders_30d"), _metric(u, "support_tickets")
    sort = _ordered(
        q,
        _COUNT,
        rf"(?:{_TICKETS}(?:数)?(?:一样多|相同)|同量|并列)(?:时|就)?按?用户ID",
        tickets,
        u["user_id"],
    )
    if q.take(r"最后一项用小数", optional=True):
        _require(names[-1] == "per_order")
    q.finish(r"客服|找|近期下过单|工单又?(?:特别|比较)多|用户|小数表示")
    values = dict(
        uid=u["user_id"], orders=orders, tickets=tickets, per_order=_fraction(tickets, orders)
    )
    test = f"{tickets}{'>' if strict else '>='}{number(bound[2])}*{orders}"
    return Layer(
        u,
        project(names, values),
        where=(orders + ">0", test),
        order=sort,
        label="逐人检查正订单数和工单倍数，计算每单工单量",
    )


def _weighted(q, names, cat):
    q.take(r"RFM(?:评分|分数|得分)")
    q.take(_CHURN)
    q.take(rf"(?:用户)?{_RECENT}(?:作为权重|为权重|加权)")
    if q.take(r"(?:跟|与|和)(?:普通|算术)平均分相?差(?:多远|多少)", optional=True):
        _require("mean_score" in names)
    q.take(r"分母(?:为|等于)[零0](?:时|就)?(?:留空|为NULL|返回NULL)", optional=True)
    if re.search(r"乘|除|加总", q.text):
        product = q.take(rf"{_SCORE}乘以{_ORDERS}")
        denominator = q.take(r"(?:加总|求和)后除以(?:组内)?订单总(?:量|数)")
        _require(product.start() < denominator.start())
    q.finish(r"用户画像|画像|如果|分组|加权时|每个人|每人")
    u = _profile(cat, "rfm_score", "orders_30d", "is_churned")
    key, score, weight = _flag(u, "is_churned"), _metric(u, "rfm_score"), _metric(u, "orders_30d")
    values = dict(
        churn=key,
        mean_score=f"AVG({score})",
        weighted=_fraction(f"SUM({score}*{weight})", f"SUM({weight})"),
    )
    return Layer(
        u,
        project(names, values),
        group=(key,),
        label="按流失标记保留全部用户，以订单总量作权重分母，为零时返回空值",
    )


def _period_ends(q, names, cat):
    (gap,) = _GAPS.keys() & set(names)
    metric, label, _, expression = _GAPS[gap]
    q.take(r"事件日期")
    tie = q.take(r"(?:同一天|同日|日期相同)(?:时)?用户ID(小的在前|大的在前|升序|降序)")
    q.finish(
        _MONTH,
        r"最早和最晚|首尾|进|用户画像|画像|用户",
        label,
        r"差多少",
        r"只有一个人的月份也列|单人月份也保留|差值(?:写|为|记)[0零]",
    )
    u = _profile(cat, "event_date", metric)
    key = _period(_calendar(u, "event_date"), 7)
    day = _period(u["event_date"], 10)
    asc = tie[1] in ("小的在前", "升序")
    value = _metric(u, metric)
    values = {"month_key": key}
    for side, first in (("first", True), ("last", False)):
        sort = (day + ("" if first else " DESC"), u["user_id"] + ("" if asc == first else " DESC"))
        for suffix, field in (("_id", u["user_id"]), ("_n", value)):
            values[side + suffix] = over(f"FIRST_VALUE({field})", (key,), sort)
    ends = Layer(
        u, values, distinct=True, label="按事件日和用户ID正反取首行，每月保留同一对首尾用户"
    )
    result = {
        "month_key": "month_key",
        "first_id": "first_id",
        "last_id": "last_id",
        gap: expression,
    }
    return Layer(
        ends, project(names, result), alias="m", label="按输出要求的方向计算两位用户的指标差"
    )


def _prior(q, names, cat):
    high = "prior_high" in names
    _require(("prior_low" in names) != high)
    _require({"to_high", "to_low"} & set(names) == ({"to_high"} if high else {"to_low"}))
    point, op, fn = ("高点", _HIGH, "MAX") if high else ("低点", _LOW, "MIN")
    q.take(rf"取同一?{_CHURN}下{_PRIOR}的?{_TICKET_AVG}{op}值?", optional=True)
    q.take(_CHURN + r"(?:分别看|分组)?")
    q.take(r"事件日期(?:确定月份)?")
    q.take(r"(?:每组)?首月(?:只当基准,?)?(?:不输出|不列|跳过)|排除(?:每组)?首月")
    q.finish(_MONTH, r"用户画像|画像", _TICKET_AVG, _EARLIER, r"历史", point, "差多少")
    u = _profile(cat, "event_date", "support_tickets", "is_churned")
    flag, month = _flag(u, "is_churned"), _period(_calendar(u, "event_date"), 7)
    monthly = Layer(
        u,
        dict(month_key=month, churn=flag, current_mean=f"AVG({_metric(u, 'support_tickets')})"),
        group=(flag, month),
        label="按流失标记和事件月份求人均工单量",
    )
    prior = over(
        f"{fn}(current_mean)",
        ("churn",),
        ("month_key",),
        "ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING",
    )
    history = Layer(
        monthly,
        {**{k: k for k in monthly.columns}, "prior_mean": prior},
        alias="m",
        label="对同组更早的月份求极值，窗口不含当月",
    )
    values = {
        **{k: k for k in monthly.columns},
        "prior_high" if high else "prior_low": "prior_mean",
        "to_high" if high else "to_low": "current_mean-prior_mean",
    }
    return Layer(
        history,
        project(names, values),
        alias="h",
        where=("prior_mean IS NOT NULL",),
        label="保留有历史基准的月份并计算有符号差",
    )


def _expiring(q, names, cat):
    q.active(listing=True)
    day = r"([1-9][0-9]{3})(?:年|-)([0-9]{1,2})(?:月|-)([0-9]{1,2})(?:日|号)?"
    span = q.take(rf"{day}(?:至|到){day}(?:之间|期间)?(?:到期|解封|过期)")
    start, end = date(*map(int, span.groups()[:3])), date(*map(int, span.groups()[3:]))
    _require(start <= end)
    q.take(r"两天都算|含首尾(?:两天)?|含两端|首尾都含")
    b = cat.table("id", "target_type", "target_id", "expire_time", "block_scene", "is_deleted")
    _unique(b, "id")
    expiry = _calendar(b, "expire_time", nullable=True)
    sort = _ordered(
        q,
        _EXPIRY,
        rf"(?:同一时刻|时间相同|同时到期)(?:时)?按?{_PK}",
        expiry,
        b["id"],
        temporal=True,
    )
    q.finish(_LIST, r"条目|记录|会|提前|安排|年末|元旦|解封复查")
    values = dict(
        record_id=b["id"],
        kind=b["target_type"],
        target=b["target_id"],
        expiry=expiry,
        scene=b["block_scene"],
    )
    return Layer(
        b,
        project(names, values),
        where=(
            f"{_flag(b, 'is_deleted')}=0",
            f"{expiry}>='{start.isoformat()}'",
            f"{expiry}<'{Boundary('expire_time', end).stop}'",
        ),
        order=sort,
        label="按到期时间筛选未删条目，含首尾全天",
    )


def _peers(q, names, cat):
    q.active()
    q.take(rf"同一?{_UNIT}{_ACCOUNT}")
    direction = q.take(r"(?:两个条件|两项)(?:都|均)(?:要)?严格(超过|高于|大于|小于|低于)本户")
    higher = direction[1] not in ("小于", "低于")
    sign = ">" if higher else "<"
    q.take(r"风险(?:等级(?:编码)?)?更" + ("高" if higher else "低"))
    q.take(r"可用余额也?更" + ("(?:多|高)" if higher else "(?:少|低)"))
    empty = q.take(r"(?:找不到|无匹配|没匹配)(?:时)?(后两项|数量和总和)(?:都|均)(?:给|填|记)[0零]")
    _require(empty[1] != "后两项" or set(names[-2:]) == {"n_accounts", "total"})
    q.finish(_ACCOUNT, r"多少|风险按等级编码比较")
    a = cat.table("account_no", "currency_code", "is_deleted", "balance", "risk_level")
    _unique(a, "account_no")
    acct, currency = a["account_no"], a["currency_code"]
    risk, balance, deleted = _metric(a, "risk_level"), _metric(a, "balance"), _flag(a, "is_deleted")
    conditions = [
        f"p.{currency}=a.{currency}",
        f"p.{deleted}=0",
        f"p.{risk}{sign}a.{risk}",
        f"p.{balance}{sign}a.{balance}",
    ]
    # 先确定本户与对端账号这一对的粒度。无匹配行的对端余额为 NULL，不参与计数。
    pairs = Layer(
        a,
        dict(acc=f"a.{acct}", unit=f"a.{currency}", peer_balance=f"MAX(p.{balance})"),
        alias="a",
        joins=(Join(a, "p", " AND ".join(conditions), left=True),),
        where=(f"a.{deleted}=0",),
        group=(f"a.{acct}", f"a.{currency}", f"p.{acct}"),
        label="按两端账号配对，严格比较同币种账户的余额和风险，保留未匹配的本户",
    )
    values = dict(
        acc="acc",
        unit="unit",
        n_accounts="COUNT(peer_balance)",
        total="COALESCE(SUM(peer_balance),0)",
    )
    return Layer(
        pairs,
        project(names, values),
        alias="x",
        group=("acc", "unit"),
        label="逐户汇总每个对端的余额，没有对端时两项为零",
    )


def _lookup(q, names, cat):
    user_kind = re.search(r"用户类|用户黑名单", q.text)
    q.active(both=True)
    q.expiry()
    code, _ = _target(q, _OWNER, lookup=True)
    by_author = "author" in names
    keys = ("user_id", "account_no") if by_author else ("user_id",)
    fields = ("currency_code", "balance") if by_author else ("risk_level",)
    a = cat.table("account_no", "user_id", "is_deleted", *fields)
    b = cat.table(
        "target_id", "target_type", "is_deleted", "create_operator" if by_author else "id"
    )
    _check_targets(cat, a, b, keys)
    if user_kind:
        _check_kind(b, code, "用户")
    _unique(a, "account_no")
    target, kind = f"b.{b['target_id']}", f"b.{b['target_type']}"
    active = f"b.{_flag(b, 'is_deleted')}=0"
    if by_author:
        return _review(q, names, a, b, code, target, kind, active)
    q.take(r"每条|按名单主键")
    empty = q.take(
        rf"(?:没查到|查不到|无匹配){_ACCOUNT}的?(?:两项|后两项)分别(?:给|填|记)([0零]|NULL)(?:和|、)([0零]|NULL)"
    )
    (risk,) = {"max_risk", "min_risk"} & set(names)
    fn = "MAX" if risk == "max_risk" else "MIN"
    _require(
        names[-2:] == (("n_accounts", risk) if empty[1] in ("0", "零") else (risk, "n_accounts"))
    )
    _require((empty[1] in ("0", "零")) != (empty[2] in ("0", "零")))
    q.finish(_LIST, r"一份|核对表|逐条")
    _unique(b, "id")
    stats = Layer(
        a,
        dict(
            holder=a["user_id"],
            n_accounts="COUNT(*)",
            risk_value=f"{fn}({_metric(a, 'risk_level')})",
        ),
        where=(f"{_flag(a, 'is_deleted')}=0",),
        group=(a["user_id"],),
        label="按持有人汇总未删账户数量和风险等级极值",
    )
    values = {
        "record_id": f"b.{b['id']}",
        "target": target,
        "n_accounts": "COALESCE(a.n_accounts,0)",
        risk: "a.risk_value",
    }
    return Layer(
        b,
        project(names, values),
        alias="b",
        joins=(Join(stats, "a", f"{target}=a.holder", left=True),),
        where=(active, f"{kind}={code}"),
        label="按名单主键保留每条记录，缺失账户数补零，风险留空",
    )


def _review(q, names, a, b, code, target, kind, active):
    account_kind = "账号类" in q.text
    other, _ = _target(q, _NO, lookup=True)
    _require(code != other)
    if account_kind:
        _check_kind(b, other, "账号")
    q.take(rf"同一?录入人名下每个{_NO}只(?:计|算)一次|按录入人和{_NO}去重")
    q.take(rf"每(?:人|个录入人)每种{_UNIT}|按录入人和{_UNIT}分组")
    first = q.take(r"(?:取|选)?可用余额(最高|最低|最大|最小)")
    tie = q.take(rf"(?:同额|并列)(?:时)?(?:取|选){_NO}(最小|最大)")
    _require(first.start() < tie.start())
    q.take(rf"(?:没有|未)匹配{_ACCOUNT}的?(?:不用列|不列)|只列匹配的?{_ACCOUNT}")
    q.finish(_LIST, _ACCOUNT, r"风控|要|录入人|分派|复查任务|优先复查")
    link = f"({kind}={code} AND {target}=a.{a['user_id']}) OR ({kind}={other} AND {target}=a.{a['account_no']})"
    matches = Layer(
        b,
        dict(
            author=f"b.{b['create_operator']}",
            unit=f"a.{a['currency_code']}",
            acc=f"a.{a['account_no']}",
            amount=f"a.{_metric(a, 'balance')}",
        ),
        alias="b",
        joins=(Join(a, "a", link),),
        where=(active, f"a.{_flag(a, 'is_deleted')}=0"),
        distinct=True,
        label="按对象类型分别对照持有人和账号，按录入人及账号去重",
    )
    partition = ("author", "unit")
    order = (
        "amount" + (" DESC" if first[1] in ("最高", "最大") else ""),
        "acc" + (" DESC" if tie[1] == "最大" else ""),
    )
    ranked = Layer(
        matches,
        {
            **{k: k for k in matches.columns},
            "n_accounts": over("COUNT(*)", partition),
            "pos": over("ROW_NUMBER()", partition, order),
        },
        alias="m",
        label="在每位录入人的每种币种内计数，按余额和账号编号",
    )
    return ranked.filter_rows("r", names, "pos=1", label="只保留各组首户及其可用余额")


# 输出的主体键和度量共同决定粒度。只在唯一一组依赖可解释全部列时才绑定来源。
_OUTPUTS = (
    (_frequency, {"uid", "per_order"}, {"orders", "tickets"}),
    (_weighted, {"churn", "weighted"}, {"mean_score"}),
    (_period_ends, {"month_key"}, {"first_id", "last_id"} | _GAPS.keys()),
    (
        _prior,
        {"month_key", "churn", "current_mean"},
        {"prior_high", "prior_low", "to_high", "to_low"},
    ),
    (_expiring, {"expiry", "target"}, {"kind", "scene", "record_id"}),
    (_peers, {"acc", "n_accounts", "total"}, {"unit"}),
    (_lookup, {"record_id", "n_accounts"}, {"target", "max_risk", "min_risk"}),
    (_lookup, {"author", "unit", "acc"}, {"n_accounts", "amount"}),
)


def build(plan: QueryPlan, cat: Catalog) -> Candidate | None:
    if cat.dialect not in ("mysql", "sqlite") or len(plan.text) > 2000 or plan.numeric_filters:
        return None
    try:
        q = _Scope(plan.ir.text)
        names = q.columns(_LABELS, required=())
        keys = set(names)
        (compile_rows,) = (
            f for f, required, extras in _OUTPUTS if required <= keys <= required | extras
        )
        rows = compile_rows(q, names, cat)
        return rows.candidate(rows.label + "。")
    except (ValueError, KeyError, OverflowError):
        return None
