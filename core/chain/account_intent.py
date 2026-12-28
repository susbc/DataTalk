"""把账户问题中的主体、组资格和匹配对象分开，供生成结果校验使用。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .query_contract import query_contract
from .semantic_terms import concept_text


@dataclass(frozen=True, slots=True)
class GroupRequirement:
    """在整个组上判断一种枚举值是否出现，值来自标签或明确给出的编码。"""

    field: str
    present: bool
    label: str = ""
    code: str = ""


@dataclass(frozen=True, slots=True)
class AccountIntent:
    single_row_difference: bool = False
    cumulative_day: bool = False
    require_active: bool = False
    qualifications: tuple[GroupRequirement, ...] = ()
    peer_type: str = ""
    shared_dimensions: tuple[str, ...] = ()
    preserve_missing: bool = False
    match_either_role: bool = False
    second_role_code: str = ""
    exclude_owner: bool = False
    currency: str = ""
    minimum_exclusive: str = ""


_TYPE = r"(个人|企业|子)(?:资金)?账户"
_ABSENCE = r"从(?:来)?没(?:有)?|从未|没有|不曾|未曾|未|没|不存在|不含|不包含|无"
_ACTION = r"开(?:立|设|办|通)?|办(?:理)?|出现|包含|存在|有|设立|提供"
_IGNORED = r"已有(?:的)?sql|\b(?:with|select)\b|跨库|权限|租户|无需|不必|不要求|并非|不需要"
_SHARED = {"风险等级": "风险等级|风控等级", "币种": "币种|货币", "开户渠道": "开户渠道"}
_CURRENCIES = r"人民币|美元|欧元|港币|日元|英镑|cny|usd|eur|hkd|jpy|gbp"


def _qualifications(text: str) -> tuple[GroupRequirement, ...]:
    if re.search(
        r"或者?|仅统计|仅计算|仅算|只算|不计入总数|只统计其中|只算其中|不包括其他|至多|最多|及以上|及以下",
        text,
    ):
        return ()
    if re.search(r"黑名单|限制场景", text):
        level = r"(?:风险|风控)等级(?:编码|代码)?(?:是|为|等于|=)?(\d{1,6})(?![.\d])"
        forbidden = re.findall(
            rf"(?:{_ABSENCE})(?:出现|发生|遇到|包含|含有|存在|有)?过?(?:任何|一条)?{level}", text
        ) + re.findall(
            level + r"(?:的)?(?:记录)?(?:一条)?(?:也|都|从)?(?:没有|没出现过|未出现过|不存在)", text
        )
        if len(forbidden) == 1 and re.search(r"场景|录入人|分组|每组|各组", text):
            return (GroupRequirement("风险等级", False, code=forbidden[0]),)
    if not re.search(r"组|按|每个|各|为单位|分币种", text) or not re.search(
        r"全部|总计|总数|总量|一共|合计|所有|总共|总户数", text
    ):
        return ()
    # “没开过”是一个否定条件，不能再把它的后半段当成“开过”。
    pattern = re.compile(
        rf"(?:(?P<neg>{_ABSENCE})(?:{_ACTION})?|(?:{_ACTION}))过?(?:了|的|至少一个)?{_TYPE}"
    )
    matches = [(not m["neg"], m[2] + "账户") for m in pattern.finditer(text)]
    if len(matches) != 2 or len({v for _, v in matches}) != 2 or all(p for p, _ in matches):
        return ()
    return tuple(GroupRequirement("账户类型", p, label=v) for p, v in sorted(matches, reverse=True))


def _peers(text: str) -> tuple[str, tuple[str, ...]]:
    if re.search(
        r"不相同|不一致|不同|相异|仅匹配|只保留匹配|不保留|排除未匹配|不(?:要|用)?补|非个人和", text
    ):
        return "", ()
    subjects = sorted(set(re.findall("非" + _TYPE, text)))
    if len(subjects) != 1 or not re.search(r"相同|一致|一样|同一", text):
        return "", ()
    candidates = set(re.findall(_TYPE, re.sub("非" + _TYPE, "", text)))
    if candidates != {subjects[0]} or not re.search(r"数[量目]?|多少|几[个户]", text):
        return "", ()
    if not re.search(
        r"(?:[没无未]|找不到|缺少)[^。;]{0,20}(?:0|零|仍|也要|照常|保留|列入|展示|显示|列出)", text
    ):
        return "", ()
    # 输出列不一定都参与匹配，只读取明确要求相同的维度。
    clauses = re.split(r"[。;,]", text)
    criteria = [s for s in clauses if re.search(r"相同|一致|一样|同一", s)]
    dims = tuple(
        name for name, pattern in _SHARED.items() if any(re.search(pattern, s) for s in criteria)
    )
    if not dims or re.search(r"或者?|账号相同|持有人相同|同一(?:用户|持有人)|同一人", text):
        return "", ()
    return subjects[0] + "账户", dims


def account_intent(question: str) -> AccountIntent:
    if not question:
        return AccountIntent()
    text = concept_text(question).lower()
    text = re.sub(r"(个人|企业|子)户", r"\1账户", text)
    if re.search(_IGNORED, text):
        return AccountIntent()

    def has(pattern):
        return bool(re.search(pattern, text))

    if (
        has(r"一行|单行|一条记录|同一行|并排|横向")
        and (
            len(re.findall(r"平均|均分|均值|合计|总额|人数|笔数|总数", text)) >= 2
            or has(
                r"三列|3列|两(?:组|类|项).{0,8}(?:均值|均分|平均|合计|总额|人数|笔数|总数).{0,8}(?:差|减)"
            )
        )
        and has(r"(?:前者|前项|第一(?:项|列|个))减(?:去)?(?:后者|后项|第二(?:项|列|个))")
        and not has(
            r"每.{0,4}一行|分行|绝对值|取绝对|逐行|按.{1,8}分组|只(?:要|给|列|返回|显示|看).{0,4}差|只返回一列"
        )
    ):
        return AccountIntent(single_row_difference=True)

    if (
        has(r"累计|累积|累加")
        and has(r"每天|每日|逐日|按天|按日|每个.{0,4}日期|一天一行")
        and has(r"截至|截止|不晚于|当日及之前|到这一天|含当天|从最早|至当天|及以前")
        and not has(
            r"不累|滚动|最近\d+天|不包含?当|不含当|截至前|月初|年初|分区|重置|每组|前一天|截至昨|不计当|当天.{0,6}(?:及|和|与)累计|当日.{0,6}(?:及|和|与)累计"
        )
    ):
        return AccountIntent(cumulative_day=True)

    scope = query_contract(question)
    if not scope.active:
        return AccountIntent()
    if rules := _qualifications(text):
        return AccountIntent(require_active=True, qualifications=rules)
    peer, dimensions = _peers(text)
    if peer and scope.all_scopes:
        return AccountIntent(
            require_active=True,
            peer_type=peer,
            shared_dimensions=dimensions,
            preserve_missing=True,
        )
    if not has(r"黑名单|用户类名单|用户名单") or not has(r"资金账号|账户|开户|开过户"):
        return AccountIntent()
    if (
        scope.all_scopes
        and has(r"或|任[一意]|至少[一1](?:项|种|个)|其一|其中之一")
        and has(r"持有人|户主|开户人")
        and has(r"用户id|持有人id|户主id")
        and has(r"用户(?:类|类型)?(?:黑)?名单|用户类黑名单|用户名单")
        and has(r"账号|账户号")
        and has(r"去重|只(?:列|写|算|记|显示|出现|保留|列出|返回)(?:一|1)|不重复")
        and not has(r"同时|都要命中|都在|均在|不在|未命中|排除命中|都命中|只命中|恰好")
    ):
        codes = re.findall(r"(?:对象)?类型(?:编码|代码)?(?:为|等于|是|=)(\d{1,6})(?![.\d])", text)
        if len(codes) <= 1:
            return AccountIntent(
                require_active=True,
                match_either_role=True,
                second_role_code=codes[0] if codes else "",
            )

    balance = r"(?:可用)?余额(?:为正(?:数)?|(?:大于|高于|超过|>)(零|\d{1,12}(?:\.\d{1,4})?)(?![.\d万千百亿]))"
    exclude = r"(?:排除|不要|剔除|去掉|不列入|不计入)(?!已删)"
    if (
        has(r"用户类?黑名单|用户类型|用户类名单")
        and (
            has(rf"(?:{exclude}|不存在|没有(?:任何)?|从未有)[^。;]{{0,18}}{balance}")
            or has(rf"{balance}[^。;]{{0,12}}{exclude}")
        )
        and has(r"(?:没|未|无|不曾|没有)(?:开(?:过)?户|开过账户|账户|开户记录)")
        and not has(
            r"仅限|必须开户|已开户|过期|到期|冻结|开户渠道|账户状态|或|不排除|不剔除|不去掉|不包括|不含未开户|余额非负|不低于|去重|不重复|每人一次|只出现一次|(?:没开过户|未开户).{0,3}(?:排除|不列|不要)"
        )
        and (scope.all_scopes or has(r"未删.*(?:排除|忽略)已删|(?:排除|忽略)已删.*未删"))
    ):
        currencies = set(re.findall(_CURRENCIES, text))
        amounts = re.findall(balance, text)
        if len(currencies) == len(amounts) == 1:
            return AccountIntent(
                require_active=True,
                exclude_owner=True,
                preserve_missing=True,
                currency=currencies.pop(),
                minimum_exclusive=amounts[0] if amounts[0] not in ("", "零") else "0",
            )
    return AccountIntent()
