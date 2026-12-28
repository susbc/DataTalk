"""把明确要求合计的计数指标与可见字段对齐。仅匹配数量，不累加比率、均值或人数。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import re
import unicodedata

# 无字段注释时使用业务名词，不根据 ID、日期或金额字段推断已累计的数量。
_NOUNS = {
    "order": "订单",
    "support_ticket": "工单",
    "ticket": "工单",
    "visit": "访问",
    "login": "登录",
    "complaint": "投诉",
    "click": "点击",
    "view": "浏览",
    "booking": "预约",
    "return": "退货",
}
_NUMERIC = re.compile(
    r"(?:(?:tiny|small|medium|big)?int(?:eger)?|decimal|numeric|number|long)\b", re.I
)
_WINDOW = re.compile(r"(?:最近|近|过去)([1-9]\d{0,4})[天日]")


@dataclass(frozen=True)
class StoredCount:
    label: str
    days: str
    positive: bool = False


def _counter(field):
    if not _NUMERIC.match(field.get("column_type") or "") or field.get("is_primary_key"):
        return None
    name = (field.get("column_name") or "").lower()
    suffix = re.search(r"_(\d{1,5})d$", name)
    stem = name[: suffix.start()] if suffix else name
    days = suffix[1] if suffix else ""
    comment = re.sub(r"\s+", "", field.get("column_comment") or "")
    if comment:
        # 有注释时不允许词典覆盖冲突的元数据。
        hit = re.fullmatch(
            r"(?:(?:近|过去|最近)(\d+)[天日])?([一-鿿]{2,10}?)(?:的)?(?:总数|数量|次数|笔数|单数|数|总量)",
            comment,
        )
        if (
            not hit
            or (hit[1] and days and hit[1] != days)
            or re.search(r"去重|人数|金额|平均|不同|余额|评分|最大|最小", comment)
        ):
            return None
        return StoredCount(hit[2], days or hit[1] or "")
    if not (days or stem.endswith(("s", "_cnt", "_count"))):
        return None
    label = _NOUNS.get(re.sub(r"_(?:count|cnt)$", "", stem).removesuffix("s"))
    return StoredCount(label, days) if label else None


def _required(q, metric):
    """只将同时成立且限定人群的行为转为正数条件。输出项、可选或否定行为不能推断。"""
    if re.search(
        r"或|无论|不限|任一|其中|分别统计|比例|至少|至多|超过|大于|小于|[><=]|[没不无未非否]", q
    ):
        return False
    cohort = re.search(
        r"(?:在|只(?:看|统计|要)|仅(?:看|统计))([^,。;]{2,52}?)的(?:用户|客户|会员|账户|商家|买家|顾客)",
        q,
    )
    if not cohort:
        return False
    stem = re.escape(metric.label)
    action = (
        rf"(?:有过?|发生过|提交过|创建过|产生过|发起过)(?:客服|服务)?{stem}|{stem}(?:过|数为正)"
    )
    if metric.label == "订单":
        action += r"|下过单|有下单|曾下单"
    if metric.days:
        action = rf"(?:最近|近|过去){metric.days}[天日](?:内)?(?:{action})"
    return bool(re.search(action, cohort[1]))


def stored_totals(question, columns):
    """排除多窗口、逐日明细和歧义列。按元数据匹配问句明确点出的分组合计。"""
    q = re.sub(r"\s+", "", unicodedata.normalize("NFKC", question or ""))
    if (
        not re.search(r"分组|每组|各组|按[^,。;]{1,16}(?:汇总|统计|合计)", q)
        or not re.search(r"合计|总数|总量|总次数|总笔数|之和|求和", q)
        or re.search(
            r"已有SQL|逐日|按日|按天|每天|每日|逐笔|明细|去重|不重复|快照|重算|"
            r"不(?:用|需要|要|含|算|计|统计|求和|累加|做|必)|无[需须]|排除|而非|占比|人均|平均|"
            r"近[一二三四五六七八九十0-9]*个?[周月年]|过去.{0,5}[周月年]|"
            r"已?退款订单|已?支付订单|已?取消订单|成功订单|失败订单|完成订单|有效订单|已关闭工单",
            q,
            re.I,
        )
    ):
        return {}
    periods = set(_WINDOW.findall(q))
    if len(periods) > 1:
        return {}
    matches = defaultdict(list)
    for field in columns:
        table, name = field.get("table_name"), field.get("column_name")
        if not table or not name:
            continue
        metric = _counter(field)
        if not metric or (metric.days and metric.days not in periods):
            continue
        noun = re.escape(metric.label)
        total = rf"{noun}(?:的)?(?:次数|笔数|数量|数)?(?:合计|总数|总量|总次数|总笔数|之和|求和)"
        if not re.search(total + r"(?=$|[,、。;!?]|和|及|与|以及|并)", q):
            continue
        # 时间窗必须落在指标本身；不能把另一个指标的期限借给本列。
        period = re.search(_WINDOW.pattern + rf"(?:内)?(?:的)?(?:客服)?{total}", q)
        if (period[1] if period else "") != metric.days:
            return {}
        matches[metric.label].append(
            ((table, name), StoredCount(metric.label, metric.days, _required(q, metric)))
        )
    if any(len(rows) != 1 for rows in matches.values()):
        return {}
    fields = dict(rows[0] for rows in matches.values())
    if len({owner for owner, _ in fields}) != 1:
        return {}
    if periods and not any(metric.days for metric in fields.values()):
        return {}
    return fields
