"""先决定行的含义，再组合分区排名、条件计数和分母。仅编译约束齐全的问法。"""

from __future__ import annotations

import re

from .relational import Layer, conditional, over
from .account_candidates import _flag, _pick


def _activity(q, c):
    t = q.ir.text
    if not (
        re.search("事件日期|事件日", t)
        and "month" in q.ir.operations
        and "工单" in t
        and re.search("用户总数|总人数|用户数合计|全部用户数", t)
        and re.search("占比|比例|份额|比重", t)
        and re.search("零单|(?:订单数|下单次数)(?:为|是|等于)?[0零]", t)
        and re.search("近30天|近三十天", t)
        and re.search("工单.{0,14}占.{0,16}工单", t)
        and re.search("零单.{0,12}工单|[0零].{0,6}用户.{0,12}工单", t)
        and re.search("用户数|人数", t)
        and re.search("NULL|空值", t, re.I)
        and not re.search(
            "流失|评分|日期范围|[0-9]月|近[1-9](?!0天)|只看|排除|最近|剔除|不含|升序|降序|平均|工单总数和|工单总数、|大于|小于|超过|至少|以后|以前|今年|去年",
            t,
        )
    ):
        return
    src = c.table("event_date", "orders_30d", "support_tickets", "user_id")
    period = f"SUBSTR({src['event_date']},1,7)"
    tickets = src["support_tickets"]
    condition = f"{src['orders_30d']}=0"
    return Layer(
        src,
        {
            "period_key": period,
            "people": "COUNT(*)",
            "subset_people": f"SUM({conditional(condition)})",
            "fraction": f"1.0*SUM({conditional(condition, tickets)})/NULLIF(SUM({tickets}),0)",
        },
        group=(period,),
        label="按事件月份分别计算用户数和工单量",
    ).candidate("以组内全部工单为分母，只在分子和子集人数上限制近期未下单。")


def _first_flag(q, c):
    t = q.ir.text
    if not (
        "黑名单" in t
        and "创建时间" in t
        and "对象ID" in t
        and re.search("同一|相同|并列|一样|同时", t)
        and re.search("每|各|按", t)
        and not re.search(
            "只看|仅限|高风险|低风险|中风险|风险等级为|风险等级是|大于|小于|指定|到期|失效|金额|不含|同时输出|近[0-9]|排除(?!已删)|[1-9]|最新和最早|最早和最新",
            t,
        )
    ):
        return
    first = bool(re.search("最早|第一条|最先", t))
    last = bool(re.search("最近|最晚|最新|最后一条", t))
    low = bool(re.search("对象ID.{0,12}(?:最小|最前|升序|小的)", t))
    high = bool(re.search("对象ID.{0,12}(?:最大|最后|降序|大的)", t))
    if first == last or low == high:
        return
    labels = {
        "对象类型编码": "target_type",
        "对象类型": "target_type",
        "限制场景": "block_scene",
        "限制场景编码": "block_scene",
        "对象ID": "target_id",
        "创建时间": "create_time",
        "录入人": "create_operator",
        "风险等级": "risk_level",
        "风险等级编码": "risk_level",
    }
    cols = [labels.get(x) for x in q.ir.outputs]
    if (
        None in cols
        or not 3 <= len(cols) <= 5
        or len(set(cols)) != len(cols)
        or cols[0] not in ("target_type", "block_scene")
        or "target_id" not in cols
    ):
        return
    if not re.search(
        "(?:每个|各个|每种|各|每类|按|每)(?:黑名单)?"
        + ("对象类型" if cols[0] == "target_type" else "限制场景"),
        t,
    ):
        return
    # 只接受一个分区键。其余属性可作为输出，但不能忽略题目中的复合分组。
    prefix = re.split("输出|给出|列出|返回|展示", t)[0]
    if ("限制场景" if cols[0] == "target_type" else "对象类型") in prefix:
        return
    b = c.table(*dict.fromkeys([*cols, "create_time", "target_type", "is_deleted"]))
    return _pick(
        b,
        [b[cols[0]]],
        [b[k] for k in cols[1:]],
        [b["create_time"] + (" DESC" if last else ""), b["target_id"] + (" DESC" if high else "")],
        False,
    )


def _remaining(q, c):
    t = q.ir.text
    if not (
        re.search("去掉|扣除|剔除|去除", t)
        and re.search("只去掉一户|一个账户|一户|一家|一个账号", t)
        and re.search("剩下|剩余|还剩|其余", t)
        and re.search("剩余户数|剩下.{0,4}账户数|还剩几户", t)
        and re.search("可用余额|可用资金", t)
        and re.search("合计|总和|总额|之和", t)
        and "账号" in t
        and len(q.ir.dimensions) == 1
        and q.ir.dimensions[0] in ("currency_code", "account_type", "open_channel")
        and not re.search(
            "升序|降序|其他列|另[列给]|[1-9]|[二两三四五六七八九十]户|同时|不算|为正|正余额|只算|仅限|只选|非零|状态|高风险|超过|大于|低于|冻结|绝对值|人民币|美元|平均|不含|不去掉|不剔除",
            t,
        )
    ):
        return
    high = bool(re.search("余额(?:为)?(?:最高|最大|最多)", t))
    low = bool(re.search("余额(?:为)?(?:最低|最小|最少)", t))
    small = bool(re.search("账号.{0,3}(?:最小|最前)", t))
    big = bool(re.search("账号.{0,3}(?:最大|最后)", t))
    if high == low or small == big:
        return
    if (
        len(q.ir.outputs) != 4
        or "账号" not in q.ir.outputs[1]
        or not re.search("户数|账户数|几户", q.ir.outputs[2])
        or not re.search("余额|资金", q.ir.outputs[3])
    ):
        return
    dim = q.ir.dimensions[0]
    a = c.table("account_no", "balance", "is_deleted", dim)
    group = (a[dim],)
    acct = a["account_no"]
    val = a["balance"]
    order = (val + (" DESC" if high else ""), acct + (" DESC" if big else ""))
    ranked = Layer(
        a,
        {
            dim: a[dim],
            "removed": acct,
            "others": over("COUNT(*)", group) + "-1",
            "remaining_amount": over(f"SUM({val})", group) + "-" + val,
            "item_pos": over("ROW_NUMBER()", group, order),
        },
        where=(f"{_flag(a, 'is_deleted')}=0",),
        label="完整分区统计总量，独立确定唯一扣除项",
    )
    return ranked.filter_rows(
        "ranked",
        (dim, "removed", "others", "remaining_amount"),
        "item_pos=1",
        label="保留只有一户的分区",
    ).candidate("按账号决胜后仅扣除一户，保留原分区的统计范围。")


def _complements(q, c):
    t = q.ir.text
    if not (
        "账户" in t
        and re.search("可用余额.{0,4}(?:之和|合计|总额|总和)", t)
        and re.search("两类|这两种|所有账户|全部账户", t)
        and re.search("各|按|每", t)
        and not re.search(
            "用户|持有人|个人|企业|公司|指定|仅|只算|只统计|只取|开户(?:时间|日)|[年月日]|[=<>]|[“”]|账号|类型(?:是|为|等于)|渠道(?:是|为|等于)|币种(?:是|为|等于)|状态|人民币|美元|只看|排除(?!已删)|剔除|不含|平均|另[列给]|至少|超过|升序|降序|比例|最近|冻结|非零|为正|[大小]于",
            t,
        )
    ):
        return
    pair = re.findall(
        r"风险等级(?:编码)?(为|不为|等于|不等于)([0-9]{1,3})的?(?:账户数|户数|账户数量)", t
    )
    if (
        len(pair) != 2
        or pair[0][1] != pair[1][1]
        or pair[0][0].startswith("不") == pair[1][0].startswith("不")
    ):
        return
    dims = [k for k in q.ir.dimensions if k != "risk_level"]
    if not dims or not set(dims) <= {"currency_code", "account_type", "open_channel"}:
        return
    if q.ir.outputs and (len(q.ir.outputs) != len(dims) + 3 or "可用余额" not in q.ir.outputs[-1]):
        return
    if re.search("可用余额.{0,4}(?:之和|合计|总额|总和).*风险等级", t):
        return
    a = c.table(*dims, "balance", "account_no", "risk_level", "is_deleted")
    fields = {x: a[x] for x in dims}

    def count(op, n):
        condition = a["risk_level"] + ("<>" if op.startswith("不") else "=") + n
        return f"SUM({conditional(condition)})"

    return Layer(
        a,
        {
            **fields,
            "count_a": count(*pair[0]),
            "count_b": count(*pair[1]),
            "total_balance": f"SUM({a['balance']})",
        },
        group=tuple(fields.values()),
        where=(f"{_flag(a, 'is_deleted')}=0",),
        label="对互补子集分别计数并计算总体余额",
    ).candidate("两个风险子集分别计数，总余额在整个分组计算。")


def build(plan, catalog):
    if catalog.dialect not in ("mysql", "sqlite") or plan.has(
        "转账|流水|交易|黑名单命中|保留已删|不排除|不要排除|不剔除|百分|四舍五入|保留.{0,3}位|按周|指定|本月|上月|上周|截止|从[0-9]|筛选|大于等于"
    ):
        return
    if plan.has("工单"):
        return _activity(plan, catalog)
    if not plan.ir.condition("is_deleted"):
        return
    if plan.has("黑名单"):
        return _first_flag(plan, catalog)
    if plan.has("账户"):
        return _remaining(plan, catalog) or _complements(plan, catalog)
