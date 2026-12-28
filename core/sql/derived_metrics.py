"""组合逐行派生值、阈值、分区选择和分组计数。只绑定已声明的表达式。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from .account_candidates import _flag
from .relational import Layer, conditional, number, over


@dataclass(frozen=True, slots=True)
class PositivePart:
    """截断后的值和大于下界的行必须使用同一表达式。"""

    base: str
    deduction: str
    floor: int = 0

    @property
    def eligible(self):
        return (
            f"{self.base}>{self.deduction}"
            if not self.floor
            else f"{self.base}-{self.deduction}>{self.floor}"
        )

    @property
    def amount(self):
        return conditional(self.eligible, f"{self.base}-{self.deduction}", str(self.floor))


def _profile_score(plan, c):
    t = plan.ir.text
    cost = re.findall(
        r"每(?:张|一张|个|一条)(?:客服)?工单[^,。;?0-9]{0,16}(?:扣除?|减去?)([1-9][0-9]{0,3})分", t
    )
    floor = re.findall(r"(?:最低(?:扣到|为|是)?|下限(?:为|是)?|最低分(?:为|是)?)([0-9]{1,4})分", t)
    limits = re.findall(
        r"(?:扣完|扣减后|调整后|扣除后)(?:的)?(?:分数|得分|评分)?(?:为)?(不足|低于|小于|至少|高于|超过|不超过)([0-9]{1,4})分",
        t,
    )
    if not (
        len(cost) == len(limits) == len(floor) == 1
        and "RFM评分" in t
        and "用户ID" in t
        and len(plan.ir.outputs) == 4
        and re.search("原评分|原始评分", t)
        and re.fullmatch("(?:客服)?工单(?:数|量)", plan.ir.outputs[2])
        and re.fullmatch(
            "(?:扣完|调整后|扣减后|扣除后|扣分后)(?:的)?(?:RFM)?(?:评分|分数|得分)",
            plan.ir.outputs[3],
        )
        and re.search("按(?:扣完|扣减后|调整后|扣除后).{0,4}(?:升序|降序)", t)
        and re.search("用户ID(?:升序|从小到大)", t)
        and not re.search(
            "流失|订单|时间|日期|账户|上限|每月|另|只算|剔除|去掉|但|或者|同时|工单(?:数|量)(?:大于|小于|超过|至少)|百分",
            t,
        )
    ):
        return
    if (
        len(re.findall("[0-9]+", t)) != 3
        or plan.ir.outputs[0] != "用户ID"
        or "原" not in plan.ir.outputs[1]
    ):
        return
    op, value = limits[0]
    relation = {
        "不足": "<",
        "低于": "<",
        "小于": "<",
        "至少": ">=",
        "高于": ">",
        "超过": ">",
        "不超过": "<=",
    }[op]
    source = c.table("rfm_score", "user_id", "support_tickets")
    score = PositivePart(
        source["rfm_score"], f"{source['support_tickets']}*{int(cost[0])}", int(floor[0])
    )
    direction = " DESC" if "降序" in t else ""
    return Layer(
        source,
        {
            "owner_key": source["user_id"],
            "raw_score": source["rfm_score"],
            "tickets": source["support_tickets"],
            "adjusted": score.amount,
        },
        where=(score.amount + relation + str(int(value)),),
        order=("adjusted" + direction, source["user_id"]),
        label="同一画像上计算有下界的调整分并筛选",
    ).candidate("工单数量已在用户画像中，分数的筛选、显示与排序共用扣减后的值。")


def _excess(plan, c):
    t = plan.ir.text
    hits = re.findall(
        r"(?:留足|保留|预留|留出|超过|高于|多于)([1-9][0-9]{0,11})(?![.0-9万千亿])", t
    )
    if not (
        hits
        and len(set(hits)) == 1
        and len(re.findall("[1-9][0-9]*", t)) == len(hits)
        and re.search("超过|以上的部分|超出|多于|高于", t)
        and re.search("部分|超额|超出额", t)
        and re.search("调出|超额|多出|可提|可用余量|可转出", t)
        and len(plan.ir.outputs) == 3
        and re.search("户数|账户数|账号数", plan.ir.outputs[1])
        and not re.search("全部账户数|总户数|总账户数", plan.ir.outputs[1])
        and re.search("合计|之和|总额|总量|总和", plan.ir.outputs[2])
        and not re.search(
            "平均|状态|风险|余额为正|冻结|不含|排序|升序|降序|百分|不超过|不少于|只看|不保留|不统计|不列|只返回|剔除(?!已删)|仅限|大于等于|至少|每人|不同用户",
            t,
        )
    ):
        return
    dims = plan.ir.dimensions
    if len(dims) != 1 or dims[0] not in {"currency_code", "account_type", "open_channel"}:
        return
    dim = dims[0]
    src = c.table(dim, "balance", "account_no", "is_deleted")
    part = PositivePart(src["balance"], hits[0])
    return Layer(
        src,
        {
            dim: src[dim],
            "eligible_count": f"SUM({conditional(part.eligible)})",
            "total_excess": f"SUM({part.amount})",
        },
        group=(src[dim],),
        where=(f"{_flag(src, 'is_deleted')}=0",),
        label="保留全组，对正差额同步计数和求和",
    ).candidate("仅统计超过保留额的账户，未超过时可调金额按零计。")


def _nearest(plan, c):
    t = plan.ir.text
    dims = plan.ir.dimensions
    if not (
        re.search("最接近|最靠近|与平均.{0,6}差距最小", t)
        and re.search("平均|均值", t)
        and re.search("差距|绝对|偏差|相差", t)
        and re.search("(?:一样|并列|相同|同样).{0,10}(?:全部|都|全留|全列)", t)
        and len(dims) == 1
        and dims[0] in ("currency_code", "account_type", "open_channel")
        and len(plan.ir.outputs) == 4
        and "账号" in plan.ir.outputs[1]
        and "余额" in plan.ir.outputs[2]
        and re.search("绝对|差距|偏差", plan.ir.outputs[3])
        and not re.search(
            "总体|所有账户的均值|全局|全体|排除零|剔除零|正余额|状态|风险|冻结|非零|[1-9]|升序|降序|前[一二三四五六七八九十]|最近|整数|只看|只统计|仅|只取|大于|超过|小于|低于|不参与|不考虑|不含",
            t,
        )
    ):
        return
    d = dims[0]
    a = c.table("account_no", "balance", d, "is_deleted")
    gap = f"ABS({a['balance']}-" + over(f"AVG({a['balance']})", (a[d],)) + ")"
    vals = {d: a[d], "acct": a["account_no"], "amount": a["balance"], "gap": gap}
    deviations = Layer(
        a, vals, where=(f"{_flag(a, 'is_deleted')}=0",), label="在完整分区求基准和偏差"
    )
    ranked = Layer(
        deviations,
        {**{k: k for k in vals}, "best": over("MIN(gap)", (d,))},
        alias="differences",
        label="找分区内最小偏差",
    )
    return ranked.filter_rows("distances", tuple(vals), "gap=best", label="保留全部并列").candidate(
        "先求分区均值，再按绝对偏差选取与均值最接近的所有行。"
    )


def _calendar(plan, c):
    t = plan.ir.text
    if not (
        re.search("流失标记|是否流失|流失状态", t)
        and "事件日期" in t
        and re.search("月份数|月数|多少个自然月", t)
        and re.search("标记值|流失标记、", t)
        and re.search(
            "(?:最早事件日期.{0,5}最晚事件日期|起止(?:两个)?事件日期).{0,16}(?:月份数|月数)", t
        )
        and not re.search(
            "相隔|月差|跨度|间隔|跨越|历时|没有事件|没有记录|无事件|无记录|补齐|空月|每个月都|流失率|排除|仅|只看|筛|[0-9]|工单|评分|同月合并|不分年|降序|升序|指定|连续|分开列|每月|人数|用户数|订单|时间段|之后|以前|今年|去年|上月|占比|最多|至少|超过|不含|不要|最近",
            t,
        )
    ):
        return
    src = c.table("is_churned", "user_id", "event_date")
    flag = _flag(src, "is_churned")
    day = src["event_date"]
    return Layer(
        src,
        {
            "segment": flag,
            "first_day": f"MIN({day})",
            "last_day": f"MAX({day})",
            "periods": f"COUNT(DISTINCT SUBSTR({day},1,7))",
        },
        group=(flag,),
        label="返回原始标记，按年月去重",
    ).candidate("标记值按原编码输出，跨年同月属于两个不同月份。")


def _rolling(plan, c):
    t = (
        plan.ir.text.replace("评分由高到低", "评分降序")
        .replace("评分从高到低", "评分降序")
        .replace("评分由低到高", "评分升序")
        .replace("评分从低到高", "评分升序")
    )
    frame = re.findall(
        r"前(?:面|边)?(?:紧挨着|相邻|紧邻)?的?([一二两三四五六七八九十0-9]{1,3})(?:个相邻用户|位|人|名|行)",
        t,
    )
    if not (
        len(set(frame)) == 1
        and re.search(
            "(?:本人|自己|当前(?:行|用户)?)(?:和|加上?|与|及|连同|一起)|(?:包括|包含|含|连同|加上)(?:本人|自己|当前)",
            t,
        )
        and not re.search(r"不(?:要|计|算|含|包|加|看|列)|去掉|去除|略过|忽略|除外|只计算前", t)
        and re.search(
            "按流失标记|按是否流失|按流失状态|流失用户.{1,5}未流失用户.{0,5}(?:各排|分开|分别)", t
        )
        and re.search("按(?:RFM)?评分(?:升序|降序)", t)
        and re.search("用户ID(?:升序|降序)", t)
        and re.search("平均工单(?:数|量)|工单数的平均", t)
        and re.search("用户ID、(?:流失标记|是否流失)、(?:本人)?(?:客服)?工单", t)
        and not re.search(
            "超过|至少|高于|低于|大于|小于|[0-9]{4}|不足.{0,8}(?:空|NULL|不算|给0|填0|排除)|后面|下一|剔除|排除|每月|订单|只看|只统计|只取|按日期|不含|非零|仅|总数|合计|另外|同时|四舍五入",
            t,
            re.I,
        )
    ):
        return
    src = c.table("user_id", "is_churned", "support_tickets", "rfm_score")
    flag = _flag(src, "is_churned")
    order = (
        src["rfm_score"] + (" DESC" if "评分降序" in t else ""),
        src["user_id"] + (" DESC" if "用户ID降序" in t else ""),
    )
    window = over(
        f"AVG({src['support_tickets']})",
        (flag,),
        order,
        f"ROWS BETWEEN {number(frame[0])} PRECEDING AND CURRENT ROW",
    )
    return Layer(
        src,
        {
            "member_key": src["user_id"],
            "segment": flag,
            "tickets": src["support_tickets"],
            "moving_value": window,
        },
        order=(flag, *order),
        label="限定物理行窗口",
    ).candidate("按组内指定的分数和用户顺序取最近若干行，窗口不足时取实际覆盖的人数。")


def _expiry(plan, c):
    t = plan.ir.text
    dates = re.findall(r"([1-9][0-9]{3})(?:年|-)([0-9]{1,2})(?:月|-)([0-9]{1,2})日?", t)
    explicit = (
        len(plan.ir.outputs) == 4
        and re.search("到期|过期", plan.ir.outputs[1])
        and re.search("之后|后续|晚于", plan.ir.outputs[2])
        and re.search("空|没|无|未填", plan.ir.outputs[3])
    )
    adjacent = (
        len(dates) == 2
        and re.search("最晚在|截至|截止到", t)
        and re.search("从.{4,14}(?:起|开始).{0,3}到期", t)
        and re.search("三项条数|三类条数|三种数量", t)
        and date(*map(int, dates[1])) - date(*map(int, dates[0])) == timedelta(days=1)
    )
    if not (
        ((explicit and len(dates) == 1 and re.search("截至|截止到|含当天|当天结束", t)) or adjacent)
        and re.search("到期|过期", t)
        and re.search("没有到期时间|未填到期时间|无到期时间|到期时间为空", t)
        and not re.search(
            "生效中|创建时间|录入日期|降序|升序|风险|另|其中|对象ID|指定|未到期也|只统计|仅|凌晨|时分|[0-9]时|不含当天|之前不含|不包括",
            t,
        )
    ):
        return
    group = [
        k
        for label, k in [
            ("对象类型", "target_type"),
            ("限制场景", "block_scene"),
            ("录入人", "create_operator"),
        ]
        if label in t
    ]
    if len(group) != 1:
        return
    src = c.table(group[0], "expire_time", "is_deleted", "target_id")
    if not re.search(
        "date|time|timestamp", src.field("expire_time").get("column_type") or "", re.I
    ):
        return
    cutoff = date(*map(int, dates[0]))
    if cutoff.year == 9999:
        return
    end = (cutoff + timedelta(days=1)).isoformat()
    exp = src["expire_time"]
    key = src[group[0]]
    buckets = [f"{exp}<'{end}'", f"{exp}>='{end}'", f"{exp} IS NULL"]
    return Layer(
        src,
        {
            "segment": key,
            **{f"size_{i}": f"SUM({conditional(cond)})" for i, cond in enumerate(buckets)},
        },
        group=(key,),
        where=(f"{_flag(src, 'is_deleted')}=0",),
        label="按次日零点划分互斥区间",
    ).candidate("结束日包含全天，空到期时间独立计数。")


def _contribution(plan, c):
    """窗口先建立同组分母，再按个人贡献筛行。成数和百分比统一为整数交叉乘。"""
    t = plan.ir.text
    threshold = plan.ir.share_threshold()
    if not (
        threshold
        and not plan.ir.predicates
        and re.search("按流失|各流失状态|按是否流失|各自的流失|每种流失", t)
        and re.search("占比|占.{0,12}比例|贡献率", t)
        and re.search("工单总(?:数|量).{0,4}[0零].{0,6}(?:略过|排除|跳过|不算|不列)", t)
        and not re.search(
            "百分比|保留.{0,4}位|时间|日期|按月|订单|近[0-9]|只看|只计|只算|评分|RFM|账户|交易|未流失|降序|升序|[0-9]+张|额外|另外|也给|总人数|除外|不超过.{0,4}人|前.{0,3}名|四舍五入|只要流失|仅流失|去掉|剔除|不想要",
            t,
        )
    ):
        return
    # 去掉已绑定的两个条件后，不能再有其他门槛、资格筛选或排除条件。
    remainder = re.sub(
        r"工单总数(?:为|等于|是)?[0零](?:时|的组|的分组)?(?:略过|排除|跳过|不算|不列)",
        "",
        threshold.remainder,
        count=1,
    )
    if re.search(
        r"[0-9<>=]|人数|人次|用户数|张数|每人|不计|不含|不要|排除|略过|跳过|忽略|不算|不列|仅看|仅限|最[多少]|至[多少]|低于|高于|大于|小于|超过|不足|达到|[一二两三四五六七八九十]+[个名人张]|且|并且|还要",
        remainder,
    ):
        return
    parts = re.split(r"列出|给出|输出|返回|展示", t)
    if len(parts) != 2:
        return
    labels = re.split(r"、|,?以及|和|与|,", parts[1].rstrip("。!?"))
    slots = {
        "segment": r"(?:是否流失|流失标记|流失状态(?:编码)?)",
        "member_id": r"用户ID",
        "quantity": r"(?:本人|个人|用户)?(?:客服)?工单(?:量|数)",
        "volume": r"(?:该组|组内|全组|所在组)(?:客服)?工单总(?:量|数)",
        "contribution": r"(?:本人|个人|用户)?(?:客服)?(?:工单(?:量|数)?)?(?:占(?:所在组|全组|组内)(?:客服)?工单总(?:量|数)的?)?(?:小数)?(?:占比|比例|贡献率)",
    }
    names = [
        key for item in labels for key, pattern in slots.items() if re.fullmatch(pattern, item)
    ]
    if not len(names) == len(labels) == len(set(names)) == len(slots):
        return
    src = c.table("is_churned", "user_id", "support_tickets")
    flag = _flag(src, "is_churned")
    amount = src["support_tickets"]
    base = Layer(
        src,
        {
            "segment": flag,
            "member_id": src["user_id"],
            "quantity": amount,
            "volume": over(f"SUM({amount})", (flag,)),
        },
        label="按状态计算完整分组分母",
    )
    expressions = {**{x: x for x in base.columns}, "contribution": "1.0*quantity/NULLIF(volume,0)"}
    return Layer(
        base,
        {name: expressions[name] for name in names},
        alias="segments",
        where=("volume>0", f"quantity*10000{threshold.op}volume*{threshold.value}"),
        label="比较个人量和同组总量",
    ).candidate("分组内所有用户参与分母，外层按贡献比例选人。")


def build(plan, catalog):
    if catalog.dialect not in ("mysql", "sqlite") or plan.has(
        "交易|流水|转账|百分|四舍五入|保留.{0,4}位|人民币|美元|指定|仅限|示例|例如|不用|不要求|前提|假设不|去重用户"
    ):
        return
    if plan.has("工单|RFM|画像|流失") and not plan.has("黑名单|账户|账号"):
        return (
            _profile_score(plan, catalog)
            or _calendar(plan, catalog)
            or _rolling(plan, catalog)
            or _contribution(plan, catalog)
        )
    if plan.numeric_filters or not plan.ir.condition("is_deleted"):
        return
    if plan.has("黑名单") and not plan.has("账户|账号"):
        return _expiry(plan, catalog)
    if plan.has("可用余额") and not plan.has("黑名单"):
        return _nearest(plan, catalog) or _excess(plan, catalog)
