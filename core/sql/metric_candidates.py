"""只根据明确、无歧义的字段绑定生成局部替换候选，不拼接问句或数据库内容。"""

from __future__ import annotations

import re

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from .candidate_plan import Candidate
from .metric_contract import source_evidence


def replacements(primary, planning, dialect):
    if not primary or not planning.contract or not planning.contract.measures:
        return
    try:
        query = parse_one(primary, read=dialect)
        if not isinstance(query, exp.Select) or any(n.comments for n in query.walk()):
            return
        if query.find(exp.Star) and any(x.is_star for x in query.selects):
            return
        fields = {m.field: m for m in planning.contract.measures}
        text = planning.intent.ir.text
        for key, wrong in (("trans_amount", "actual_amount"), ("actual_amount", "trans_amount")):
            if key not in fields or wrong in fields:
                continue
            if key == "trans_amount" and "本金" not in text:
                continue
            if re.search(
                "差额|之差|净额|扣除|实际.{0,8}本金|本金.{0,8}实际|不用|不看|不含|不按|非本金", text
            ):
                continue
            ref = fields[key]
            if dict(source_evidence(query, planning.contract)).get("source_" + key) is not False:
                continue
            new = query.copy()
            changed = False
            unsafe = False
            for scope in traverse_scope(new):
                sources = scope.selected_sources
                bindings = {
                    alias.lower()
                    for alias, (_, t) in sources.items()
                    if isinstance(t, exp.Table) and t.name.lower() == ref.source
                }
                if not bindings:
                    continue
                for col in scope.columns:
                    if col.name.lower() != wrong:
                        continue
                    if col.table.lower() not in bindings and (col.table or len(sources) != 1):
                        continue
                    if col.find_ancestor(exp.Where, exp.Join, exp.Having, exp.Group):
                        # 未建立条件与度量的一一对应时，不擅自替换行级约束。
                        unsafe = True
                        break
                    col.set("this", exp.to_identifier(ref.column))
                    changed = True
            if changed and not unsafe:
                yield Candidate(
                    new.sql(dialect=dialect),
                    "按明示的交易金额口径替换同一来源上的竞争指标。",
                    len(new.selects),
                    ("保留关系与筛选", "校对金额来源"),
                )
        if (
            "support_tickets" in fields
            and len(list(query.find_all(exp.Select))) == 1
            and not query.find(exp.Join, exp.Window, exp.Distinct, exp.Having)
            and not any(
                c.name.lower() == fields["support_tickets"].column
                for s in query.find_all(exp.Sum)
                for c in s.find_all(exp.Column)
            )
            and query.find(exp.Group)
            and re.search("工单总数|工单总量|总工单数|工单合计", text)
            and not re.search(
                "工单用户|提过|非空|比例|占比|平均|人均|有过|未提|没有|多少人|不为|有记录|有值|记录数",
                text,
            )
        ):
            ref = fields["support_tickets"]
            tables = list(query.find_all(exp.Table))
            if len(tables) != 1 or tables[0].name.lower() != ref.source:
                return
            new = query.copy()
            direct = [
                x
                for x in new.find_all(exp.Count)
                if isinstance(x.this, exp.Column) and x.this.name.lower() == ref.column
            ]
            if len(direct) == 1 and any(x.unalias() is direct[0] for x in new.selects):
                direct[0].replace(exp.Sum(this=direct[0].this.copy()))
                yield Candidate(
                    new.sql(dialect=dialect),
                    "已记录的数量按值求和。",
                    len(new.selects),
                    ("识别预聚合度量", "保持分组键和筛选"),
                )
    except (SqlglotError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return
