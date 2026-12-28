"""按分组、条件指标和账户资格分别限定流水。未完整绑定的问法不提供候选。"""

from __future__ import annotations

import re

from .ledger_steps_scope import ACCT, MAIN, TICKET, TOTAL, UNIT, Request, require
from .relational import Join, Layer, conditional, over
from .step_scope import project
from .transaction_candidates import _accounts, _active, _identifier_type
from .transaction_layers import _count, _sum_if, amount


_SEP = r"(?:和|与|及|、|以及)"
_KEEP = r"(?:只|仅)(?:列出?|返回|保留|显示)有符合条件的?(?:资金)?账户的?(?:组合|分组)"
_DISTINCT = r"(?:不同的?|去重的?)"


def _pair(q, first, second):
    """在输出清单之外核对分组维度，保留提问中的维度顺序。"""
    match = q.take(rf"(?:按|按照|每个?|各)({first}{_SEP}{second}|{second}{_SEP}{first})")
    return bool(re.match(first, match[1]))


def _owner(cat, event, *, peer=False, same_currency=False):
    a = _accounts(cat, event, peer=peer)
    require(a.field("account_no").get("is_nullable") is False)
    keys = {(event["account_no"], a["account_no"])}
    if peer:
        keys.add((event["opposite_account_no"], a["account_no"]))
    if same_currency:
        kind = event.field("currency_code").get("column_type")
        require(kind and kind == a.field("currency_code").get("column_type"))
        keys.add((event["currency_code"], a["currency_code"]))
    cat.check_join_keys(event, a, keys)
    return a


def _status(e, label):
    return f"t.{e['trans_status']} = {e.code('trans_status', label)}"


def _status_mix(q, e, _cat):
    """组合的资格、不同账号和本金各自有独立的行范围。"""
    q.active()
    _pair(q, "支付渠道", UNIT)
    q.take(
        r"(?:仅|只)(?:列出?|保留|返回|统计)有(?:至少一笔)?成功(?:记录|流水|交易)的(?:组合|组|分组)"
    )
    labels = {
        "channel": "(?:支付)?渠道",
        "currency": UNIT,
        "success_accounts": rf"成功(?:交易|流水)(?:涉及|涉及到)?的?{_DISTINCT}{ACCT}(?:数量|数)",
        "other_total": rf"(?:同组)?(?:未成功|非成功)(?:交易|流水)的?{MAIN}{TOTAL}",
    }
    names = q.columns(labels, *labels)
    q.take(r"没有(?:未成功|非成功)(?:交易|流水)(?:就|则|时)?(?:记|填|算|为)[零0]", optional=True)
    require("成功" not in q.scope)
    q.finish(r"行")
    channel, unit = f"t.{e['pay_channel']}", f"t.{e['currency_code']}"
    success = _status(e, "成功")
    other = f"t.{e['trans_status']} <> {e.code('trans_status', '成功')}"
    values = dict(
        channel=channel,
        currency=unit,
        success_accounts=_count(conditional(success, f"t.{e['account_no']}", "NULL")),
        other_total=_sum_if(other, amount(e, "trans_amount")),
    )
    grouped = Layer(
        e,
        {**values, "success_count": _sum_if(success)},
        alias="t",
        where=(_active(e, "t"),),
        group=(channel, unit),
        label="按支付渠道和币种分别统计成功账号与未成功本金",
    )
    return grouped.filter_rows(
        "measured",
        names,
        "success_count > 0",
        label="保留至少一笔成功交易的分组",
    ).candidate("只对成功交易的账号去重，未成功交易留在同组单独累计本金。")


def _people(q, e, cat):
    """本方和对方由转账方向解释，人数必须按各自的用户标识计算。"""
    kind = q.take(r"成功的?(转账支出|转账收入)")[1]
    primary = "付款" if kind == "转账支出" else "收款"
    # 由分组文字确定开户渠道所属的一端，不将支付渠道当作开户渠道。
    channel = r"(收款|付款)(?:方|人)的?开户渠道"
    pair = q.take(rf"按(?:照)?(?:{channel}{_SEP}{UNIT}|{UNIT}{_SEP}{channel})")
    channel_first = pair[1] is not None
    side = pair[1] or pair[2]
    labels = {
        "payer_count": rf"{_DISTINCT}付款(?:方用户|用户|人)(?:数|数量)",
        "recipient_count": rf"{_DISTINCT}收款(?:方用户|用户|人)(?:数|数量)",
        "principal": rf"(?:转账)?{MAIN}{TOTAL}",
    }
    keys = {"origin": rf"(?:{side}(?:方|人))?开户渠道", "currency": UNIT}
    names = q.columns({**keys, **labels}, *labels)
    if not set(names) & keys.keys():
        names = (*(("origin", "currency") if channel_first else ("currency", "origin")), *names)
    require(keys.keys() <= set(names))
    q.take(r"(?:双方|两端|两个)账户(?:均|都)?(?:须|必须|需要)(?:匹配到?|找到|查到)")
    q.active(accounts=True, parties=True)
    a = _owner(cat, e, peer=True)
    joins = []
    for role, alias in (("付款", "p"), ("收款", "r")):
        party = "本方" if role == primary else "对方"
        q.take(rf"{party}(?:资金)?账号(?:找|匹配|对应|关联|查){role}(?:人|方)")
        number = e["account_no" if role == primary else "opposite_account_no"]
        joins.append(Join(a, alias, f"{alias}.{a['account_no']} = t.{number}"))
    q.finish("行")
    origin = ("r." if side == "收款" else "p.") + a["open_channel"]
    unit = "t." + e["currency_code"]
    values = dict(
        origin=origin,
        currency=unit,
        payer_count=_count("p." + a["user_id"]),
        recipient_count=_count("r." + a["user_id"]),
        principal=f"SUM({amount(e, 'trans_amount')})",
    )
    return Layer(
        e,
        project(names, values),
        alias="t",
        joins=tuple(joins),
        where=(
            _active(e, "t"),
            _active(a, "p"),
            _active(a, "r"),
            _status(e, "成功"),
            f"t.{e['trans_type']} = {e.code('trans_type', kind)}",
        ),
        group=(origin, unit),
        label="按转账方向分别匹配两个有效账户",
    ).candidate("付款人和收款人按各自的用户标识去重，本金按流水逐笔累计。")


def _rank(q, e, cat):
    q.active(accounts=True)
    q.take(rf"(?:按|每个?|各个?){ACCT}")
    q.take(r"成功的?(?:交易|流水)")
    q.take(rf"(?:单笔)?{MAIN}(?:最高|最大)")
    q.take(r"并列(?:时)?(?:不舍弃|全保留|都保留|全部保留|全部列出)|保留所有并列")
    q.take(r"(?:交易|流水)币种(?:(?:等于|=)账户币种|[与和]账户币种(?:相同|一致))")
    labels = {
        "account_key": ACCT,
        "owner_id": r"(?:持有人|持有人用户|用户)ID",
        "event_no": TICKET,
        "principal": MAIN,
    }
    names = q.columns(labels, *labels)
    q.finish(r"挑出?|选出?|只在|范围|比较|行")
    a = _owner(cat, e, same_currency=True)
    acct, metric = f"a.{a['account_no']}", amount(e, "trans_amount")
    on = " AND ".join(f"a.{a[k]} = t.{e[k]}" for k in ("account_no", "currency_code"))
    ranked = Layer(
        e,
        dict(
            account_key=acct,
            owner_id="a." + a["user_id"],
            event_no="t." + e["trans_no"],
            principal=metric,
            tier_no=over("DENSE_RANK()", (acct,), (f"{metric} DESC",)),
        ),
        alias="t",
        joins=(Join(a, "a", on),),
        where=(_active(a, "a"), _active(e, "t"), _status(e, "成功"), f"{metric} IS NOT NULL"),
        label="仅匹配账户币种相同的成功交易",
    )
    return ranked.filter_rows(
        "ranked",
        names,
        "tier_no = 1",
        label="保留每个账号的并列最高流水",
    ).candidate("先核对币种和账户资格，在账号内仅按本金降序排名。")


def _listed_activity(q, e, cat):
    q.active(accounts=True, listing=True)
    q.take(r"(?:持有人|户主)(?:在|命中|列入)用户类?黑名单(?:上|中)?")
    q.take(r"(?:至少)?有(?:一笔)?(?:流水|交易)的?(?:资金)?账户")
    q.take(rf"按{ACCT}")
    q.take(r"(?:渠道数|支付渠道数)(?:不限(?:交易)?状态|(?:交易)?状态不限|不分(?:交易)?状态)")
    q.take(r"没有失败(?:交易|流水)?(?:就|则|时)?(?:记|填|为)[零0]", optional=True)
    measures = {
        "channels": rf"{_DISTINCT}支付渠道(?:数|数量)",
        "failures": r"(?:交易失败|失败交易|失败流水|失败)笔数",
    }
    if len(q.items) == 2 and q.items[1] in ("这两项", "这两列", "上述两项"):
        description = q.take(r"统计([^,。;!?]+)")[1]
        q.items = (q.items[0], *re.split(_SEP, description))
    names = q.columns({"account_key": ACCT, **measures}, "account_key", *measures)
    require("成功" not in q.scope)
    q.finish("行")
    a = _owner(cat, e)
    b = cat.table("target_id", "target_type", "is_deleted")
    cat.check_join_keys(a, b, {(a["user_id"], b["target_id"])})
    require(_identifier_type(a.field("user_id")) == _identifier_type(b.field("target_id")))
    # 名单只决定存在性，多条名单记录不应复制账户或交易。
    members = Layer(
        b,
        dict(person=f"b.{b['target_id']}"),
        alias="b",
        where=(_active(b, "b"), f"b.{b['target_type']} = {b.code('target_type', '用户')}"),
    )
    key = f"a.{a['account_no']}"
    source = f"t.{e['account_no']}"
    activity = Layer(
        e,
        dict(
            acct=source,
            channels=_count("t." + e["pay_channel"]),
            failures=_sum_if(_status(e, "失败")),
        ),
        alias="t",
        where=(_active(e, "t"),),
        group=(source,),
        label="在所有未删除流水上按账号统计不同渠道和失败笔数",
    )
    values = dict(account_key=key, channels="m.channels", failures="m.failures")
    return Layer(
        a,
        project(names, values),
        alias="a",
        joins=(Join(activity, "m", f"m.acct = {key}"),),
        where=(_active(a, "a"), f"a.{a['user_id']} IN ({members.sql()})"),
        label="限定持有人在用户名单且有流水的账户",
    ).candidate("所有状态的流水都参与渠道去重，仅对明确失败状态的交易计数。")


def _without_charge(q, e, cat):
    q.active(accounts=True)
    q.take(
        r"(?:没有|没有过|从未有过?)(?:任何)?(?:一笔)?成功(?:交易|流水)(?:收过|收取过?|有)"
        r"(?:正手续费|手续费(?:为正|大于[零0]))的?(?:资金)?账户"
    )
    q.take(r"(?:完全)?(?:没有|无)(?:流水|交易)的?(?:资金)?账户也(?:包括在内|保留|计入|算)")
    _pair(q, "账户币种", "开户渠道")
    q.take(_KEEP, optional=True)
    labels = {
        "currency": "(?:账户)?币种",
        "origin": "开户渠道",
        "accounts": "(?:资金)?账户(?:数|总数)",
        "available": rf"可用余额{TOTAL}",
    }
    names = q.columns(labels, *labels)
    require("成功" not in q.scope)
    q.finish("列出|找出|行")
    a = _owner(cat, e)
    key = "a." + a["account_no"]
    excluded = Layer(
        e,
        dict(acct="t." + e["account_no"]),
        alias="t",
        distinct=True,
        where=(_active(e, "t"), _status(e, "成功"), f"{amount(e, 'fee_amount')} > 0"),
        label="筛出有成功且手续费为正的账号",
    )
    unit, origin = "a." + a["currency_code"], "a." + a["open_channel"]
    values = dict(
        currency=unit,
        origin=origin,
        accounts="COUNT(*)",
        available=f"SUM({amount(a, 'balance', 'a')})",
    )
    return Layer(
        a,
        project(names, values),
        alias="a",
        joins=(Join(excluded, "x", f"x.acct = {key}", left=True),),
        where=(_active(a, "a"), "x.acct IS NULL"),
        group=(unit, origin),
        label="按账户排除收费账号",
    ).candidate("从未删除账户出发，保留没有流水和没有成功正手续费流水的账户。")


def compile_cohort(plan, cat):
    if plan.ratio or plan.numeric_filters or len(plan.ir.text) > 2000:
        return
    if plan.has("支付渠道") and plan.has("未成功|非成功"):
        operation = _status_mix
    elif all(plan.has(term) for term in ("转账", "付款", "收款", "开户渠道")):
        operation = _people
    elif all(plan.has(term) for term in ("并列", "本金", "账户币种")):
        operation = _rank
    elif all(plan.has(term) for term in ("黑名单", "支付渠道", "失败")):
        operation = _listed_activity
    elif all(plan.has(term) for term in ("手续费", "开户渠道", "可用余额")):
        operation = _without_charge
    else:
        return
    text = re.sub(r",(?=以及|还有)", "", plan.ir.text)
    text = re.sub(r"去掉(?=已删)", "排除", text)
    if operation is _people:
        text = re.sub(r"(交易|流水)([与和及、])双方账户", r"\1\2账户", text)
        text = re.sub(r"不能(?=已删)", "排除", text)
    if operation is _listed_activity:
        nouns = r"(?:黑名单|账户|交易|流水)"

        def participants(m):
            roles = set(re.split(_SEP, m[0].replace("交易", "流水")))
            return "三表" if roles == {"黑名单", "账户", "流水"} else m[0]

        text = re.sub(rf"{nouns}{_SEP}{nouns}{_SEP}{nouns}", participants, text)
    try:
        q = Request.parse(text)
        e = cat.table("trans_no", "trans_status", "account_no", "is_deleted")
        return operation(q, e, cat)
    except (KeyError, ValueError):
        return None
