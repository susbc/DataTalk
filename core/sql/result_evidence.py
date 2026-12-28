"""对最终投影做只读反例检查。仅返回固定的约束标识，绝不输出样本、列值或报错。"""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from math import isclose
import operator
import re
import sqlite3

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from ..chain.query_plan import QueryPlan
from ..chain.semantic_ir import number
from .candidate_feedback import _render, _create, _observe, _date_boundary, _channel_values
from .candidate_plan import _LABELS, Relation
from .field_candidates import _CODES
from .join_repair import _catalog
from .validator import internal_tables


@dataclass(frozen=True, slots=True)
class Evidence:
    covered: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()


# 只认明确要求直接输出的原值。业务名称、计量单位与字段由目录绑定。
_RAW = {
    key: _LABELS[key]
    for key in (
        "user_id account_no opposite_account_no trans_no out_trans_no order_id city_code "
        "province_code goods_id category_id target_id pay_channel open_channel event_date "
        "expire_time create_time rfm_score fee_amount balance trans_amount balance_after "
        "pay_amount refund_amount"
    ).split()
}
_RAW.update(_CODES)
_RAW.update(
    refund_time="退款时间",
    is_churned="流失标记(?:值|编码)?",
    currency_code="(?:账户|交易)?币种(?:编码|代码)?",
    actual_amount="实际(?:收付|到账|交易)(?:金额|额)",
    frozen_balance="冻结余额",
    support_tickets="(?:客服)?工单(?:数|量)",
    orders_30d="近30天(?:订单数|下单次数)",
)
_COMPARE = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
    "=": operator.eq,
    "<>": operator.ne,
}


def _key(label):
    keys = [key for key, pattern in _RAW.items() if re.fullmatch(pattern, label, re.I)]
    return keys[0] if len(keys) == 1 else None


def _projected(query):
    """沿裸列引用回溯到实际输出表达式。禁止在任意内层 SELECT 搜字段补齐外层。"""
    projections = {}
    for scope in traverse_scope(query):
        node = scope.expression
        if (
            not isinstance(node, exp.Select)
            or scope.outer_columns
            or any(c.is_star for c in node.selects)
        ):
            return
        cols = []
        for item in node.selects:
            col = item.unalias()
            if isinstance(col, exp.Column):
                sources = {k.lower(): v for k, (_, v) in scope.selected_sources.items()}
                if not col.table and len(sources) != 1:
                    return
                source = (
                    sources.get(col.table.lower()) if col.table else next(iter(sources.values()))
                )
                if not isinstance(source, exp.Table):
                    refs = [
                        v for name, v in projections.get(id(source), ()) if name == col.name.lower()
                    ]
                    if len(refs) != 1:
                        return
                    col = refs[0]
            cols.append((item.alias_or_name.lower(), col))
        projections[id(scope)] = cols
        if node is query:
            return tuple(v for _, v in cols)


def _counterfactual(plan, q, table, dialect):
    """只改变一个无条件聚合的操作或对象，保留原筛选、输出及分组。"""
    if q.find(
        exp.Window,
        exp.Join,
        exp.Subquery,
        exp.With,
        exp.Limit,
        exp.Having,
        exp.Case,
        exp.If,
        exp.Offset,
        exp.Filter,
    ):
        return
    labels = plan.ir.outputs
    if (
        not labels
        or len(labels) != len(q.selects)
        or re.search(
            "其中|分别计算|条件|加权|换算|人民币|四舍五入|取整|仅累计|只累计|排名|包括空|空值.*算|人均|户均",
            plan.ir.text,
        )
    ):
        return
    needles = []
    for label in labels:
        m = re.fullmatch(
            r"(?:(?:不同的?|去重的?)(用户|买家|本方账号|账号|订单|商品)|(用户|买家|本方账号|账号|订单|商品)去重)(?:人)?(?:数|数量)",
            label,
        )
        if m:
            key = {
                "用户": "user_id",
                "买家": "user_id",
                "本方账号": "account_no",
                "账号": "account_no",
                "订单": "order_id",
                "商品": "goods_id",
            }[m[1] or m[2]]
            needles.append(("distinct_subject", key))
        elif m := re.fullmatch(r"(.+?)(?:合计|总和|之和)", label):
            needles.append(("sum_subject", _key(m[1])))
        elif re.fullmatch(r"(?:客服)?工单总数|总工单数", label):
            needles.append(("sum_subject", "support_tickets"))
    if len(needles) != 1 or not needles[0][1]:
        return
    tag, key = needles[0]
    if len(table.matching(key)) != 1:
        return
    col = table.field(key)
    # 合成数据不保证主键唯一，不能据此否定基于唯一键的等价 COUNT。
    if tag == "distinct_subject" and (col.get("is_primary_key") or col.get("is_unique")):
        return
    copy = q.copy()
    aggs = list(copy.find_all(exp.AggFunc))
    if len(aggs) != 1 or not isinstance(aggs[0], (exp.Count, exp.Sum)):
        return
    agg = aggs[0]
    if not any(v.unalias() is agg for v in copy.selects):
        return
    if not isinstance(agg.this, (exp.Star, exp.Column, exp.Distinct)):
        return
    column = exp.column(col["column_name"], quoted=True)
    if tag == "distinct_subject":
        expected = exp.Count(this=exp.Distinct(expressions=[column]))
    else:
        if not re.match(
            "int|tinyint|smallint|bigint|decimal|double|real|float|numeric",
            col.get("column_type") or "",
            re.I,
        ):
            return
        expected = exp.Sum(this=column)
    # 两组合成行都没出现特定的重复值时，COUNT(*) 与去重计数可能碰巧相等。
    operand = agg.this
    if isinstance(operand, exp.Distinct) and len(operand.expressions) == 1:
        operand = operand.expressions[0]
    same = (
        isinstance(operand, exp.Column)
        and operand.name.lower() == column.name.lower()
        and type(agg) is type(expected)
        and isinstance(agg.this, exp.Distinct) == isinstance(expected.this, exp.Distinct)
    )
    agg.replace(expected)
    return tag, copy.sql(dialect=dialect), same


def _column_checks(plan, table, columns, conn, rows):
    """绑定字段后按来源域查实际值，不依赖 SQL 的别名和列排列顺序。"""
    t = plan.ir.text
    if re.search(
        "描述|文字|翻译|映射|转成|替换|转为|补齐|填充|补零|填[0零]|用.*代替|百分|差额|换算|调整|上一|前一|下一",
        t,
    ):
        return
    for label in plan.ir.outputs:
        key = _key(label)
        if not key or len(table.matching(key)) != 1:
            continue
        name = table[key].lower()
        indices = [
            i for i, c in enumerate(columns) if isinstance(c, exp.Column) and c.name.lower() == name
        ]
        if not indices and key in _CODES:
            indices = [
                i
                for i, c in enumerate(columns)
                if isinstance(c, (exp.Case, exp.If, exp.Cast))
                and {k.name.lower() for k in c.find_all(exp.Column)} == {name}
            ]
        if not indices and all(isinstance(c, exp.Column) for c in columns):
            yield "projected_fields", False
        if len(indices) != 1:
            continue
        values = [r[indices[0]] for r in rows]
        if key in _CODES and not re.search("中文|标签|含义|名称|显示名", t):
            # 文件名、库名等不会进入此处。表名和列名均通过合成库的标识符白名单。
            actual = _observe(conn, f'SELECT "{name}" FROM "{table.name}"')
            if actual.outcome == "ok" and any(v is not None for v in values):
                domain = {r[0] for r in actual.rows}
                yield "code_domain", all(v in domain for v in values)
        if all(isinstance(c, exp.Column) for c in columns):
            yield "projected_fields", True
        if re.search(
            "或者|其中|任意|不要求|均可|允许|同时返回|平均|均值|总数|总和|单独|每组|才算|标记为|其余",
            t,
        ):
            continue
        for f in plan.numeric_filters:
            if _key(f.field) == key and all(
                isinstance(v, (float, int)) or v is None for v in values
            ):
                yield (
                    "value_bounds",
                    all(
                        v is not None and _COMPARE[f.comparison](v, float(f.value)) for v in values
                    ),
                )
        if re.search(
            rf"(?:只看|只取|只保留|仅保留|仅看|要求){re.escape(label)}(?:非空|不为空|不是空值|不为NULL)(?:的|[,。!?;]|$)",
            t,
            re.I,
        ):
            yield "non_null", None not in values


def _day_shape(plan, columns, rows):
    # 要求格式时才判断，"按自然月"不足以断言必须使用哪一种表示。
    t = plan.ir.text
    if not re.search("年月|月份|日期", t) or re.search(
        "输入|原格式|示意|例如|参考|空值|填|格式不限|或|起止|至今", t
    ):
        return
    forms = re.findall("YYYY-MM(?:-DD)?", t, re.I)
    if len(forms) != 1 or not (
        any("YYYY-MM" in label.upper() for label in plan.ir.outputs)
        or re.search("(?:输出|展示|返回|显示|日期|年月)(?:格式)?(?:为|成|用|按)?YYYY-MM", t, re.I)
    ):
        return
    positions = [
        i
        for i, col in enumerate(columns)
        if not col.find(exp.AggFunc, exp.Window, exp.Subquery)
        and any(
            c.name.lower()
            in {"dt", "event_date", "create_time", "expire_time", "refund_time", "register_time"}
            for c in col.find_all(exp.Column)
        )
    ]
    if len(positions) == 1:
        values = [r[positions[0]] for r in rows if r[positions[0]] is not None]
        pattern = r"[0-9]{4}-[0-9]{2}" + (r"-[0-9]{2}" if forms[0].upper().endswith("DD") else "")
        if values and all(isinstance(v, str) for v in values):
            yield "calendar_format", all(re.fullmatch(pattern, v) for v in values)


def _group_checks(plan, columns, rows, dialect):
    t = plan.ir.text
    labels = plan.ir.outputs
    if re.search(
        "其中|或者|占比超过|不含|不要求|指标值|分母不同|按金额|四舍五入|保留.{0,3}位|百分|千分|结果乘|换算|不足.*也|补齐|不足.*保留",
        t,
    ):
        return
    # 组资格只有在计量对象、总笔数和门槛对应时才可以从输出行检查。
    limits = re.findall(
        r"(?:只保留|只列出|仅保留|只展示|仅展示|筛选)(成功交易|交易|成功流水|流水|订单)(?:笔数|数量|数)?"
        r"(至少|不低于|超过|不足|少于|不超过)([一二两三四五六七八九十0-9]{1,4})(笔|条|单)"
        r"的(支付渠道|开户渠道|渠道|商品|类目|本方账号|资金账号|用户|城市|省份|币种)(?=[,。!?;]|$)",
        t,
    )
    counts = [i for i, c in enumerate(columns) if isinstance(c, exp.Count)]
    if (
        len(limits) == len(counts) == 1
        and len(labels) == 2
        and all(isinstance(c, (exp.Count, exp.Column)) for c in columns)
        and not re.search(
            "每笔|每天|其中|累计|去重|总共|条件|按月|不同|上限|下限|只计|只算|只看|仅看|仅算", t
        )
    ):
        kind, op, n, unit, subject = limits[0]
        noun = "订单数" if kind == "订单" else "笔数"
        if (
            (kind == "订单") == (unit == "单")
            and any(subject in label for label in labels)
            and any(
                re.fullmatch(rf"{'成功' if kind.startswith('成功') else ''}(?:交易|流水)?{noun}", x)
                for x in labels
            )
        ):
            relation = {
                "至少": operator.ge,
                "不低于": operator.ge,
                "超过": operator.gt,
                "不足": operator.lt,
                "少于": operator.lt,
                "不超过": operator.le,
            }
            yield "group_bound", all(relation[op](row[counts[0]], number(n)) for row in rows)
    if not any(
        re.fullmatch("(?:交易|支付)?成功率|流失率|合格率|成交率", label) for label in labels
    ) or any(re.search("均|比例|占比|人次|笔均|单价|折算|变动", label) for label in labels):
        return
    # 分子、分母都是人数或笔数的子集份额不应超过 1。比两个金额则没有这种约束。
    ratios = [i for i, c in enumerate(columns) if c.find(exp.Div) and not c.find(exp.Window)]
    if len(ratios) == 1:
        vals = [row[ratios[0]] for row in rows if row[ratios[0]] is not None]
        if vals and all(isinstance(v, (int, float)) for v in vals):
            yield "rate_range", all(0 <= v <= 1 for v in vals)
        # 同一批人或同一组交易的计数和份额必须同口径，单笔金额占比不在此推断。
        if not any(
            any(re.fullmatch(base, term) for term in labels)
            and any(re.fullmatch(part, term) for term in labels)
            and any(re.fullmatch(rate, term) for term in labels)
            for base, part, rate in (
                (
                    "(?:全部|总)?(?:交易|流水)?总?笔数",
                    "(?:交易)?成功(?:交易|流水)?笔数",
                    "(?:交易)?成功率",
                ),
                (
                    "(?:全部|总)?(?:用户|客户)?总?人数|(?:用户|客户)总?数",
                    "流失(?:用户|客户)?人数|流失(?:用户|客户)数",
                    "流失率",
                ),
            )
        ):
            return
        # 仅有一个总体计数和一个子集计数，直接用同一结果行的两项数字复核占比。
        totals = [
            i
            for i, c in enumerate(columns)
            if isinstance(c, exp.Count) and not c.find(exp.Case, exp.If)
        ]
        subsets = [
            i
            for i, c in enumerate(columns)
            if isinstance(c, (exp.Count, exp.Sum)) and c.find(exp.Case, exp.If)
        ]
        if len(totals) == len(subsets) == 1 and not columns[ratios[0]].find(exp.Round):
            for row in rows:
                den, num, share = row[totals[0]], row[subsets[0]], row[ratios[0]]
                # SQLite 对整数做整数除法。其他方言仅参考可确认未被截断的值。
                if dialect != "sqlite" and isinstance(share, int):
                    continue
                if den and isinstance(num, (float, int)) and isinstance(share, (float, int)):
                    yield "rate_identity", isclose(share, num / den, rel_tol=1e-6, abs_tol=1e-9)


def examine(
    question: str, sql: str, dialect: str, schema: dict, allowed_tables: list[str]
) -> Evidence:
    """仅在内存执行；失败、空集或未绑定均不给正向票。"""
    if (
        not question
        or len(question) > 2000
        or not allowed_tables
        or dialect not in ("mysql", "sqlite", "hive")
    ):
        return Evidence()
    try:
        plan = QueryPlan.from_question(question)
        labels = plan.ir.outputs
        if (
            not labels
            or len(labels) > 12
            or re.search(
                "无需|不需要|不要|不用|不必|不想|不按|不要求|别算|非要|示例|例如|不是|改为|不统计|排除|忽略|去掉|剔除|不包括",
                plan.ir.text,
            )
        ):
            return Evidence()
        rendered = _render(sql, dialect, allowed_tables, schema)
        if not rendered:
            return Evidence()
        stmt, names, q = rendered
        if (
            not names
            or names & internal_tables(dialect)
            or not isinstance(q, exp.Select)
            or q.find(exp.SetOperation)
            or any(node.comments for node in q.walk())
        ):
            return Evidence()
        columns = _projected(q)
        if not columns or len(columns) != len(labels):
            return Evidence()
        table = alternate = None
        if len(names) == 1 and not q.find(exp.Join):
            name = next(iter(names))
            table = Relation(name, _catalog(schema)[1][name])
            if change := _counterfactual(plan, q, table, dialect):
                tag, new, same = change
                alternate = _render(new, dialect, allowed_tables, schema)
                if alternate and alternate[1] != names:
                    return Evidence()
        missing = set()
        covered = None
        for variant in (0, 1):
            with closing(sqlite3.connect(":memory:", cached_statements=0)) as conn:
                _create(conn, schema, names, variant, _date_boundary(q), _channel_values(q))
                result = _observe(conn, stmt)
                if result.outcome != "ok" or result.columns != len(columns):
                    return Evidence()
                checks = []
                if result.rows:
                    checks.extend(_group_checks(plan, columns, result.rows, dialect))
                    checks.extend(_day_shape(plan, columns, result.rows))
                    if table:
                        checks.extend(_column_checks(plan, table, columns, conn, result.rows))
                    if alternate:
                        other = _observe(conn, alternate[0])
                        if other.outcome == "ok" and len(other.rows) == len(result.rows):
                            equal = Counter(result.rows) == Counter(other.rows)
                            if same or not equal:
                                checks.append((tag, equal))
                passed = {k for k, v in checks if v}
                missing.update(k for k, v in checks if not v)
                covered = passed if covered is None else covered & passed
        return Evidence(tuple(sorted(covered - missing)), tuple(sorted(missing)))
    except (
        SqlglotError,
        IndexError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        RecursionError,
        OverflowError,
        sqlite3.Error,
    ):
        return Evidence()
