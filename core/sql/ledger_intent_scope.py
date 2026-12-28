"""由显式结果列确定流水粒度。列里的子集、分母、时间窗不能变成全局筛选。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .ledger_steps_scope import (
    ACCT,
    MAIN,
    N,
    SEPARATOR,
    TICKET,
    TOTAL,
    UNIT,
    Request,
    _OUTPUT,
    require,
)
from .transaction_metrics import _AGGREGATIONS, _DIMENSIONS

FEE = r"(?:交易)?手续费(?:金额)?"
PAID = rf"(?:收费|正手续费|(?:收取?|支付|付)[了过]?手续费|{FEE}(?:为正数?|(?:大于|>)[0零]))"
FREE = rf"(?:免收?手续费|没收手续费|未收手续费|零手续费|{FEE}(?:等于|为|=)[0零])"
BATCH = r"(?:订单|对账)?批次号"
RATIO = r"(?:小数)?(?:比例|比率|占比|比重)"
MEAN_BALANCE = r"平均(?:可用)?余额"
EVER = r"(?:曾经?|有过?)?成功(?:交易|流水)?过?"
NEVER = r"(?:从未|从没|没有)成功(?:交易|流水)?过?"
_DISTINCT = r"(?:不同的?|去重的?)"
_ACCOUNTS = rf"{_DISTINCT}{ACCT}(?:总数|数量|数)"
_KIND = r"(?:交易|业务)?类型(?:编码|代码)?"
_VALUE = {"principal": MAIN, "fee_value": FEE}
RAW = {"principal": "trans_amount", "fee_value": "fee_amount"}
# 每个数值列可单独选择聚合函数；窗口与分组复用同一个数值表达式。
AGGREGATES = {
    f"{op.lower()}_{key}": (op, field) for key, field in RAW.items() for op in _AGGREGATIONS
}
DIMENSIONS = {
    "method": r"(?:支付)?渠道(?:名|名称)?",
    "unit_key": UNIT,
    "kind": _KIND,
    "acct": ACCT,
    "origin": r"开户渠道(?:名|名称)?",
    "owner_unit": r"账户币种",
    "risk": r"(?:[付收]款(?:方|账户)的?)?(?:风险)?等级(?:编码|代码)?",
    "trade_day": r"(?:选中|交易|创建|流水)?日期|自然日",
}
# 分母按同类型、同币种等范围进行二次汇总，不能在分组层读取单笔金额。
SAME = {
    "kind": r"同(?:一)?(?:交易)?类型",
    "unit_key": r"同(?:一)?(?:交易)?币种",
    "acct": rf"同一?{ACCT}",
}
_DENOMINATOR = "(?:" + "|".join(SAME.values()) + r")"
SHARES = {key + "_share": "sum_" + key for key in _VALUE}
_ROLL = rf"(?:这|最近|近)({N})笔的?"
_LABELS = {
    **DIMENSIONS,
    **_VALUE,
    "event_no": TICKET,
    "batch_no": BATCH,
    "event_count": r"(?:当天|样本|参与|该类型的?)?(?:成功的?)?(?:交易|流水)?(?:总)?(?:笔数|次数)",
    "acct_count": rf"(?:成功(?:交易|流水)的?)?{_ACCOUNTS}|当天(?:成功)?(?:{_DISTINCT})?{ACCT}数",
    "paid_accounts": rf"(?:其中)?{PAID}的?{_ACCOUNTS}",
    "free_accounts": rf"(?:其中)?{FREE}的?{_ACCOUNTS}",
    "mean_rate": r"(?:用小数表示的)?平均(?:单笔)?(?:手续)?费率",
    "present_avg": EVER + "的?" + MEAN_BALANCE,
    "absent_avg": NEVER + "的?" + MEAN_BALANCE,
    "both_avg": r"(?:两|2)组(?:各自|分别)的?" + MEAN_BALANCE,
    "listed": r"(?:其中)?(?:涉及|命中)黑名单的?(?:交易|流水)?笔数",
    "listed_share": rf"(?:后者|(?:涉及|命中)黑名单的?(?:交易)?笔数)(?:占(?:交易)?总笔数的?){RATIO}",
}
for side, role in (("付", "payer"), ("收", "recipient")):
    _LABELS[role + "_users"] = rf"{_DISTINCT}{side}款(?:方|人)(?:用户(?:ID)?)?数"
    _LABELS[role + "_accounts"] = rf"{_DISTINCT}{side}款(?:方|人)?(?:资金)?账号数"
for key, term in _VALUE.items():
    _LABELS[key + "_share"] = (
        rf"(?:它|本渠道(?:的)?{term}(?:{TOTAL})?)占(?:{_DENOMINATOR}){{1,3}}"
        rf"(?:全部|所有)(?:支付)?渠道(?:成功)?{term}(?:{TOTAL})?的?{RATIO}"
    )
    for op, (prefix, suffix) in _AGGREGATIONS.items():
        _LABELS[op.lower() + "_" + key] = (
            rf"(?:{_ROLL}|(?:该类型|本渠道)的?)?(?:单笔)?"
            rf"(?:(?:{prefix})(?:单笔)?(?:转账)?{term}|(?:转账)?{term}的?(?:{suffix}))"
        )


@dataclass(frozen=True, slots=True)
class Output:
    names: tuple[str, ...]
    axes: tuple[str, ...]
    measures: frozenset[str]

    def check(self, axes, measures, *required):
        keys = set(self.axes)
        require(keys <= set(axes) and self.measures <= set(measures))
        require(set(required) <= set(self.names))

    def label(self, q, name):
        return q.items[self.names.index(name)]

    def flow_axes(self, q, event, *, extra=()):
        """按投影选择分区键或分组键，反查每个键的文字依据。"""
        scoped = {
            "method": "支付渠道",
            "acct": "(?:本方|资金)账号",
            "kind": "(?:交易|业务)类型",
            "unit_key": UNIT,
        }
        dims = {}
        for key in self.axes:
            if key in extra:
                continue
            require(re.search(scoped[key], q.scope))
            dims[key] = f"t.{event[_DIMENSIONS[key]]}"
        return dims

    def terms(self, *extra):
        return [DIMENSIONS[k] for k in self.axes] + list(extra)


def parse(text: str) -> tuple[Request, Output]:
    """先拆清单再解析范围。双列简称须有明确列序，不能按描述顺序猜。"""
    # 显式收缩结果、分组或角色的二次指令不能作为连接词跳过。
    require(
        not re.search(
            r"(?:只|仅)(?:按|看|算|用)(?:开户渠道|支付渠道|交易币种|本方账号|交易类型|手续费(?:金额)?(?=[,。;!?]|$))",
            text,
        )
    )
    text = re.sub(r"(?:只列|仅列)(?!出)", "列出", text)
    text = re.sub(r"排除已删除?[或和]未成功", "未删且成功", text)
    text = re.sub(r"排除已删除?[和或](?:交易)?本金不为正", "未删且本金为正", text)
    # 共享解析器会将括注移到条件区。列内限定不能扩大到所有指标，清单外的金额边界仍可解析。
    for output in re.finditer(_OUTPUT, text):
        if re.search(SEPARATOR, output[1]):
            require("(" not in output[1] and ")" not in output[1])
    q = Request.parse(text)
    names = q.columns(_LABELS)
    if any("当天" in item for item in q.items):
        require("trade_day" in names)
    if any("该类型" in item for item in q.items):
        require("kind" in names)
    if any("本渠道" in item for item in q.items):
        require("method" in names)
    if any("转账" in item for item in q.items):
        require(re.search(r"转账(?:支出|收入)", q.scope))
    if any(re.match(_ROLL, item) for item in q.items):
        require("event_no" in names)
    if "both_avg" in names:
        first = q.take(rf"先(?:列出?|给出?|输出)({NEVER}|{EVER})的?")
        pair = ("present_avg", "absent_avg")
        at = names.index("both_avg")
        if re.fullmatch(NEVER, first[1]):
            pair = pair[::-1]
        names = (*names[:at], *pair, *names[at + 1 :])
        require(len(set(names)) == len(names))
    axes = tuple(name for name in names if name in DIMENSIONS)
    measures = frozenset(names) - set(axes)
    require(measures)
    return q, Output(names, axes, measures)
