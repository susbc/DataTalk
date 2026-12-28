"""将已绑定的关系、指标及限制组合成独立的 SELECT 层。

表达式来自内部算子，禁止将自然语言、原模型输出或未绑定的标识符用作表达式。
最终查询仍须通过方言、范围、列绑定检查和只读试算。
"""

from __future__ import annotations

from dataclasses import dataclass, KW_ONLY
import re
from types import MappingProxyType
from typing import Mapping

from ..chain.semantic_ir import number as number
from .candidate_plan import Candidate, Relation
from .join_repair import _NAME


def _name(s):
    if not isinstance(s, str) or not _NAME.fullmatch(s):
        raise ValueError("标识符非法")
    return s


def _fragment(s):
    if not isinstance(s, str) or not s.strip() or re.search(r";|--|/\*|\*/|\x00", s):
        raise ValueError("需要单个表达式")
    return s


def _parts(values):
    if isinstance(values, str):
        raise ValueError("需要表达式序列")
    return tuple(_fragment(x) for x in values)


def _clause(keyword, values):
    return f" {keyword} {', '.join(_parts(values))}" if values else ""


def over(expr: str, partition=(), order=(), frame="") -> str:
    spec = _clause("PARTITION BY", partition) + _clause("ORDER BY", order)
    if frame:
        if not order:
            raise ValueError("显式窗口边界需要排序")
        spec += " " + _fragment(frame)
    return f"{_fragment(expr)} OVER ({spec.strip()})"


def conditional(condition, value="1", otherwise="0"):
    return (
        f"CASE WHEN {_fragment(condition)} THEN {_fragment(value)} ELSE {_fragment(otherwise)} END"
    )


def _from(source, alias):
    if alias:
        _name(alias)
    if isinstance(source, Relation):
        return _name(source.name) + (" " + alias if alias else "")
    if isinstance(source, Layer) and alias:
        return f"({source.sql()}) {alias}"
    raise ValueError("必须绑定实体或为子查询命名")


def _and(keyword, predicates):
    if not predicates:
        return ""
    return " " + keyword + " " + " AND ".join(f"({x})" for x in predicates)


@dataclass(frozen=True, slots=True)
class Join:
    source: Relation | Layer
    alias: str
    on: str
    left: bool = False

    def sql(self):
        how = "LEFT JOIN" if self.left else "JOIN"
        return f" {how} {_from(self.source, _name(self.alias))} ON {_fragment(self.on)}"


@dataclass(frozen=True, slots=True)
class Layer:
    source: Relation | Layer
    columns: Mapping[str, str]
    _: KW_ONLY
    alias: str = ""
    joins: tuple[Join, ...] = ()
    where: tuple[str, ...] = ()
    group: tuple[str, ...] = ()
    having: tuple[str, ...] = ()
    order: tuple[str, ...] = ()
    distinct: bool = False
    label: str = ""

    def __post_init__(self):
        columns = {_name(k): _fragment(v) for k, v in self.columns.items()}
        if not columns or len({k.lower() for k in columns}) != len(columns):
            raise ValueError("结果列为空或重名")
        object.__setattr__(self, "columns", MappingProxyType(columns))
        object.__setattr__(self, "joins", tuple(self.joins))
        aliases = [self.alias or getattr(self.source, "name", ""), *(j.alias for j in self.joins)]
        if len(set(_name(a).lower() for a in aliases)) != len(aliases):
            raise ValueError("同一层来源别名冲突")
        for key in ("where", "group", "having", "order"):
            object.__setattr__(self, key, _parts(getattr(self, key)))

    def sql(self):
        cols = ", ".join(f"{expr} AS {name}" for name, expr in self.columns.items())
        return (
            ("SELECT DISTINCT " if self.distinct else "SELECT ")
            + cols
            + " FROM "
            + _from(self.source, self.alias)
            + "".join(j.sql() for j in self.joins)
            + _and("WHERE", self.where)
            + _clause("GROUP BY", self.group)
            + _and("HAVING", self.having)
            + _clause("ORDER BY", self.order)
        )

    def filter_rows(self, alias, columns, *predicates, label=""):
        """分开窗口求值与结果筛选，只允许投影当前层已输出的字段。"""
        if not predicates or not set(columns) <= self.columns.keys():
            raise ValueError("缺少筛选条件或所需列")
        return Layer(self, {k: k for k in columns}, alias=alias, where=predicates, label=label)

    def with_share(self, alias, amount, partition, output="ratio_value"):
        """对这一层的可加度量计算组内占比，分母为零时返回 NULL。"""
        if (
            not {amount, *partition} <= self.columns.keys()
            or output in self.columns
            or amount in partition
        ):
            raise ValueError("需要独立的分组键、度量列和输出列")
        total = over(f"SUM({amount})", partition)
        return Layer(
            self,
            {**{k: k for k in self.columns}, output: f"1.0*{amount}/NULLIF({total},0)"},
            alias=alias,
            label="在已汇总的结果上计算分区占比",
        )

    def stages(self):
        for node in (self.source, *(j.source for j in self.joins)):
            if isinstance(node, Layer):
                yield from node.stages()
        if self.label:
            yield self.label

    def candidate(self, reason: str):
        return Candidate(self.sql(), reason, len(self.columns), tuple(self.stages()))
