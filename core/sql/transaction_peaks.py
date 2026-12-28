"""从流水明细选择组内并列最高的记录，或按用户和开户自然日计数。"""

from __future__ import annotations

import re

from ..chain.transaction_intent import transaction_check
from .relational import Join, Layer, over
from .transaction_layers import _FIELDS, _lists, _outputs, _project, amount


_CURRENCIES = {"人民币": "CNY", "美元": "USD", "港币": "HKD", "欧元": "EUR", "日元": "JPY"}
_CURRENCY = re.compile(
    r"(人民币|美元|港币|欧元|日元)(?:\(([A-Z]{3})\))?|\b(CNY|USD|HKD|EUR|JPY)\b",
    re.ASCII | re.I,
)
_COMMON = (
    r"[,.。;!?、\s]|请|找出?|查询?|统计|哪些|只(?:看|取|算|统计)|仅(?:看|算|统计)|"
    r"交易|流水|记录|明细|全部|所有|都|均|和|与|及|的|在|中|里|下|有|按|分别"
)
_STATUS = (
    r"(?:忽略|不看|不论|不分|不考虑)(?:时分秒[及与和、])?(?:交易|流水)?状态|"
    r"(?:交易|流水)?状态不限|(?:全部|所有)状态"
)


def _body(text):
    """范围与输出分开判断，避免把结果列误作分组要求。"""
    outputs = _lists(text)
    if len(outputs) != 1:
        raise ValueError("需要明确的结果列")
    output = outputs[0]
    body = text[:output.start()] + text[output.end():]
    # 必须在抽取币种、度量等词之前绑定否定词，避免将排除条件反转为包含条件。
    return re.sub(
        r"未被?删除?|(?:不算|不计入?|排除|剔除|过滤掉?|去掉|忽略)已被?删除?", "", body,
    )


def _join(e, a):
    return Join(a, "a", f"a.{a['account_no']} = t.{e['account_no']}")


def _opening_day(q, e, active, accounts, undeleted):
    if not q.both or q.flow.status not in ("", "any") or not q.needs(
        "开户(?:日|当天|当日|同日)", "创建(?:时间|日期|日)", _STATUS,
    ):
        return
    body = _body(q.text)
    if not re.search(r"开户(?:当天|当日|同日|日(?!期))", body) or re.search(
        r"按账户(?:分别|分组|统计)|每个?账户", body,
    ):
        return
    remaining = re.sub(
        _STATUS + r"|开户(?:日|当天|当日|同日)|当[日天]|同一天|自然日|创建(?:日期|时间|日)|"
        r"忽略时分秒|日期|相同|比较|一致|"
        r"账户|客户|用户|就|发生过?|产生过?|笔数|" + _COMMON, "", body,
    )
    if remaining:
        return
    cols = _outputs(
        q.text, (), open_day=r"开户(?:日期|日|当天|当日)", owner_id=r"用户(?:ID|编号)",
        event_count=r"(?:当天|当日|同日)?的?(?:交易|流水)(?:笔数|次数|数)",
    )
    if set(cols) != {"open_day", "owner_id", "event_count"}:
        return
    a = accounts()
    for source in (a, e):
        kind = source.field("create_time").get("column_type") or ""
        if not re.fullmatch(r"(?:DATE|DATETIME|TIMESTAMP)(?:\(\d+\))?", kind, re.I):
            return
    day = f"DATE(a.{a['create_time']})"
    owner = f"a.{a['user_id']}"
    return Layer(
        e, _project(cols, dict(open_day=day, owner_id=owner, event_count="COUNT(*)")),
        alias="t", joins=(_join(e, a),),
        where=(active, undeleted(a, "a"), f"{day} = DATE(t.{e['create_time']})"),
        group=(day, owner), label="按资金账号匹配，比较账户和交易的创建日期",
    ).candidate("同一用户在同一天开立的多个账户合并统计，保留所有状态的当日交易。")


_DIMS = {"method": "支付渠道", "unit_key": "(?:交易|流水)?币种", "acct_type": "账户类型"}
_LEAD = r"(?:按|每(?:个|种|类)?|各(?:个|种|类)?|分)"
_AXIS = "(?:" + "|".join(_DIMS.values()) + ")"
_GROUPS = re.compile(_LEAD + _AXIS + rf"(?:(?:在|和|与|及|、|下的){_LEAD}?{_AXIS})*")


def _peak(q, e, active, accounts, undeleted):
    if q.flow.status != "成功" or not q.window("rank", "all"):
        return
    body = _body(q.text)
    grouping = re.sub(r"(?:交易|流水)币种为", "", body)
    dimensions = {key for key, label in _DIMS.items() if re.search(label, grouping)}
    groups = _GROUPS.findall(body)
    if not groups or not dimensions or any(
        not re.search(_DIMS[key], "".join(groups)) for key in dimensions
    ):
        return
    # 只接受已覆盖的限定词。不能默默丢掉交易类型、额外时段、渠道值或决胜键。
    fee = "手续费" in body
    measure = "手续费" if fee else "本金"
    if not re.search(measure + r"(?:金额)?(?:最高|最大)", body):
        return
    positive = bool(re.search(r"正手续费|手续费(?:金额)?(?:大于|超过|>)(?:0|零)", body))
    scope = _GROUPS.sub("", body)
    currencies = list(_CURRENCY.finditer(scope))
    if len(currencies) > 1 or (currencies and "unit_key" in dimensions):
        return
    scope = _CURRENCY.sub("", scope)
    scope = re.sub(
        r"手续费(?:金额)?(?:大于|超过|>)(?:0|零)|正手续费|" + measure + r"(?:金额)?|"
        r"并列|单笔|最高|最大|保留|列出|同时|若|时|全部|全|也|各笔|是哪几笔|是哪笔|"
        r"成功|分组|账户|每笔|币种为|" + _COMMON, "", scope,
    )
    if scope:
        return
    # 币种中英文并列会把交易主体挤出短语识别范围。只为删除角色核验去除币种。
    roles = set(transaction_check(_CURRENCY.sub("", q.text)).active_roles)
    needs_owner = "acct_type" in dimensions
    if roles != ({"event", "owner"} if needs_owner else {"event"}):
        return
    labels = {
        "method": "(?:支付)?渠道", "unit_key": "(?:交易|流水)?币种(?:编码|代码)?",
        "acct_type": "账户类型(?:编码|代码)?",
    }
    cols = _outputs(
        q.text, (), **{key: labels[key] for key in dimensions},
        event_no=_FIELDS["event_no"], peak_value=r"(?:单笔|交易)?" + measure + r"(?:金额)?",
    )
    if set(cols) != dimensions | {"event_no", "peak_value"}:
        return
    metric = amount(e, "fee_amount" if fee else "trans_amount")
    where = [active, f"t.{e['trans_status']} = {e.code('trans_status', '成功')}"]
    if positive:
        where.append(f"{metric} > 0")
    elif e.field("fee_amount" if fee else "trans_amount").get("is_nullable") is not False:
        where.append(f"{metric} IS NOT NULL")
    if currencies:
        currency = currencies[0]
        if not (currency.string[currency.end():].startswith(("交易", "流水"))
                or currency.string[:currency.start()].endswith(("交易币种为", "流水币种为"))):
            return
        label, explicit, bare = currency.groups()
        code = _CURRENCIES[label] if label else bare.upper()
        kind = e.field("currency_code").get("column_type") or ""
        if (explicit and explicit.upper() != code) or not re.match(
            r"(?:N?VARCHAR|N?CHAR|TEXT|STRING)\b", kind, re.I
        ):
            return
        where.append(f"t.{e['currency_code']} = '{code}'")
    keys, joins = {}, ()
    if "method" in dimensions:
        keys["method"] = f"t.{e['pay_channel']}"
    if "unit_key" in dimensions:
        keys["unit_key"] = f"t.{e['currency_code']}"
    if needs_owner:
        a = accounts()
        joins = (_join(e, a),)
        where.append(undeleted(a, "a"))
        keys["acct_type"] = f"a.{a['account_type']}"
    values = {**keys, "event_no": f"t.{e['trans_no']}", "peak_value": metric}
    tier = over("DENSE_RANK()", tuple(keys.values()), (f"{metric} DESC",))
    ranked = Layer(
        e, {**_project(cols, values), "tier_no": tier},
        alias="t", joins=joins, where=tuple(where), label="在每组符合条件的流水内按单笔金额降序排名",
    )
    return ranked.filter_rows(
        "ranked", cols, "tier_no = 1", label="在外层保留全部并列第一的流水",
    ).candidate("只按单笔金额排名，交易单号作为结果列，不用于打破并列。")


def compile_detail(q, e, active, accounts, undeleted):
    if q.plan.ratio or q.plan.numeric_filters:
        return
    if q.needs("开户", "笔数|次数"):
        return _opening_day(q, e, active, accounts, undeleted)
    if q.needs("并列", "最高|最大", "单号|流水号"):
        return _peak(q, e, active, accounts, undeleted)
