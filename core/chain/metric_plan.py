"""选择可相加的指标和统计日期。仅在列归属与粒度都有依据时推荐日汇总。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .output_plan import decimal_requested
from .semantic_terms import semantic_text


@dataclass(frozen=True, slots=True)
class MetricPlan:
    decimal_ratio: bool = False
    after_first_day: bool = False

    def guidance(self, daily_source: bool) -> list[str]:
        notes = []
        if self.decimal_ratio:
            notes.append(
                "按小数返回合计之比，先在组内分别求和，用 1.0 * SUM(分子列) / NULLIF(SUM(分母列), 0) "
                "确保小数除法，不对各行比率求平均，不乘百分数系数。"
            )
        if self.after_first_day:
            notes.append(
                "排除首个下单日整天，按用户分组。下单天数统计实际下单的不同日期，不计算日期间隔。"
                + (
                    "优先使用同时具有用户、统计日、首单日期和当日订单数、当日支付金额的日汇总表。"
                    "筛选统计日严格大于首单日期且当日订单数为正，按用户取 COUNT(DISTINCT 统计日)，"
                    "分别 SUM 当日订单数和当日支付金额。不能使用历史累计值。"
                    if daily_source
                    else "先在每个用户内确定首个下单日期，再筛选其后的下单日并汇总。"
                )
            )
        return notes


def metric_plan(question: str) -> MetricPlan:
    if not question or re.search(r"已有\s*SQL|\b(?:select|with)\b", question, re.I):
        return MetricPlan()
    q = semantic_text(question)

    def has(pattern):
        return bool(re.search(pattern, q))

    return MetricPlan(
        decimal_ratio=(
            has(
                r"(?:总和|之和|合计|总额|总量|总数)(?:再)?(?:除以|/|与|和|比)[^,。;]{1,14}(?:总和|之和|合计|总额|总量|总数)"
            )
            and has(r"除以|/|之比|比值|比率|费率|占比")
            and decimal_requested(q)
            and not has(r"不(?:用|要|按|以|求|算)(?:计算|统计)?(?:合计|比率|费率|总额|总和)|逐笔|逐行")
        ),
        after_first_day=(
            has(r"用户|买家|顾客|客户")
            and has(
                r"(?:排除|剔除|去掉|不含|不包括|除去)(?:每(?:个|位)?(?:用户|买家|顾客|客户)的?)?(?:首(?:个|次)?下单日|首单日|第一次下单当天)"
            )
            and has(r"下单(?:的)?天数|有订单的天数|多少天下单|下单(?:了)?几天")
            and has(r"订单(?:总)?数|订单量")
            and has(r"支付(?:总)?金额|实付金额|支付总额")
            and not has(
                r"不排除|不剔除|不去掉|无需|不必|保留首|包括首|仅首|退款|订单明细|逐笔|城市|商品|类目|支付状态|成功订单|已支付订单"
            )
        ),
    )


def daily_order_source(catalog: dict) -> str | None:
    """同表覆盖五个角色，存在其他分组键、重名指标或多候选时不推断。"""
    candidates = []
    for name, columns in catalog.items():
        keys = [k for k in columns if k.lower().endswith(("_id", "_key", "_no", "_code"))]
        if len(keys) != 1:
            continue
        labels = {k: (v.get("column_comment") or "").strip() for k, v in columns.items()}
        key = keys[0]
        if not (
            re.fullmatch(r"(用户|客户|买家|顾客)(ID|编号|标识)", labels[key], re.I)
            or key.lower() in {"user_id", "buyer_id", "customer_id"}
        ):
            continue
        roles = [
            [
                k
                for k, label in labels.items()
                if k.lower() in {"dt", "stat_date", "biz_date"} or label == "统计日期"
            ],
            [k for k, label in labels.items() if re.fullmatch(r"首(?:单|次下单)日期", label)],
            [
                k
                for k, label in labels.items()
                if re.fullmatch(r"(?:当日|当天|日)订单(?:数|量)", label)
            ],
            [
                k
                for k, label in labels.items()
                if re.fullmatch(r"(?:当日|当天|日)(?:支付|实付)金额", label)
            ],
        ]
        if any(len(r) != 1 for r in roles) or len({key, *(r[0] for r in roles)}) != 5:
            continue
        if all(
            re.match(
                r"^(?:(?:tiny|small|medium|big)?int(?:eger)?|decimal|numeric|double|float)\b",
                columns[r[0]].get("column_type") or "",
                re.I,
            )
            for r in roles[-2:]
        ):
            candidates.append(name)
    return candidates[0] if len(candidates) == 1 else None
