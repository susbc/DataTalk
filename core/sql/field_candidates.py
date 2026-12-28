"""跨业务域的列值和时间边界检查。校验和修正使用同一份已绑定的字段约束。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import re

from sqlglot import ErrorLevel, exp, parse_one
from sqlglot.errors import SqlglotError

from .candidate_plan import Candidate, Catalog

_TIMES = {
    "create_time": "创建时间|下单时间|录入时间",
    "event_date": "事件日期|事件时间",
    "expire_time": "过期时间|过期日|到期时间|到期日|到期的",
    "refund_time": "退款时间",
    "register_time": "注册时间",
}
_CODES = {
    "account_status": "账户状态编码|账户状态代码",
    "trans_status": "交易状态编码|流水状态编码",
    "trans_type": "交易类型编码|流水类型编码",
    "account_type": "账户类型编码",
    "risk_level": "风险等级编码|风控等级编码",
    "target_type": "对象类型编码",
    "currency_code": "币种编码|币种代码",
    "is_churned": "流失标记值|流失标记编码",
}


@dataclass(frozen=True, slots=True)
class Boundary:
    key: str
    end: date

    @property
    def stop(self):
        return (self.end + timedelta(days=1)).isoformat()

    @classmethod
    def parse(cls, t):
        # 固定日期，明确包含结束日。含时分秒和自然日排除项不做推断。
        if not re.search(
            "截至|截止到|含当天|当天结束|含当日|含结束日|含首尾|含两端", t
        ) or re.search(
            "不含|不包括|没有包含|不算当|不计当|之前不算|点钟|[0-9](?:时|点|分|秒|:)|时区|UTC|零点|晚于当日|不含当日|截至目前|截至现在",
            t,
            re.I,
        ):
            return
        fields = [k for k, label in _TIMES.items() if re.search(label, t)]
        dates = re.findall(
            r"([1-9][0-9]{3})(?:年|-)([0-9]{1,2})(?:月|-)([0-9]{1,2})(?:日|号)?(?![0-9])", t
        )
        if len(fields) != 1 or not dates or len(dates) > 2:
            return
        periods = [date(*map(int, value)) for value in dates]
        if periods != sorted(periods) or periods[-1].year == 9999:
            return
        if len(dates) == 2 and not re.search("至|到|含首尾|两端", t):
            return
        return cls(fields[0], periods[-1])


def _bound(query, schema, dialect):
    if (
        not isinstance(query, exp.Select)
        or query.find(
            exp.SetOperation,
            exp.With,
            exp.Subquery,
            exp.Join,
            exp.Hint,
            exp.Unnest,
            exp.Placeholder,
            exp.Parameter,
        )
        or any(n.comments for n in query.walk())
    ):
        return
    tables = list(query.find_all(exp.Table))
    if (
        len(tables) != 1
        or tables[0].db
        or tables[0].catalog
        or any(col.is_star for col in query.selects)
    ):
        return
    t = tables[0]
    src = Catalog(schema, dialect).table(source=t.name)
    if any(
        c.table and c.table.lower() != t.alias_or_name.lower() for c in query.find_all(exp.Column)
    ):
        return
    return src


def _checks(query, plan, schema, dialect, apply):
    t = plan.ir.text
    if not re.search(
        "截至|截止到|含当天|当天结束|含当日|含结束日|含首尾|含两端|编码|代码|标记值", t
    ):
        return
    src = _bound(query, schema, dialect)
    if not src:
        return
    if day := Boundary.parse(t):
        field = src.field(day.key)
        name = field["column_name"].lower()
        if re.match("(?i)^(?:timestamp|datetime)", field.get("column_type") or ""):
            old = day.end.isoformat()
            bad = 0
            good = 0
            # DATE(timestamp) <= D 和 timestamp < D+1 都覆盖当日；日期列无需转换。
            for test in list(query.find_all(exp.LTE, exp.LT, exp.GT, exp.GTE, exp.Between)):
                if not test.find_ancestor(exp.Where, exp.Case, exp.If):
                    continue
                col = test.this
                rhs = test.args.get("high") if isinstance(test, exp.Between) else test.expression
                if not isinstance(rhs, exp.Literal) or not rhs.is_string:
                    continue
                if (
                    isinstance(col, (exp.Date, exp.TsOrDsToDate))
                    and isinstance(col.this, exp.Column)
                    and col.this.name.lower() == name
                ):
                    if rhs.this == old and isinstance(test, (exp.LTE, exp.GT, exp.Between)):
                        good += 1
                    continue
                if not isinstance(col, exp.Column) or col.name.lower() != name:
                    continue
                if rhs.this == day.stop and isinstance(test, (exp.LT, exp.GTE)):
                    good += 1
                if rhs.this != old or not isinstance(test, (exp.LTE, exp.LT, exp.GT, exp.Between)):
                    continue
                if isinstance(test, exp.Between) and not isinstance(
                    test.args.get("low"), exp.Literal
                ):
                    continue
                if isinstance(test, exp.LT) and not test.find_ancestor(exp.Where):
                    continue
                bad += 1
                if not apply:
                    continue
                upper = exp.Literal.string(day.stop)
                bound = (exp.GTE if isinstance(test, exp.GT) else exp.LT)(
                    this=col.copy(), expression=upper
                )
                if isinstance(test, exp.Between):
                    lower = exp.GTE(this=col.copy(), expression=test.args["low"].copy())
                    bound = exp.Paren(this=exp.and_(lower, bound))
                test.replace(bound)
            if good or bad:
                yield "day_limit", not bad
    if len(plan.ir.outputs) != len(query.selects) or re.search(
        "中文|显示名|文字|含义|转为|改成|名称|标签|翻译|映射|换成|说明|状态名", t
    ):
        return
    for label, item in zip(plan.ir.outputs, query.selects, strict=True):
        key = next((k for k, pattern in _CODES.items() if re.fullmatch(pattern, label)), None)
        if not key:
            continue
        target = src[key].lower()
        raw = item.unalias()
        if isinstance(raw, exp.Column) and raw.name.lower() == target:
            yield "raw_" + key, True
        if not isinstance(raw, (exp.Case, exp.If)):
            continue
        refs = list(raw.find_all(exp.Column))
        if not refs or any(c.name.lower() != target for c in refs):
            continue
        if query.find(exp.Group, exp.Window, exp.Distinct, exp.Order, exp.AggFunc, exp.Limit):
            continue
        if apply:
            raw.replace(refs[0].copy())
        yield "raw_" + key, False


def field_evidence(query, plan, schema, dialect):
    try:
        yield from _checks(query, plan, schema, dialect, False)
    except (ValueError, KeyError, TypeError, AttributeError, SqlglotError, RecursionError):
        return


def reconcile_fields(primary, plan, schema, dialect):
    if not primary:
        return
    try:
        node = parse_one(primary, read=dialect)
        changed = [k for k, v in _checks(node, plan, schema, dialect, True) if not v]
        if not changed:
            return
        rendered = node.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(rendered, read=dialect) != node:
            return
        return Candidate(
            rendered,
            "按明示的编码输出和自然日范围核对原查询。",
            len(node.selects),
            ("绑定字段类型", "校对时间边界与原值"),
        )
    except (ValueError, KeyError, TypeError, AttributeError, SqlglotError, RecursionError):
        return
