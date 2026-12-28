"""按结果主体构造账户、两端角色和名单关系。每个关联键至多匹配一行。"""

from __future__ import annotations

import re

from .filter_repair import _enum
from .ledger_intent_scope import AGGREGATES, DIMENSIONS, EVER, NEVER, Output
from .ledger_steps import _account_row, _account_source, _fraction, _link, _owner, _success
from .ledger_steps_scope import Request, require
from .relational import Join, Layer, conditional
from .step_scope import project
from .transaction_candidates import _active, _identifier_type
from .transaction_layers import _count, _directions, _rank_groups, _sum_if, amount

_MERGED = r"(?:不分|不限制|不限|忽略)(?:交易|流水)?币种|(?:交易|流水)?币种合并|跨币种"
_OWNER = r"本方(?:资金)?账号(?:都)?能?(?:匹配到?|找到|查到|关联到?)(?:资金)?账户(?:才计入)?"
_PERSON = r"(?:账户)?(?:持有人)?用户ID"


def balance_groups(q: Request, out: Output, e, cat):
    """账户是统计单位。左连相应的账号集合，无流水和无成功流水属于同一侧。"""
    fields = {"origin": "open_channel", "owner_unit": "currency_code", "risk": "risk_level"}
    required = ("present_avg", "absent_avg")
    out.check(fields, required, *required)
    require(out.axes and q.has("可用余额") and not q.has("[付收]款"))
    for key in out.axes:
        require(re.search("风险等级" if key == "risk" else DIMENSIONS[key], q.scope))
    q.active(accounts=True)
    q.take(_MERGED)
    q.take(r"本方(?:资金)?账号(?:判断|核对|匹配|关联)")
    q.take(rf"(?:从没|没有|无)(?:交易|流水)的?(?:归入|归到|算作|计入){NEVER}(?:一组|组)?")
    q.take(r"(?:某组|每组|该组)?(?:没有账户|无账户|为空)(?:时|就)?(?:留|返回|填)NULL")
    q.take(rf"(?:{EVER}[和与、]{NEVER}|{NEVER}[和与、]{EVER})")
    q.finish(
        r"(?:资金)?账[户号](?:的余额)?(?:只算|只计)一次",
        *(DIMENSIONS[k] for k in out.axes),
        r"对比|比较|(?:资金)?账户|目前|当前|平均可用余额",
    )
    a = _account_source(cat, e)
    group = {k: f"a.{a[fields[k]]}" for k in out.axes}
    balance = amount(a, "balance", "a")
    successful = Layer(
        e,
        {"subject": f"t.{e['account_no']}"},
        alias="t",
        distinct=True,
        where=_success(e),
        label="成功流水按本方账号去重，不区分交易币种",
    )
    values = dict(group)
    for name, test in zip(required, ("IS NOT NULL", "IS NULL")):
        qualified = conditional(f"s.subject {test}", balance, "NULL")
        values[name] = f"AVG({qualified})"
    return Layer(
        _account_row(a, "balance", *(fields[k] for k in out.axes)),
        project(out.names, values),
        alias="a",
        joins=(Join(successful, "s", f"s.subject = a.{a['account_no']}", left=True),),
        group=tuple(group.values()),
        label="每个账户的余额只进入一侧，空组保留空值",
    ).candidate("从未删除账户出发，按是否有成功流水分别计算账户平均余额。")


def _transfer_scope(q):
    """声明中的方向、收付角色、本对方三者必须一致。"""
    require(_directions(q.scope) and not q.has("同一?币种"))
    q.scope = re.sub(
        r"(?:流水|交易)[和与、]双方账户(?:中|里)?的?已删除?(?:项|记录)?(?:都|均)?(?:排除|剔除|不计)",
        "三处均排除已删",
        q.scope,
    )
    q.active(accounts=True, parties=True)
    q.take(r"(?:只保留)?(?:双方|两端)(?:账户)?(?:都|均)能?(?:查到|找到|匹配到?)(?:资金账户)?")
    q.take(r"转账(?:支出[和与、]转账收入|收入[和与、]转账支出)")
    party = r"([付收]款)(?:人|方)?"
    endpoint = r"(?:本方|对方)(?:资金)?(?:账号|账户)?"
    verb = r"(?:是|为|当|作为|对应|取|按|用)"
    roles = set()
    for direction in ("支出", "收入"):
        claim = q.take(
            rf"(?:转账)?{direction}(?:时|中|的)?(?:{endpoint}{verb}{party}|{party}{verb}{endpoint})"
        )
        roles.add(claim[1] or claim[2])
    other = q.take(rf"另一(?:端|方){verb}{party}", optional=True)
    if other:
        require(len(roles) == 1 and other[1] not in roles)


def transfers(q: Request, out: Output, e, cat):
    counts = {
        f"{role}_{noun}": (alias, field)
        for role, alias in (("payer", "p"), ("recipient", "r"))
        for noun, field in (("users", "user_id"), ("accounts", "account_no"))
    }
    out.check(
        ("risk", "unit_key", "method"), counts.keys() | AGGREGATES.keys() | {"event_count"}, "risk"
    )
    require(out.measures & counts.keys())
    _transfer_scope(q)
    risk_role = q.take(r"([付收]款)(?:方|账户)的?风险等级")[1]
    risk_label = out.label(q, "risk")
    require("款" not in risk_label or risk_label.startswith(risk_role))
    dims = out.flow_axes(q, e, extra=("risk",))
    terms = []
    for name, (alias, _) in counts.items():
        if name in out.measures and name.endswith("_users"):
            terms.append(r"多少位?" + ("收款人" if alias == "r" else "付款人"))
    q.finish(
        r"转账业务|都看|风险等级",
        risk_role + ("账户把钱转给过?" if risk_role == "付款" else "账户收到"),
        *out.terms(*terms),
    )
    a = _account_source(cat, e, peer=True)
    kind = f"t.{e['trans_type']}"
    debit, credit = (e.code("trans_type", name) for name in ("转账支出", "转账收入"))
    require(debit != credit)
    own, peer = (f"t.{e[k]}" for k in ("account_no", "opposite_account_no"))
    joins = []
    for role, alias, left, right in (("付款", "p", own, peer), ("收款", "r", peer, own)):
        attrs = ["user_id"] if (alias, "user_id") in [counts.get(k) for k in out.names] else []
        if role == risk_role:
            dims["risk"] = f"{alias}.{a['risk_level']}"
            attrs.append("risk_level")
        account = conditional(f"{kind} = {debit}", left, right)
        joins.append(Join(_account_row(a, *attrs), alias, f"{alias}.{a['account_no']} = {account}"))
    values = {**dims, "event_count": "COUNT(*)"}
    for name in out.measures:
        if name in counts:
            alias, key = counts[name]
            values[name] = _count(f"{alias}.{a[key]}")
        elif name in AGGREGATES:
            op, key = AGGREGATES[name]
            values[name] = f"{op}({amount(e, key)})"
    return Layer(
        e,
        project(out.names, values),
        alias="t",
        joins=tuple(joins),
        where=(*_success(e), f"{kind} IN ({debit}, {credit})"),
        group=tuple(dims.values()),
        label="按收支方向核对两端账户，按指定一方的风险等级分组",
    ).candidate("付款与收款角色随转账方向切换，用户按持有人去重，交易金额取自流水。")


def _membership(q, e, a, cat):
    """两种对象各自按所给编码去重。并集命中标记只产生一次。"""
    b = cat.table("target_id", "target_type", "is_deleted", "expire_time")
    _link(cat, b, a, (("target_id", "user_id"), ("target_id", "account_no")))
    _link(cat, b, e, (("target_id", "account_no"),))
    subject = rf"({_PERSON}|本方(?:资金)?账号)"
    hit = rf"{subject}(?:命中|匹配)(?:对象)?类型(?:为|=)?([0-9]+)的?(?:黑?名单)?对象ID"
    match = q.take(rf"{hit},?(?:或|或者){hit}")
    joins = {}
    for label, code in (match.group(1, 2), match.group(3, 4)):
        user = bool(re.fullmatch(_PERSON, label, re.I))
        key, alias = ("user_id", "u") if user else ("account_no", "b")
        labels = ("用户", "用户ID") if user else ("资金账号", "账户", "账号", "银行卡", "银行卡号")
        role = next((s for s in labels if _enum(b.field("target_type"), s) == code), None)
        require(alias not in joins and role)
        code = b.code("target_type", role)
        require(_identifier_type(a.field(key)) == _identifier_type(b.field("target_id")))
        members = Layer(
            b,
            {"subject": f"m.{b['target_id']}"},
            alias="m",
            distinct=True,
            where=(_active(b, "m"), f"m.{b['target_type']} = {code}"),
            label=f"按{role}对象类型去重名单标识",
        )
        joins[alias] = Join(members, alias, f"{alias}.subject = a.{a[key]}", left=True)
    return tuple(joins.values())


def listed(q: Request, out: Output, e, cat):
    out.check(("method", "unit_key", "kind"), ("event_count", "listed", "listed_share"), "listed")
    require(out.axes and not q.has("成功|失败"))
    q.scope = re.sub(
        r"(?:流水|交易)[、和与]账户[、和与](?:黑)?名单(?=(?:都|均)?(?:未删|排除|剔除))",
        "三表",
        q.scope,
    )
    q.active(accounts=True, listing=True)
    q.take(r"(?:所有|全部)(?:交易)?状态都算|不限(?:交易)?状态")
    q.take(_OWNER)
    q.take(r"(?:不限|不看|忽略)(?:名单)?到期(?:时间)?")
    if "后者" in q.text:
        require(
            "event_count" in out.names
            and out.names.index("event_count")
            < out.names.index("listed")
            < out.names.index("listed_share")
        )
    if "后两项" in q.text:
        require(set(out.names[-2:]) == {"listed", "listed_share"})
    a = _account_source(cat, e)
    joins = (_owner(e, a, "user_id", same=False), *_membership(q, e, a, cat))
    dims = out.flow_axes(q, e)
    q.finish(
        r"黑名单|涉及|占|多少笔|只统计|都算|(?:两边|双方)?同时命中也只算一笔",
        r"(?:没有|无)命中的?(?:后两项)?(?:填|补|记)[0零]",
        *out.terms(),
    )
    hits = _sum_if("u.subject IS NOT NULL OR b.subject IS NOT NULL")
    total = "COUNT(*)"
    values = dict(dims, listed=hits, event_count=total, listed_share=_fraction(hits, total))
    return Layer(
        e,
        project(out.names, values),
        alias="t",
        joins=joins,
        where=(_active(e, "t"),),
        group=tuple(dims.values()),
        label="保留匹配到账户的全量流水，两类名单按或关系计数",
    ).candidate("先查本方账户，再分别左连已去重的名单。多次命中按一笔计算，未命中也计入分母。")


def active_dates(q: Request, out: Output, e, cat):
    out.check(
        ("origin", "trade_day", "unit_key"), ("acct_count", "event_count"), "origin", "trade_day"
    )
    created = e.field("create_time")
    require(
        not created.get("is_nullable")
        and re.match(
            r"(?:date|datetime|timestamp|text|(?:var)?char)\b",
            created.get("column_type") or "",
            re.I,
        )
    )
    q.active(accounts=True)
    q.take(_OWNER)
    q.take(r"(?:日期取)?(?:交易|流水)创建(?:时间)?的?自然日")
    if "unit_key" not in out.axes:
        q.take(_MERGED)
    q.take(r"当天(?:有成功交易的?)?(?:不同|去重)(?:资金|本方)?账号数")
    first = q.take(r"账号(?:数)?(多|少)的?优先")
    second = q.take(
        r"账号数(?:相同|一样|并列)(?:再)?(?:比|看)(?:成功)?(?:交易)?笔数(?:取)?(多|少)?的?"
    )
    tie = q.take(r"(?:仍|再)(?:相同|一样|并列)(?:取|选)(?:较|最)(早|晚)的?(?:一天|日期)")
    require(re.search("开户渠道", q.scope))
    require(second[1] or first[1] == "多")
    if q.has("最活跃"):
        require(first[1] == "多" and second[1] != "少")
    q.finish(r"哪天|最活跃|有成功交易|开户渠道|渠道|才计入", *out.terms())
    a = _account_source(cat, e)
    dims = out.flow_axes(q, e, extra=("origin", "trade_day"))
    dims["origin"] = f"a.{a['open_channel']}"
    day = f"SUBSTR(t.{e['create_time']}, 1, 10)"
    daily = Layer(
        e,
        dict(
            dims, trade_day=day, acct_count=_count(f"t.{e['account_no']}"), event_count="COUNT(*)"
        ),
        alias="t",
        joins=(_owner(e, a, "open_channel", same=False),),
        where=_success(e),
        group=(*dims.values(), day),
        label="按开户渠道和流水创建日聚合，分别统计去重账号与交易笔数",
    )
    ranked = _rank_groups(
        daily,
        dims,
        (
            ("acct_count", first[1] == "多"),
            ("event_count", second[1] != "少"),
            ("trade_day", tie[1] == "晚"),
        ),
    )
    return ranked.filter_rows(
        "y",
        out.names,
        "y.tier_no = 1",
        label="每个分区选出符合决胜顺序的一天",
    ).candidate("日统计先按账号数和笔数排名，最后以日期决定先后。")
