"""只修正相邻记录是否存在的判定，不用金额或其他业务值充当行边界。"""

from __future__ import annotations

import re
import unicodedata

from sqlglot import exp

from .business_conditions import _conjuncts

_EDGE = r"(?:首尾|首末|头尾|两端|(?:第一|最前|最早|开头|首)[一条行笔个天日份次期和或与及、到至]{0,5}(?:最后|最末|最晚|末尾|末))"
_DROP = r"(?:排除|去除|去掉|剔除|跳过|忽略|不含|不包括|不要|不选|不列|不取|不算|不计|不显示|不参与|不纳入|不保留)"
_GAP = r"[^,。;!?]{0,8}"
_NEIGHBORS = r"(?:前后|两侧|两边|(?:上|前)一.{0,4}(?:下|后)一)"


def _required(text):
    t = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    # 明确保留零值与排除首尾相容；其他零值要求、反向指令和缺邻也可参与时均不猜。
    t = re.sub(
        r"(?<!非)[零0]值?(?:也|照常|仍然?)(?:要|应)?(?:保留|计入|参与|算)|不排除[零0]值?", "", t
    )
    if re.search(
        r"零|〇|(?<!\d)0(?!\d)|正数|负数|正值|负值|为正|为负|无需|不必|不要求|不需要|不是|并非|"
        r"(?:不[能可用要]?|别|勿)(?:再)?(?:排除|去掉|去除|剔除|跳过|忽略)|"
        rf"{_EDGE}.{{0,3}}(?<!不)(?:保留|照常|也算)|(?<!不)(?:保留|包括|包含)(?:每组)?{_EDGE}|"
        r"(?:允许|可以)缺|(?:缺|没有).{0,8}(?:仍|也|照常)(?:要)?(?:算|保留|选|参与)",
        t,
    ):
        return set()
    if re.search(
        rf"{_EDGE}{_GAP}{_DROP}|{_DROP}{_GAP}{_EDGE}|"
        rf"{_NEIGHBORS}{_GAP}(?:缺一不可|(?:都|均)(?:(?:必须|需|要|应)有|存在|有记录)|缺一.{{0,3}}{_DROP})|"
        rf"(?:缺少|没有|缺失|无){_NEIGHBORS}{_GAP}{_DROP}|"
        rf"{_DROP}(?:缺少|缺失|没有|缺)任意?一(?:边|侧)",
        t,
    ):
        return {"lag", "lead"}
    return {
        role
        for role, side in (("lag", "[上前]"), ("lead", "[下后]"))
        if re.search(
            rf"(?:没有|缺少|缺失){side}一{_GAP}{_DROP}|{_DROP}(?:没有|缺少|缺失){side}一|"
            rf"(?:必须|需要)有{side}一",
            t,
        )
    }


def _zero(node):
    return (
        isinstance(node, exp.Literal)
        and not node.is_string
        and re.fullmatch(r"0+(?:[.]0+)?", node.this)
    )


def _sentinel(term):
    if not isinstance(term, exp.NEQ):
        return
    value, zero = term.this.unnest(), term.expression.unnest()
    if isinstance(zero, exp.Window):
        value, zero = zero, value
    if (
        isinstance(value, exp.Window)
        and isinstance(value.this, (exp.Lag, exp.Lead))
        and isinstance(value.this.this, exp.Column)
        and value.args.get("order")
        and not value.args.get("spec")
        and value.this.args.get("offset") == exp.Literal.number(1)
        and _zero(value.this.args.get("default"))
        and _zero(zero)
    ):
        return value


def neighbor_boundary(query: exp.Select, text: str) -> bool:
    """单层 WHERE 的独立哨兵条件改为非空检查，同时更新该窗口的引用。"""
    if (
        not isinstance(query, exp.Select)
        or not isinstance(text, str)
        or not (where := query.args.get("where"))
        or query.find(exp.Group, exp.Having, exp.Qualify, exp.CTE, exp.Subquery)
        or any(q is not query for q in query.find_all(exp.Select))
        or not (sides := _required(text))
    ):
        return False
    guards = [(term, w) for term in _conjuncts(where.this) if (w := _sentinel(term))]
    if len(guards) != len(sides) or {w.this.key for _, w in guards} != sides:
        return False

    # 两侧必须使用同一字段、分区及排序。先验证完整结构，不能只改一侧。
    keys = set()
    for _, w in guards:
        key = w.copy()
        key.set("this", key.this.this.copy())
        keys.add(key)
    if len(keys) != 1:
        return False

    targets = {w for _, w in guards}
    uses = [
        w for expr in (*query.selects, where) for w in expr.find_all(exp.Window) if w in targets
    ]
    for w in uses:
        w.this.set("default", exp.Null())
    for term, w in guards:
        term.replace(exp.Not(this=exp.Is(this=w.copy(), expression=exp.Null())))
    return True
