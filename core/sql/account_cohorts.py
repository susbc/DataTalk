"""按人群资格编译统计。先核对全部条件与输出，再按用户或账户粒度绑定字段。"""

from __future__ import annotations

import re

from ..chain.query_plan import QueryPlan
from .account_candidates import _flag
from .account_steps import _Scope, _calendar, _check_targets, _metric, _require, _unique
from .candidate_plan import Candidate, Catalog
from .list_metrics import Members
from .relational import Join, Layer, over
from .step_scope import project
from .transaction_candidates import _active, _identifier_type


def _ticket_counts(q, cat):
    """首项限定总体，‘其中’只限定第二个计数。无符合条件的用户时两项均为零。"""
    number = r"(?:的?(?:人数|用户数|用户人数|客户数)|的?(?:用户|人)?有?多少人|的?用户有多少)"
    q.take(
        rf"(?:提(?:交)?过|提交了|有过?|至少有一张)(?:客服)?工单{number}"
        rf"(?:,|、|以及|和|与|及|并|,以及|,并)(?:其中|当中|这部分人中)"
        rf"(?:已经|已)?流失(?:了)?{number}"
    )
    q.finish(r"用户画像|画像|只?(?:输出|列出|返回|给出)(?:一行|两项|两列)?|两个数")
    users = cat.table("user_id", "support_tickets", "is_churned")
    _unique(users, "user_id")
    tickets = _metric(users, "support_tickets")
    lost = _flag(users, "is_churned")
    eligible = Layer(
        users,
        {"person": users["user_id"], "lost_flag": lost},
        where=(f"{tickets}>0",),
        label="筛选提交过工单的用户",
    )
    return Layer(
        eligible,
        {"people": "COUNT(person)", "lost_people": "COUNT(CASE WHEN lost_flag=1 THEN person END)"},
        alias="eligible",
        label="在同一批用户中统计总人数和流失人数",
    ).candidate("先限定工单数为正的用户，再单独统计其中的流失人数。")


def _members(cat):
    flags = cat.table("target_id", "target_type", "is_deleted")
    accounts = cat.table("user_id", "account_no", "is_deleted")
    _check_targets(cat, accounts, flags, ("user_id",))
    return Members(flags, accounts, flags.code("target_type", "用户"))


def _outside_permanent(q, cat):
    names = q.columns({
        "origin": r"(?:开户)?渠道",
        "risk": r"(?:账户)?风险等级(?:编码|代码)?",
        "accounts": r"(?:资金)?账户(?:数|总数|数量)",
        "empty_accounts": r"(?:其中)?可用余额(?:为|是|等于)[零0]的?(?:资金)?账户(?:数|数量)",
    })
    q.take(r"按(?:开户渠道[和与及、](?:账户)?风险等级|(?:账户)?风险等级[和与及、]开户渠道)")
    q.take(r"(?:持有人|户主)(?:未被|没有被|未|没有)永久(?:拉入|列入|加入)用户类?黑名单")
    q.take(r"永久(?:指|表示|即)(?:没有|无|未设)(?:到期|过期)时间")
    q.take(r"(?:只|仅)(?:列出?|返回|保留)有符合条件的?(?:资金)?账户的?组合", optional=True)
    q.finish(r"(?:后一项|后者|最后一项)(?:可以|可)是[零0]|(?:资金)?账户|行|分组")
    m = _members(cat)
    a, b = m.accounts, m.flags
    _unique(a, "account_no")
    expiry = _calendar(b, "expire_time", nullable=True)
    excluded = Layer(
        b, dict(subject="b." + b["target_id"]), alias="b",
        where=(_active(b, "b"), f"b.{b['target_type']} = {m.kind}", f"b.{expiry} IS NULL",
               f"b.{b['target_id']} = a.{a['user_id']}"),
    )
    eligible = Layer(
        a, dict(channel="a." + a["open_channel"], risk_level="a." + a["risk_level"],
                funds="a." + _metric(a, "balance")),
        alias="a", where=(_active(a, "a"), f"NOT EXISTS ({excluded.sql()})"),
        label="保留持有人未列入永久用户名单的账户",
    )
    values = dict(
        origin="x.channel", risk="x.risk_level", accounts="COUNT(*)",
        empty_accounts="SUM(CASE WHEN x.funds = 0 THEN 1 ELSE 0 END)",
    )
    return Layer(
        eligible, project(names, values), alias="x", group=("x.channel", "x.risk_level"),
        label="按账户的渠道和风险等级分组",
    ).candidate("排除持有人在永久用户名单内的账户，零余额只影响第二项计数。")


def _by_author(q, cat):
    """名单记录是统计来源，账户只决定该用户是否有资格。"""
    _require(re.search(r"不同用户|去重用户|用户去重", q.text))
    names = q.columns(
        {
            "author": r"录入人(?:员)?",
            "people": r"(?:不同|去重)?(?:人数|用户数|用户人数)",
            "latest": r"(?:最近(?:一次)?|最晚|最后(?:一次)?|最新)的?(?:黑?名单)?(?:创建|拉黑)时间",
        }
    )
    q.take(
        r"(?:持有|拥有|有)(?:资金)?账户的(?:用户类?黑名单|黑名单用户)|"
        r"黑名单用户中(?:持有|拥有|有)(?:资金)?账户的?"
    )
    q.take(r"(?:按|每位|每个|每名|各个?)录入人(?:员)?")
    q.finish(
        r"只看|只统计|仅看|仅统计|记录|拉黑的?不同用户有多少|不同用户数|"
        r"(?:最近|最后)一次拉黑(?:是)?(?:在)?(?:何时|什么时候)|分组",
    )
    m = _members(cat)
    a, b = m.accounts, m.flags
    people = Layer(
        a,
        {"owner_id": a["user_id"]},
        distinct=True,
        where=(f"{_flag(a, 'is_deleted')}=0",),
        label="按有效账户持有人去重",
    )
    author, target = "b." + b["create_operator"], "b." + b["target_id"]
    created = "b." + _calendar(b, "create_time", nullable=True)
    return Layer(
        b,
        project(
            names,
            {"author": author, "people": f"COUNT(DISTINCT {target})", "latest": f"MAX({created})"},
        ),
        alias="b",
        joins=(Join(people, "a", f"{target}=a.owner_id"),),
        where=(f"b.{_flag(b, 'is_deleted')}=0", f"b.{b['target_type']}={m.kind}"),
        group=(author,),
        label="按录入人统计不同用户和最近名单创建时间",
    ).candidate("只纳入持有未删除账户的用户，最近时间取自未删除的用户名单记录。")


def _by_channel(q, cat):
    names = q.columns(
        {
            "channel": r"(?:开户)?渠道",
            "outside_count": r"(?:该渠道(?:内|中|下)?)?(?:未命中|没命中|未上榜)的?(?:资金)?账户(?:数量|数)",
        }
    )
    q.take(r"开户渠道")
    q.take(
        r"(?:既有|同时有)(?:持有人|户主)(?:命中|在)(?:用户类?)?黑名单(?:中|上)?的(?:资金)?账户"
        r",?(?:又有|也有|和|以及)(?:未命中|没命中|未上榜)的(?:资金)?账户"
    )
    q.finish(r"只看|只列|仅保留|记录|分组")
    m = _members(cat)
    a = m.accounts
    _unique(a, "account_no")
    channel = "a." + a["open_channel"]
    inside = "COUNT(m.owner_id)"
    outside = f"COUNT(CASE WHEN m.owner_id IS NULL THEN a.{a['account_no']} END)"
    return Layer(
        a,
        project(names, {"channel": channel, "outside_count": outside}),
        alias="a",
        joins=(Join(m.roster(), "m", f"a.{a['user_id']}=m.owner_id", left=True),),
        where=(m.active("a"),),
        group=(channel,),
        having=(f"{inside}>0", f"{inside}<COUNT(*)"),
        label="保留两类账户均存在的渠道",
    ).candidate("名单先按用户去重，渠道内按账户计数，仅返回同时有命中与未命中的渠道。")


def _outside_rank(q, cat):
    names = q.columns(
        {
            "channel": r"(?:开户)?渠道",
            "account_key": r"(?:资金)?(?:账号|账户号)",
            "funds": r"(?:可用)?余额",
        }
    )
    q.take(r"(?:持有人|户主)(?:未被列入|没有被列入|不在|未上|未命中)(?:用户类?)?黑名单(?:上|中)?")
    currency = q.take(r"人民币|美元|CNY|USD")[0].upper()
    code = {"人民币": "CNY", "美元": "USD"}.get(currency, currency)
    q.take(r"(?:按|每个|各个?|每一?个?)开户渠道")
    peak = q.take(r"可用余额(?:最[高低大小])")
    q.take(
        r"(?:并列|同额)(?:时|的)?(?:全部|全|都|一并)?(?:保留|列出|返回|算)|保留(?:所有|全部)?并列(?:项)?"
    )
    q.finish(r"(?:资金)?账户|记录|挑出|选出|取出|分组|仅看|只看")
    m = _members(cat)
    a = m.accounts
    _unique(a, "account_no")
    _require(_identifier_type(a.field("currency_code")) == "text")
    channel, balance = "a." + a["open_channel"], "a." + _metric(a, "balance")
    sort = balance + (" DESC" if peak[0][-1] in "高大" else " ASC")
    ranked = Layer(
        a,
        {
            "channel": channel,
            "account_key": "a." + a["account_no"],
            "funds": balance,
            "position_no": over("RANK()", (channel,), (sort,)),
        },
        alias="a",
        joins=(Join(m.roster(), "m", f"a.{a['user_id']}=m.owner_id", left=True),),
        where=(
            m.active("a"),
            f"a.{a['currency_code']}='{code}'",
            "m.owner_id IS NULL",
            f"{balance} IS NOT NULL",
        ),
        label="在未命中名单且币种匹配的账户中按渠道排名",
    )
    return ranked.filter_rows(
        "ranked",
        names,
        "position_no=1",
        label="保留每个渠道首位的所有并列账户",
    ).candidate("先排除持有人命中名单的账户，在剩余账户内计算渠道极值。")


def build(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    """限定与投影必须完整绑定，未识别的条件交还普通生成链。"""
    if catalog.dialect not in ("mysql", "sqlite") or plan.numeric_filters or plan.ratio:
        return None
    try:
        q = _Scope(plan.ir.text.replace("两张表", "两表"))
        if plan.has("工单") and plan.has("流失"):
            return _ticket_counts(q, catalog)
        if not plan.has("黑名单"):
            return None
        q.active(both=True)
        if plan.has("永久") and plan.has("开户渠道") and plan.has("风险等级"):
            return _outside_permanent(q, catalog)
        if plan.has("录入人"):
            return _by_author(q, catalog)
        if plan.has("开户渠道"):
            return _outside_rank(q, catalog) if plan.has("余额") else _by_channel(q, catalog)
    except (ValueError, KeyError):
        return None
    return None
