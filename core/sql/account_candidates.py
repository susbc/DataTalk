"""从画像、账户和名单的统计口径编译候选。指标内条件不能限制总体。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from ..chain.query_plan import QueryPlan
from .candidate_plan import Candidate, Catalog, Relation
from .relational import Layer, Join, over, conditional


def _flag(source, key):
    """只按明确的 0/1 布尔标记计算，拒绝反向编码、枚举歧义和字符状态。"""
    field = source.field(key)
    if not re.fullmatch(
        r"(?:tinyint|smallint|int|integer|boolean|bool|bit)(?:\(1\))?",
        field.get("column_type") or "",
        re.I,
    ):
        raise ValueError("标志不是布尔或整数")
    comment = field.get("column_comment") or ""
    if re.search(r"\d", comment):
        valid = (
            (("未删", "已删"), ("未删除", "已删除"))
            if key == "is_deleted"
            else (("未流失", "流失"), ("未流失", "已流失"))
        )
        for zero, one in valid:
            try:
                if (
                    source.code(key, zero) == "0"
                    and source.code(key, one) == "1"
                    and len(re.findall(r"\d+", comment)) == 2
                ):
                    return source[key]
            except ValueError:
                continue
        raise ValueError("无法确认布尔编码")
    return source[key]


@dataclass(frozen=True)
class _Measure:
    dimension: str
    amount: str
    condition: str
    omit_zero: bool

    def share(self, source: Relation, where: str = "") -> Candidate:
        """按同一个可加指标累计总量与条件量，分子不额外占用结果列。"""
        total = f"SUM({self.amount})"
        part = f"SUM(CASE WHEN {self.condition} THEN {self.amount} ELSE 0 END)"
        sql = (
            f"SELECT {self.dimension}, {total} AS total_value, "
            f"1.0 * {part} / NULLIF({total}, 0) AS portion FROM {source} "
            + (f"WHERE {where} " if where else "")
            + f"GROUP BY {self.dimension}"
            + (f" HAVING {total}>0" if self.omit_zero else "")
        )
        return Candidate(
            sql,
            "将子集限定在分子，返回分组键、合计与小数占比。",
            3,
            ("按指定维度分组", "条件求和", "按组内合计求占比"),
        )


def _pick(source: Relation, dimensions, fields, order, ties: bool) -> Candidate:
    by = ", ".join(dimensions)
    cols = ", ".join((*dimensions, *fields))
    function = "RANK" if ties else "ROW_NUMBER"
    sql = (
        f"SELECT {cols} FROM (SELECT {cols}, {function}() OVER (PARTITION BY {by} ORDER BY "
        f"{', '.join(order)}) AS item_pos FROM {source} WHERE {_flag(source, 'is_deleted')}=0) ranked "
        "WHERE item_pos=1"
    )
    return Candidate(
        sql,
        "逐组选择极值记录，按指定的并列规则保留结果。",
        len(dimensions) + len(fields),
        ("排除已删除记录", "分区排名", "外层取首档"),
    )


def _quantiles(p, t, bucket):
    """分桶键、顺序和组统计分别绑定。NTILE 让余数从第一组起依次分配。"""
    has = p.has
    if not (
        has("全体|所有|全部")
        and has("用户ID")
        and has("评分|RFM")
        and has("工单")
        and has("分组|组号|编号|组别")
        and has("人数|用户数")
        and has("订单(?:总数|合计|总量)|总订单|下单次数之和")
        and has("人均.{0,4}工单|平均.{0,3}工单|工单.{0,3}均值")
        and has("用户ID(?:小的在前|升序|小的优先|从小到大)")
        and not has(
            "流失|分数段|并列同组|排除|只看|至少|不超过|倒序编号|按月|百分|最高分|最低分|组号从0"
        )
    ):
        return
    desc = has("评分.{0,4}(?:降序|从高到低|从大到小)")
    asc = has("评分.{0,4}(?:升序|从低到高|从小到大)")
    if desc == asc:
        return
    order = f"{t['rfm_score']} {'DESC' if desc else 'ASC'}, {t['user_id']}"
    sql = (
        f"WITH assigned AS (SELECT {t['orders_30d']} AS orders_n,{t['support_tickets']} AS ticket_n,"
        f"NTILE({bucket.size}) OVER (ORDER BY {order}) AS bin_no FROM {t}) "
        "SELECT bin_no, COUNT(*) AS people_n, SUM(orders_n) AS quantity, AVG(ticket_n) AS avg_tickets "
        "FROM assigned GROUP BY bin_no ORDER BY bin_no"
    )
    return Candidate(
        sql,
        "在全体用户中按评分和用户标识等人数分桶，按桶汇总。",
        4,
        ("按确定顺序分桶", "按桶汇总人数、合计和均值"),
    )


def _distribution(p, c):
    """将分组总体、组内位置和对基准值的逐行比较分开。"""
    has = p.has
    if has(
        "状态|人民币|外币|CNY|高风险|低风险|中风险|非零|不计|只列有|只算正|负数|过滤零|不含零|下限|升序输出|另列|另外|额外|开户时间|按月|大于[0-9]|[0-9]+元"
    ):
        return
    median = any(w.operation == "median" for w in p.windows)
    deficit = has("低于|不到|小于") and has("平均|均值") and has("补足|补到|补齐|补款")
    if median == deficit or not has("账户数|总户数|账户总数|几户|账户数量|要补的户数|补款户数"):
        return
    # 键的次序遵循输出清单；没有清单时采用问句的首现顺序。
    terms = {
        "账户类型": "account_type",
        "开户渠道": "open_channel",
        "币种": "currency_code",
        "风险等级": "risk_level",
    }
    selected = [term for term in terms if has(term)]
    if not selected or has(
        "账号数|按用户|按持有人|开户行|全体的平均|按日期|整体均值|总体平均|每个持有人|平均值以上"
    ):
        return
    output = "、".join(p.projections)
    anchor = output if all(k in output for k in selected) else p.text
    keys = [terms[k] for k in sorted(selected, key=anchor.index)]
    a = c.table("balance", "account_no", "is_deleted", *keys)
    groups = ",".join(a[k] for k in keys)
    base = f"FROM {a} WHERE {_flag(a, 'is_deleted')}=0"
    value = a["balance"]
    part = f"PARTITION BY {groups}"
    if median:
        if (
            not has("偶数")
            or not has("中间.{0,6}平均|平均值")
            or has("最高|最低|只选|去重|合计|总余额|总额|百分位|同额只算")
        ):
            return
        sql = (
            f"WITH measured AS (SELECT {groups}, {value} AS val, COUNT(*) OVER ({part}) AS n, "
            f"ROW_NUMBER() OVER ({part} ORDER BY {value},{a['account_no']}) AS pos {base}) "
            f"SELECT {groups},n,AVG(val) AS middle_value FROM measured WHERE 2*pos BETWEEN n AND n+2 GROUP BY {groups},n"
        )
        return Candidate(
            sql,
            "按各组总行数选出中间一行或两行，等值记录不去重。",
            len(keys) + 2,
            ("计算组大小和组内位置", "筛选中间位置", "计算中位数"),
        )
    if (
        has("高于|大于|超过|等于|含平均|账户总数|补款上限|比例|占比|总户数")
        or not has("补款总额|补足总额|补足金额|补齐金额|总共补|补的金额合计|补足差额合计")
        or not has("同组|各组|每组|组内|本组")
    ):
        return
    dims = {key: a[key] for key in keys}
    measured = Layer(
        a,
        {**dims, "val": value, "target_value": over(f"AVG({value})", tuple(dims.values()))},
        where=(f"{_flag(a, 'is_deleted')}=0",),
        label="分区均值",
    )
    outer = Layer(
        measured,
        {
            **{k: k for k in dims},
            "affected": f"SUM({conditional('val<target_value')})",
            "deficit": f"SUM({conditional('val<target_value', 'target_value-val')})",
        },
        alias="m",
        group=tuple(dims),
        label="按条件计数和求差",
    )
    return outer.candidate("在完整分组求均值，人数与缺口总额采用同一逐户比较条件。")


def _frequency(p, b):
    ir = p.ir
    threshold = ir.condition("frequency", "group")
    if not (
        "day" in ir.operations
        and threshold
        and threshold.op in (">", ">=")
        and p.has("创建时间")
        and p.has("去重|不同")
        and p.has("录入人|经手人|人在录入|做过录入|录入的去重人")
        and p.has("最多|最大|最高")
        and p.has("人数")
    ) or p.has(
        "对象|场景|等级|渠道|账户|排序|升序|降序|到期|同一人只算|不超过|最多.{0,2}人|只算|只统计|按月|日期范围|仅看|只看"
    ):
        return
    day = f"SUBSTR({b['create_time']},1,10)"
    person = b["create_operator"]
    counts = Layer(
        b,
        {"work_day": day, "operator_key": person, "qty": "COUNT(*)"},
        group=(day, person),
        where=(f"{_flag(b, 'is_deleted')}=0",),
        label="按日期和录入人计数",
    )
    passes = f"qty{threshold.op}{threshold.value}"
    return Layer(
        counts,
        {
            "work_day": "work_day",
            "persons": "COUNT(*)",
            "qualifying": f"SUM({conditional(passes)})",
            "largest": "MAX(qty)",
        },
        alias="workload",
        group=("work_day",),
        label="按日期汇总资格与极值",
    ).candidate("逐日逐人先算频次，再按日求人数、达标人数和峰值。")


def _list_join(p, b, a):
    roles = dict(p.ir.roles)
    if len(roles) != 2 or len(set(roles.values())) != 2:
        return
    tests = [
        f"(b.{b['target_type']}={code} AND b.{b['target_id']}=a.{a[field]})"
        for field, code in roles.items()
    ]
    on = f"b.{_flag(b, 'is_deleted')}=0 AND ({' OR '.join(tests)})"
    return Join(b, "b", on, left=True)


def _match_severity(p, b, a):
    if (
        not p.has("最高|最大")
        or not p.has("较大|较高|更高|最大值")
        or not p.has("原等级|原风险等级")
        or not p.has("沿用|保留原|仍取原|保持原")
        or not p.has("空|NULL")
        or not re.search("不(?:看|考虑|管)到期", p.ir.text)
        or p.has(
            "生效|到期前|场景|筛掉|且必须|同时命中|大于|低于|只算|只看|升序|降序|排除未命中|不包括|分别列|不参与|不含过期"
        )
    ):
        return
    join = _list_join(p, b, a)
    if not join:
        return
    keys = {"account_key": f"a.{a['account_no']}", "current_level": f"a.{a['risk_level']}"}
    hits = Layer(
        a,
        {**keys, "listed_level": f"MAX(b.{b['risk_level']})"},
        alias="a",
        joins=(join,),
        where=(f"a.{_flag(a, 'is_deleted')}=0",),
        group=tuple(keys.values()),
        label="按对象角色匹配并逐户合并等级",
    )
    return Layer(
        hits,
        {
            "account_key": "account_key",
            "current_level": "current_level",
            "listed_level": "listed_level",
            "effective_level": conditional(
                "listed_level>current_level", "listed_level", "current_level"
            ),
        },
        alias="ratings",
        label="比较原值与峰值",
    ).candidate("先按对象类型求出各账户命中峰值，无匹配时沿用原等级。")


def _unmatched(p, b, a):
    if not (
        p.has("未命中|没命中|没上黑名单|未上榜")
        and p.has("账户总数|全部账户数|这批(?:资金)?账户的?户数")
        and p.has("余额合计|余额总额|余额总和")
        and p.has("(?:未命中|没上黑名单|未上榜).{0,6}(?:账户数|户数)")
        and p.has("按币种|每种币种|每个币种")
        and "不看到期" in p.ir.text
        and p.has("或|任[意一]")
        and not p.has(
            "同时|生效|限制场景|到期前|只算|状态|开户渠道|账户类型|仅列|升序|降序|总余额|(?:人民币|美元)|余额大于|低于|不含过期"
        )
    ):
        return
    risks = re.findall(
        r"风险等级(?:编码)?(?:为|是|等于|只看)([1-9]\d{0,2})级?(?:或|、|和)([1-9]\d{0,2})(?!\d|级?(?:、|或|和)\d)",
        p.text,
    )
    join = _list_join(p, b, a)
    if not join or len(risks) != 1 or risks[0][0] == risks[0][1]:
        return
    # 一户可以命中多条记录，先恢复到账户粒度，再统计币种总体及未命中子集。
    keys = {
        "ccy": f"a.{a['currency_code']}",
        "acct": f"a.{a['account_no']}",
        "cash": f"a.{a['balance']}",
    }
    hits = Layer(
        a,
        {**keys, "hit_count": f"COUNT(b.{b['target_id']})"},
        alias="a",
        joins=(join,),
        where=(f"a.{_flag(a, 'is_deleted')}=0", f"a.{a['risk_level']} IN ({','.join(risks[0])})"),
        group=tuple(keys.values()),
        label="按账户合并不同主体的名单命中",
    )
    return Layer(
        hits,
        {
            "ccy": "ccy",
            "total_accounts": "COUNT(*)",
            "unlisted": f"SUM({conditional('hit_count=0')})",
            "unlisted_amount": f"SUM({conditional('hit_count=0', 'cash')})",
        },
        alias="hits",
        group=("ccy",),
        label="先统计总体再统计未命中子集",
    ).candidate("分开核对用户和账号命中，按账户统计总数与未命中余额。")


def _account_analysis(p, c):
    ir = p.ir
    if not ir.condition("is_deleted") or p.has(
        "支付|交易|转账|手续费|状态|人民币|美元|外币|高风险|低风险|正常|冻结|正余额|余额大于|非零|另列|另外|指定|不含零|不算零|日期|不计零|负数|只看|只取|限于|不统计|绝对值|首行填0|前[两二三1-9]"
    ):
        return
    if not set(ir.dimensions) <= {"currency_code", "account_type", "open_channel"}:
        return
    if (
        "previous_delta" in ir.operations
        and ir.dimensions
        and p.has("资金账号|账户号")
        and p.has("每户|每个账户|逐户")
    ):
        desc = p.has("余额(?:从高到低|降序|从大到小)")
        asc = p.has("余额(?:从低到高|升序|从小到大)")
        if (
            asc == desc
            or not p.has("账号(?:从小到大|升序|小的在前)")
            or not p.has("NULL|留空")
            or not p.has("多出|少了|差距|差额|差了多少")
            or p.has("同档|并列|并排|账号降序|跳过|下一|按用户|持有人")
            or not re.search("上一名.{0,10}(?:比|减)|上一个账户.{0,6}减", ir.text)
        ):
            return
        if asc and p.has("多出"):
            return
        a = c.table("balance", "account_no", "is_deleted", *ir.dimensions)
        dims = {key: a[key] for key in ir.dimensions}
        value = a["balance"]
        order = (value + (" DESC" if desc else " ASC"), a["account_no"])
        previous = over(f"LAG({value})", tuple(dims.values()), order)
        return Layer(
            a,
            {
                **dims,
                "acct": a["account_no"],
                "amount": value,
                "delta_amount": f"{previous}-{value}",
            },
            where=(f"{_flag(a, 'is_deleted')}=0",),
            label="分区内按余额与账号取前值并计算差额",
        ).candidate("将前一户余额减去本户余额，每个分区的第一行保留空值。")
    if not ir.metrics or "group_baseline" not in ir.operations or not p.has("账户数|总户数|几户"):
        return
    metric = ir.metrics[0]
    if metric.field != "balance" or not p.has("差额|高出|多出|相差") or not p.has("整体|总体"):
        return
    if p.has("大于等于|小于等于|不低于|不高于|不超过|升序|降序|同时列出|同时给出|只要|账户总额"):
        return
    dims = tuple(k for k in ir.dimensions if k not in metric.partition)
    if len(dims) != 1 or not p.has("全部账户|所有账户|所有资金账户|全体账户"):
        return
    a = c.table("account_no", "is_deleted", metric.field, *ir.dimensions)
    keys = {k: a[k] for k in (*metric.partition, *dims)}
    val = a[metric.field]
    avg = over(f"AVG({val})", tuple(keys[k] for k in metric.partition))
    detail = Layer(
        a,
        {**keys, "amount": val, "baseline": avg},
        where=(f"{_flag(a, 'is_deleted')}=0",),
        label="在完整总体计算基准",
    )
    short = metric.comparison == "<"
    if short != bool(p.has("低于|小于")) or not p.has(
        "整体.{0,8}比.{0,8}高出|整体.{0,8}减|总体.{0,8}减|高于整体.{0,15}差额"
    ):
        return
    delta = "baseline-AVG(amount)" if short else "AVG(amount)-baseline"
    return Layer(
        detail,
        {**{k: k for k in keys}, "accounts": "COUNT(*)", "difference_amount": delta},
        alias="population",
        group=(*keys, "baseline"),
        having=(f"AVG(amount){metric.comparison}baseline",),
        label="分组均值与同一总体比较",
    ).candidate("总体按所有账户等权计算，在明细分组后比较均值并返回差额。")


def _score_list(p, c):
    ir = p.ir
    score = ir.condition("rfm_score")
    tickets = ir.condition("support_tickets")
    if not (
        score
        and tickets
        and len(ir.predicates) == 2
        and len(ir.outputs) == 3
        and p.has("工单(?:数|量)?(?:降序|从多到少|最多的放最前|多的在前)")
        and p.has("用户ID(?:升序|从小到大)")
        and not p.has(
            "流失|订单|日期|时间|最近|近[0-9]|另外|同时|或者|不含|平均|分组|总计|降序.{0,5}降序|升序.{0,5}升序|用户ID降序|工单数升序|[0-9]分(?:到|至|以下)|前[一二三四五六七八九十0-9]"
        )
    ):
        return
    names = {
        "用户ID": "user_id",
        "工单数": "support_tickets",
        "工单量": "support_tickets",
        "客服工单总数": "support_tickets",
        "客服工单数": "support_tickets",
        "RFM分数": "rfm_score",
        "RFM评分": "rfm_score",
    }
    fields = tuple(names.get(x) for x in ir.outputs)
    if set(fields) != {"user_id", "support_tickets", "rfm_score"}:
        return
    t = c.table(*fields)
    return Layer(
        t,
        {k: t[k] for k in fields},
        where=tuple(f"{t[b.field]}{b.op}{b.value}" for b in (score, tickets)),
        order=(t["support_tickets"] + " DESC", t["user_id"]),
        label="绑定画像字段和行级门槛",
    ).candidate("在用户画像的同一行检查评分与工单数量，按指定顺序列出用户。")


def _profile_mode(p, c, metric):
    if (
        not p.has("都列|并列.{0,5}(?:都|全|保留)|同样.{0,6}都")
        or not p.has("人数|用户数")
        or not p.has("流失标记|是否流失")
        or not p.has("零单也|包括零|含零|包含0|[零0]也|按[零0]单参与")
        or p.ir.predicates
        or p.has(
            "仅|只[看算要]|剔除|排除|不含|降序|升序|评分|工单|时间|金额|至少|超过|低于|近[0-9]+天内|平均"
        )
    ):
        return
    source = c.table(*metric.partition, metric.field, "user_id")
    cols = {key: _flag(source, key) for key in metric.partition}
    cols[metric.field] = source[metric.field]
    frequency = Layer(
        source,
        {**cols, "people": "COUNT(*)"},
        group=tuple(cols.values()),
        label="按分区和观察值统计频数",
    )
    return (
        Layer(
            frequency,
            {
                **{k: k for k in cols},
                "people": "people",
                "peak": over("MAX(people)", metric.partition),
            },
            alias="frequencies",
            label="求分区内最高频数",
        )
        .filter_rows("ranked_values", (*cols, "people"), "people=peak", label="保留并列众数")
        .candidate("先按取值计数，再按分区保留所有达到最高频数的取值。")
    )


def _fund_share(p, c, metric):
    ir = p.ir
    if (
        not ir.condition("is_deleted")
        or len(ir.predicates) != 1
        or (
            len(ir.outputs) != 4
            and not re.search(r"(?:给我|要有)[^。]+、[^。]+、[^。]+(?:和|、)[^。]+占", ir.text)
        )
        or len(ir.dimensions) != 2
        or ir.dimensions[0] != metric.partition[0]
        or ir.dimensions[1] not in ("risk_level", "account_type", "open_channel")
        or not p.has("分母.{0,5}[0零].{0,6}NULL")
        or not p.has("总额|总和|合计")
        or not p.has("(?:该|同|本)币种(?:的)?(?:全部|所有|总)")
        or p.has(
            "百分|升序|降序|只看|仅限|只算|美元|人民币|欧元|状态|高风险|低风险|大于|小于|超过|排除(?!已删)|[1-9]|另外|不含|全体币种|跨币种"
        )
    ):
        return
    t = c.table("balance", "frozen_balance", "is_deleted", *ir.dimensions)
    keys = {k: t[k] for k in ir.dimensions}
    funds = Layer(
        t,
        {**keys, metric.field: f"SUM({t['balance']}+{t['frozen_balance']})"},
        where=(f"{_flag(t, 'is_deleted')}=0",),
        group=tuple(keys.values()),
        label="按完整维度汇总复合指标",
    )
    return funds.with_share("by_class", metric.field, metric.partition).candidate(
        "分母只在指定分区内汇总，分母为零时返回空值。"
    )


def _profile_list(p, c):
    ir = p.ir
    churn = ir.condition("is_churned")
    bound = ir.condition("support_tickets")
    if not (
        churn
        and bound
        and p.has("用户ID")
        and p.has("事件日期")
        and p.has("工单数|工单量")
        and p.has("名单|列出|返回|列用户|给出|输出")
        and p.has("同一天|日期相同|同日")
        and not p.has(
            "非流失|剔除流失|忽略流失|人数|评分|订单|另外|百分|平均|空值|最近|过去|日期范围|合计|日期在|之前|之后|或者|不含|改为|同时|除外|仅限|排除已流失|跳过已流失|筛掉流失|不要流失"
        )
    ):
        return
    desc = p.has("日期(?:从近到远|从新到旧|降序)")
    asc = p.has("日期(?:从远到近|从旧到新|升序)")
    if desc == asc or not p.has("用户ID(?:从小到大|升序)") or p.has("用户ID降序"):
        return
    t = c.table("user_id", "event_date", "is_churned", "support_tickets")
    return Layer(
        t,
        {k: t[k] for k in ("user_id", "event_date", "support_tickets")},
        where=(
            f"{_flag(t, churn.field)}={churn.value}",
            f"{t[bound.field]}{bound.op}{bound.value}",
        ),
        order=(t["event_date"] + (" DESC" if desc else " ASC"), t["user_id"]),
        label="根据用户总体和工单边界筛选并稳定排序",
    ).candidate("按流失标志与工单边界共同筛选画像。")


def _profile(p: QueryPlan, catalog: Catalog) -> Candidate | None:
    has = p.has
    if has("订单表|账户|黑名单|交易|按天|本月|上月|上周|按周|指定|四舍五入|取整|百分|保留.{0,3}位"):
        return None
    if detail := _score_list(p, catalog):
        return detail
    if detail := _profile_list(p, catalog):
        return detail
    if (
        has("流失率")
        and has("月份|每月|年月")
        and has("事件日期|事件发生日期")
        and has("整体|总体|全体")
    ):
        if not (
            p.ratio
            and has("差值|差额|相差")
            and has("人数|用户数")
            and has("流失人数|流失用户数")
            and not has(
                "不(?:高于|低于|超过|大于|小于)|未超过|绝对值|累计|相对|同比|环比|工单|订单|评分|低于整体.{0,8}高于整体"
            )
        ):
            return None
        higher = has("高于|大于|超过")
        if higher == has("低于|小于") or not has("当月流失率减|月流失率减|月度流失率减"):
            return None
        t = catalog.table("is_churned", "event_date", "user_id")
        month = f"SUBSTR({t['event_date']},1,7)"
        lost = _flag(t, "is_churned")
        sql = (
            f"WITH monthly AS (SELECT {month} AS ym, COUNT(*) AS n, SUM({lost}) AS lost_n FROM {t} GROUP BY {month}), "
            "population AS (SELECT ym,n,lost_n,1.0*lost_n/n AS rate_m, "
            "1.0*SUM(lost_n) OVER ()/SUM(n) OVER () AS rate_all FROM monthly) "
            f"SELECT ym,n,lost_n,rate_m-rate_all AS gap_value FROM population WHERE rate_m{'>' if higher else '<'}rate_all"
        )
        return Candidate(
            sql,
            "按人数加权计算整体流失率，在外层比较月度与整体。",
            4,
            ("按月统计人数", "按全体人数计算比率", "比较并输出差值"),
        )
    if not (has("工单") and has("30天|三十天") and has("下单|订单")):
        return None
    t = catalog.table("user_id", "orders_30d", "support_tickets")
    if bucket := next((w for w in p.windows if w.operation == "bucket"), None):
        return _quantiles(p, t, bucket)
    uid, n, tickets = t["user_id"], t["orders_30d"], t["support_tickets"]
    if p.ratio and has("流失用户|流失客户") and has("工单(?:总数|总量|合计)") and has("分组|分档"):
        if has("未流失|人数|用户数|不流失|非流失|工单数和|流失.{0,5}工单数、|评分|另外|另列"):
            return None
        if has("没有工单就不列|总数大于0|无工单不列|只列有工单"):
            return _Measure(n, tickets, f"{_flag(t, 'is_churned')}=1", True).share(t)
    if (
        not has("用户ID")
        or not has("提过|提交过|有过|至少.{0,4}工单")
        or not has("升序|从小到大")
        or has(
            r"人数|流失|用户ID降序|不含工单|至少(?:[1-9]\d+|[2-9两三四五六七八九十]).{0,2}工单|超过.{1,3}工单|工单为零|不超过.{0,2}工单"
        )
    ):
        return None
    if has("RFM|评分") and has("下单次数.{0,6}(?:多到少|高到低|降序)") and has("同|一样"):
        limits = re.search(r"(?:评分|分数)(?:在|介于)?(\d{1,4})分?(?:到|至|和)(\d{1,4})分?", p.text)
        if not limits or has("没有|没提|工单量|工单数|不曾|最低|最高"):
            return None
        lo, hi = map(int, limits.groups())
        if lo >= hi or not has(rf"(?<!不)含{lo}分?[,、]") or not has(rf"不含{hi}分?(?:[,。]|$)"):
            return None
        score = t["rfm_score"]
        fields = f"{uid},{score},{n}"
        cond = f"{score}>={lo} AND {score}<{hi}"
        order = n
    elif has("工单(?:量|数)?(?:从高到低|最多|降序|多的)") and not has("评分|RFM|工单少的|不提过"):
        excluded = re.search(
            r"(?:下过|下单|下了)([一二两三四五六七八九]|[1-9]\d{0,3})(?:次|单)(?:或更多|以上)(?:的)?(?:也)?(?:不用|不要|排除)",
            p.text,
        )
        if excluded:
            bound = excluded[1].replace("两", "二")
            limit = (int(bound) if bound.isdigit() else "零一二三四五六七八九".index(bound)) - 1
            if not has("没提过.{0,3}工单的?(?:也)?不用|至少[一1]张工单|(?<!没)提过工单"):
                return None
        elif has("只下[一1]单.{0,4}(?:没下单|没有下单|零单)"):
            limit = 1
        else:
            return None
        fields = f"{uid},{n},{tickets}"
        cond = f"{n}<={limit}"
        order = tickets
    else:
        return None
    return Candidate(
        f"SELECT {fields} FROM {t} WHERE {tickets}>0 AND {cond} ORDER BY {order} DESC,{uid} ASC",
        "按工单和下单资格筛选用户，保留区间端点与同值排序。",
        3,
        ("逐用户筛选", "按业务优先级排序"),
    )


def _membership(p: QueryPlan, c: Catalog) -> Candidate | None:
    """名单对象类型决定关联键，命中标志和被命中的账户数具有不同粒度。"""
    has = p.has
    b = c.table("target_type", "target_id", "is_deleted", "risk_level")
    if has("每天|逐日|自然日") and not has("用户ID|资金账号"):
        return _frequency(p, b)
    kind, key, deleted = b["target_type"], b["target_id"], _flag(b, "is_deleted")
    if has("录入人|经手人") and has("到期时间") and not has("账户|账号|持有人"):
        denied = re.search(r"对象类型(?:编码)?(?:为|是|等于)([0-9]{1,3})的?", p.text)
        if (
            denied
            and has("(?:注明|填|标明|写明|有)了?到期时间.{0,10}(?:筛掉|排除|剔除)")
            and has("记录数|条数")
            and has("最大|最高")
            and not has("没[有填]|未填|没有注明|未注明|不是|未删|场景|过期")
        ):
            op = b["create_operator"]
            return Candidate(
                f"SELECT {op},COUNT(*) AS n,MAX({b['risk_level']}) AS peak_level "
                f"FROM {b} WHERE {deleted}=0 AND {kind}<>{denied[1]} AND {b['expire_time']} IS NULL GROUP BY {op}",
                "将并列排除项逐一取反后汇总。",
                3,
                ("逐项排除", "按录入人汇总"),
            )
        return None
    if not (
        has("账户")
        and has("用户ID")
        and has("资金账号")
        and has("对象ID")
        and has("双方|两边|两表|账户和黑名单|黑名单和账户|两张表|账户和名单|名单和账户")
    ):
        return None
    a = c.table("account_no", "user_id", "balance", "is_deleted")
    if has("最高|最大") and has("风险等级"):
        return _match_severity(p, b, a)
    if unmatched := _unmatched(p, b, a):
        return unmatched
    acct = a["account_no"]
    uid = a["user_id"]
    active = f"a.{_flag(a, 'is_deleted')}=0"
    if (
        has("录入人")
        and has("不同|去重")
        and has("可用余额大于[0零]")
        and p.keep_empty
        and not has("到期|过期|按渠道")
    ):
        left = re.search(r"类型(?:编码)?([0-9]{1,3}).{0,12}用户ID", p.text)
        right = re.search(r"类型(?:编码)?([0-9]{1,3}).{0,12}资金账号", p.text)
        if not left or not right or left[1] == right[1]:
            return None
        op = b["create_operator"]
        sql = (
            f"SELECT b.{op},COUNT(DISTINCT a.{acct}) AS covered, "
            f"COUNT(DISTINCT CASE WHEN a.{a['balance']}>0 THEN a.{acct} END) AS funded "
            f"FROM {b} b LEFT JOIN {a} a ON {active} AND "
            f"((b.{kind}={left[1]} AND b.{key}=a.{uid}) OR (b.{kind}={right[1]} AND b.{key}=a.{acct})) "
            f"WHERE b.{deleted}=0 AND b.{kind} IN ({left[1]},{right[1]}) GROUP BY b.{op}"
        )
        return Candidate(
            sql,
            "按对象类型分别匹配持有人和账号，对命中账号去重，保留无匹配的录入人。",
            3,
            ("主体按类型关联", "按条件去重"),
        )
    if (
        has("开户渠道")
        and has("通过数|通过账户数")
        and has("通过比例|通过率")
        and has("不看.{0,2}到期时间")
        and has("总数")
        and not has("或|任意一个|余额|仍生效|过期")
    ):
        left = re.search(r"用户ID(?:没|未|没有)命中对象类型(?:编码)?为([0-9]{1,3})", p.text)
        right = re.search(
            r"资金账号(?:也)?(?:没|未|没有)命中对象类型(?:编码)?为([0-9]{1,3})", p.text
        )
        if not left or not right or left[1] == right[1]:
            return None
        channel = a["open_channel"]
        sql = (
            f"WITH eligible AS (SELECT a.{channel} AS source_channel,CASE WHEN EXISTS (SELECT 1 FROM {b} b "
            f"WHERE b.{deleted}=0 AND ((b.{kind}={left[1]} AND b.{key}=a.{uid}) OR "
            f"(b.{kind}={right[1]} AND b.{key}=a.{acct}))) THEN 0 ELSE 1 END AS passes FROM {a} a WHERE {active}) "
            "SELECT source_channel,COUNT(*) AS n,SUM(passes) AS passed_n,1.0*SUM(passes)/COUNT(*) AS fraction "
            "FROM eligible GROUP BY source_channel"
        )
        return Candidate(
            sql,
            "分别核对持有人和账号，两者均未命中才通过。",
            4,
            ("按账户取存在性标志", "按渠道计算通过率"),
        )
    return None


def _coverage(p: QueryPlan, a: Relation) -> Candidate | None:
    has = p.has
    if (
        not has("至少|达到|达标|覆盖")
        or not has("总额为正|总额大于[0零]|(?:跳过|排除).{0,6}(?:总和|总额)不为正")
        or not has("先选.{0,6}账号小|账号升序|账号从小到大")
        or not has("从高到低|从大到小|余额降序|从余额最多")
        or has(
            "不超过|不能超过|不高于|至多|(?<!余额)最多|不含|同额全部|不包括|风险|按渠道|总收入|跳过(?!可用余额总和不为正)"
        )
    ):
        return None
    percents = {int(n) for n in re.findall(r"(?<![.\d])([1-9]\d?)%", p.text)}
    percents.update(
        "零一二三四五六七八九".index(n) * 10 for n in re.findall("([一二三四五六七八九])成", p.text)
    )
    if len(percents) != 1 or not has(
        "最后.{0,10}也要|包括.{0,5}达标|含达标|(?:达到|超过).{0,10}(?:那户|该户|那一户)算在内"
    ):
        return None
    pct = percents.pop()
    unit, key, balance = a["currency_code"], a["account_no"], a["balance"]
    sql = (
        f"WITH running AS (SELECT {unit},{key},{balance},SUM({balance}) OVER (PARTITION BY {unit}) AS funds, "
        f"SUM({balance}) OVER (PARTITION BY {unit} ORDER BY {balance} DESC,{key} ASC "
        f"ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS covered FROM {a} WHERE {_flag(a, 'is_deleted')}=0) "
        f"SELECT {unit},{key},{balance},covered FROM running WHERE funds>0 AND (covered-{balance})*100 < funds*{pct}"
    )
    return Candidate(
        sql,
        "按累计前的余额进度判定入选资格，保留首次达标的账户。",
        4,
        ("分币种计算总额", "逐户累加", "保留达标前缀"),
    )


def build(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    if catalog.dialect not in ("mysql", "sqlite"):
        return None
    has = plan.has
    if has(
        "流水|转账|充值|提现|手续费|按天|按月度|指定日期|按周|昨天|四舍五入|保留.{0,3}位|保留已删|不排除|不剔除|(?:前|后)[一二三四五六七八九十0-9]+(?:行|名|条)|降序排列后"
    ):
        return None
    if has("工单|黑名单"):
        from .account_cohorts import build as cohort

        if candidate := cohort(plan, catalog):
            return candidate
    for metric in plan.ir.metrics:
        if metric.operation == "mode":
            return _profile_mode(plan, catalog, metric)
        if metric.operation == "share":
            return _fund_share(plan, catalog, metric)
    if has("工单|用户画像|流失率"):
        return _profile(plan, catalog)
    if not (plan.ir.condition("is_deleted") or has("去掉已删|剔除已删|没有删除|已删.{0,30}筛掉")):
        return None
    if has("黑名单|名单记录"):
        if (
            has("各场景|每个限制场景|每种限制场景|按限制场景|每个场景")
            and has("最高|最大")
            and has("风险等级")
            and has("对象类型")
            and has("对象ID")
            and has("并列.{0,6}(?:全|都|保留)|最高.{0,8}多条.{0,4}(?:都留|全留|都保留)")
            and not has("到期|账号|过期|用户类|最低|仅限|指定|按时间|只取")
        ):
            b = catalog.table("block_scene", "risk_level", "target_id", "target_type", "is_deleted")
            return _pick(
                b,
                [b["block_scene"]],
                [b["target_type"], b["target_id"], b["risk_level"]],
                [b["risk_level"] + " DESC"],
                True,
            )
        return _membership(plan, catalog)
    if not (has("账户") and has("余额")) or has(
        "冻结|近[0-9]|最近|美元|港币|外币|交易|负余额|记录时间"
    ):
        return None
    if analytic := _account_analysis(plan, catalog):
        return analytic
    if has("中位数|中位值|补足|补到|补齐|补款"):
        return _distribution(plan, catalog)
    a = catalog.table(
        "balance", "open_channel", "account_no", "currency_code", "risk_level", "is_deleted"
    )
    if has("累计|逐户") and has("币种") and has("覆盖|达到") and not has("渠道|状态正常|人民币"):
        return _coverage(plan, a)
    if not has("开户渠道"):
        return None
    if (
        has("风险等级.{0,6}最高")
        and has("可用余额.{0,3}最大")
        and has("账号.{0,3}最小")
        and has("每种币种|按币种|每个币种")
        and has("一个账户|一个账号|一个资金账户|挑一|选一")
        and not has("状态|人民币|保留并列|列出余额|余额、|类型|低风险|高风险账户")
    ):
        return _pick(
            a,
            [a["open_channel"], a["currency_code"]],
            [a["account_no"], a["risk_level"]],
            [a["risk_level"] + " DESC", a["balance"] + " DESC", a["account_no"] + " ASC"],
            False,
        )
    levels = set(re.findall(r"([低中高])风险", plan.text))
    if (
        plan.ratio
        and len(levels) == 1
        and has("人民币|CNY")
        and has("正常")
        and has("小数")
        and has("合计|总额|余额总和")
        and has("(?:分母|合计|总额).{0,5}[0零].{0,8}(?:空|NULL)")
        and not has(
            "(?:非|不是|不属于|除去|剔除|非属)[低中高]风险|只看.{0,4}风险|排除.{0,4}风险|分子也|单列|另列|分子金额|账户数|用户数|户数|开户日期|百分|排序|升序|降序|非正常|不正常|不含|账户类型|分渠道和"
        )
        and not re.search(
            r"[高中低]风险.{0,8}余额(?:小计|合计|总额)?[、,].{0,8}(?:占比|比例)", plan.text
        )
    ):
        level = a.code("risk_level", levels.pop())
        status = a.code("account_status", "正常")
        where = f"{_flag(a, 'is_deleted')}=0 AND {a['account_status']}={status} AND {a['currency_code']}='CNY'"
        return _Measure(a["open_channel"], a["balance"], f"{a['risk_level']}={level}", False).share(
            a, where
        )
    return None
