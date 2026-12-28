"""从有明确输出清单的单表问题编译维度、子集和可加指标。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .account_candidates import _flag
from .relational import Layer, conditional

_KEYS = {
    "月份": "event_date",
    "年月": "event_date",
    "事件月份": "event_date",
    "事件年月": "event_date",
    "事件日期": "event_date",
    "是否流失": "is_churned",
    "流失标志": "is_churned",
    "流失标记": "is_churned",
    "近30天订单数": "orders_30d",
    "近30天下单次数": "orders_30d",
    "币种": "currency_code",
    "币种代码": "currency_code",
    "开户渠道": "open_channel",
    "账户类型": "account_type",
    "风险等级": "risk_level",
    "账户状态": "account_status",
    "对象类型": "target_type",
    "限制场景": "block_scene",
    "录入人": "create_operator",
}
_VALUES = {
    "工单": "support_tickets",
    "近30天订单": "orders_30d",
    "近30天下单": "orders_30d",
    "RFM评分": "rfm_score",
    "可用余额": "balance",
    "冻结余额": "frozen_balance",
    "风险等级": "risk_level",
}
_AGG = [
    ("平均|人均|户均|均值", "AVG"),
    ("最高|最大", "MAX"),
    ("最低|最小", "MIN"),
    ("合计|总和|之和|总额|总数|总量|累计|汇总", "SUM"),
]


@dataclass(frozen=True, slots=True)
class Measure:
    aggregate: str
    field: str = ""
    status: int | None = None
    fraction: bool = False

    def sql(self, source):
        val = source[self.field] if self.field else "1"
        if self.status is not None:
            flag = _flag(source, "is_churned")
            expr = conditional(
                f"{flag}={self.status}", val, "0" if self.aggregate == "SUM" else "NULL"
            )
        else:
            expr = val
        if self.aggregate == "COUNT":
            return f"COUNT(DISTINCT {val})" if self.field else "COUNT(*)"
        agg = f"{self.aggregate}({expr})"
        if self.fraction:
            den = f"SUM({val})" if self.field else "COUNT(*)"
            return f"1.0*{agg}/NULLIF({den},0)"
        return agg


def _measure(label):
    term = re.sub("^(?:其中|组内|该组|该月|当月|该类)", "", label)
    if term in ("流失率", "用户流失率", "流失占比", "流失用户占比", "流失人数占比"):
        return Measure("SUM", status=1, fraction=True)
    status = None
    if match := re.match("(未流失|已流失|流失)(?:用户|客户)?的?", term):
        status = int(match[1] != "未流失")
        term = term[match.end() :] or "人数"
    if re.fullmatch(
        "(?:全部|所有)?(?:用户总?数|总?人数|账户总?数|总?户数|记录总?数|总?条数|总笔数|客户总?数|数|户数)",
        term,
    ):
        return Measure("SUM" if status is not None else "COUNT", status=status)
    if re.fullmatch("(?:不同|去重)(?:用户|持有人|用户ID)(?:数|人数|数量)", term) and status is None:
        return Measure("COUNT", "user_id")
    if re.fullmatch("(?:不同|去重)(?:对象ID|对象)数", term) and status is None:
        return Measure("COUNT", "target_id")
    fields = [(name, k) for name, k in _VALUES.items() if name in term]
    if len(fields) != 1:
        return
    name, key = fields[0]
    ratio = term.endswith(("占比", "份额", "比重"))
    if ratio and status is None:
        return
    agg = [op for word, op in _AGG if re.search(word, term)]
    if ratio and not agg:
        agg = ["SUM"]
    if len(agg) != 1 or (ratio and agg != ["SUM"]):
        return
    rest = term.replace(name, "")
    if re.sub(
        "平均|人均|户均|均值|最高|最大|最小|最低|合计|总和|之和|总额|总数|总量|累计|汇总|占比|份额|比重|客服|用户|数量|个数|次数|数|的|值",
        "",
        rest,
    ):
        return
    return Measure(agg[0], key, status, ratio)


def compile_summary(plan, catalog):
    ir = plan.ir
    if catalog.dialect not in ("mysql", "sqlite") or not 2 <= len(ir.outputs) <= 7:
        return
    text = ir.text
    if not re.search("每(?:个|类|种|月|一)|各|按", text):
        return
    if re.search(
        "只看|只留|只算|只统计|只有|仅|除了|排除(?!已删)|筛选|剔除(?!已删)|至少|大于|小于|超过|高于|低于|不足|不少|等于|以上|以下|非零|为正|正数|[><=]|百分|保留.{0,3}位|四舍五入|排序|升序|降序|最近|过期|到期|有效|支付|人民币|美元|正常|高风险|低风险|中风险|不含|无需|不计|(?:不要|不算|不列)(?!已删)|去掉|限于|只返回|只列|有过|单独|过滤|没有|为[0-9]|为零|为空|大到小|小到大|另外|还要|同时|前[一二两三四0-9]|交易|流水|转账|指定|前三|每周|日期范围|本月|今年|去年|上月|上周|本周|昨天|今天|上个|本季|本年|截至|之前|之后|上个|从早到晚|从晚到早|有(?:过|了)?(?:客服)?工单|正余额|未下单|下过单|没有|无工单|已下单",
        text,
    ):
        return
    if re.search("[0-9]", text.replace("30天", "")):
        return
    dims = []
    metrics = []
    for label in ir.outputs:
        field = _KEYS.get(re.sub(r"编码$|\(YYYY-MM\)$", "", label, flags=re.I))
        if not metrics and field:
            dims.append(field)
        elif item := _measure(label):
            metrics.append(item)
        else:
            return
    if not metrics or not dims or len(set(dims)) != len(dims):
        return
    if any(x.aggregate == "SUM" and x.field in ("rfm_score", "risk_level") for x in metrics):
        return
    if any(x.fraction and x.field for x in metrics) and "工单" not in text:
        return
    if re.search("黑名单|名单记录", text):
        if not ir.condition("is_deleted") or re.search("账户|资金|余额|用户", text):
            return
        src = catalog.table("target_id", "target_type", "create_operator", "is_deleted")
    elif re.search("账户|余额|开户", text):
        if not ir.condition("is_deleted") or re.search("工单|流失|评分|用户画像|名单", text):
            return
        if re.search("人均|用户平均|客户平均", text):
            return
        # 账户与用户是一对多。用户计数需要绑定持有人，不可沿用账户行数。
        for i, label in enumerate(ir.outputs[len(dims) :]):
            if metrics[i].aggregate == "COUNT" and re.search("用户|人数|客户", label):
                metrics[i] = Measure("COUNT", "user_id")
        src = catalog.table("account_no", "balance", "is_deleted")
    elif re.search("工单|评分|流失|画像", text):
        if re.search("未流失(?:用户|客户)中|流失(?:用户|客户)中|有订单|零单|下过|已删", text):
            return
        if (
            "流失" in text
            and "is_churned" not in dims
            and not any(x.status is not None for x in metrics)
        ):
            return
        src = catalog.table("orders_30d", "user_id", "support_tickets")
    else:
        return
    if set(ir.dimensions) - set(dims) - {m.field for m in metrics}:
        return
    if any(pred.field != "is_deleted" for pred in ir.predicates):
        return
    keys = {k: src[k] for k in dims}
    if "event_date" in keys and "month" in ir.operations:
        keys["event_date"] = f"SUBSTR({keys['event_date']},1,7)"
    where = (f"{_flag(src, 'is_deleted')}=0",) if ir.condition("is_deleted") else ()
    return Layer(
        src,
        {**keys, **{f"metric_{i}": m.sql(src) for i, m in enumerate(metrics)}},
        where=where,
        group=tuple(keys.values()),
        label="按输出清单绑定分组和各自的度量",
    ).candidate("区分实体行数、去重计数和预先记录的指标值，分母保留完整分组。")
