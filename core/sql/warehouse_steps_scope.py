"""按字段作用域消费约束，把投影顺序、比较边界和元数据绑定留给各个关系步骤。"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import re

from .step_scope import consume, finish, bind_columns, project as project

from .candidate_plan import Catalog, Relation
from .relational import Layer, conditional, number
from .rollup_repair import _NUMBER
from .warehouse_composition import Columns
from .warehouse_layers import _N, shared_key
from .warehouse_scopes import _COMPARATORS, PERCENT_RATE

BUYER = r"(?:买家|用户|顾客|客户|会员)"
BUYERS = rf"(?:{BUYER}(?:总?人)?数|购买人数|下单人数)"
PRODUCT = r"(?:商品|产品)"
PAY = r"(?:支付|实付|付款)(?:金额|总额|额)"
REFUND = r"退款(?:金额|总额|额)"
DAY = r"(?:(?:统计|下单)?日期(?:dt)?|dt|统计日)"
USER_KEY = rf"(?:买家)?{BUYER}(?:ID|编号)"
ITEM_KEY = rf"{PRODUCT}(?:ID|编号)"
ORDER_KEY = r"订单(?:ID|号|编号)"
REFUNDS = r"(?:退款流水|退款明细|退款记录)"
RATIO = r"(?:小数)?(?:占比|比重|比例|比率|结果)"
OPS = {**_COMPARATORS, "高于等于": ">=", "低于等于": "<=", "不止": ">", "满": ">="}
CMP = "|".join(sorted(OPS, key=len, reverse=True))
AMOUNT = r"(?:零|[0-9]{1,9}(?:[.][0-9]{1,4})?)"
_RATE = rf"(?:一半|{_N}分之{_N}|{PERCENT_RATE}|[一二两三四五六七八九1-9]成|0[.][0-9]{{1,5}})"

# 与业务无关的连接词。条件、排序、否定、数字、日期范围等必须由具体步骤认领。
_CONNECTORS = (
    r"[,。;!?、:]|我想知道|我想了解|我想|请|想|帮我|一下|根据|依据|按照|通过|基于|分别|"
    r"查询|统计|汇总|比较|查|找出|找|看看|看|给|从|用|按|以|对|的|里|中|和|与|且|并|"
    r"为准|先|再|所有|全部|各|每个|每位|每款|每座|每|记录|哪些|多少|有|是|这|那"
)


def require(ok):
    if not ok:
        raise ValueError("所需来源、粒度或约束不明确")


def parse_columns(text: str) -> Columns | None:
    # 列表中的追加投影保留次序，不能作为句末说明而遗漏。
    text = re.sub("依次要|提供|依次给出", "给出", text)
    text = re.sub(r",再给(?:出)?(?=前者|后者)", "、", text)
    cols = Columns.parse(text)
    if cols and cols.items[0] in ("这两个字段", "这两列", "这两项"):
        keys = re.search(r"按([^,。;!?、]+)、([^,。;!?、]+)$", cols.scope)
        if not keys:
            return
        cols = Columns(cols.scope[: keys.start()], (*keys.groups(), *cols.items[1:]), cols.tail)
    return cols


@dataclass
class Scope:
    text: str

    def take(self, pattern, *, optional=False):
        self.text, match = consume(self.text, pattern, optional=optional)
        return match

    def finish(self, *terms):
        finish(self.text, _CONNECTORS, *terms)

    def frequency(self, unit, subject):
        m = self.take(rf"(?:({CMP})有?({_N}){unit}|({_N}){unit}(?:或更多|及以上|以上)){subject}")
        return OPS[m[1]] if m[1] else ">=", number(m[2] or m[3])

    def positive_count(self, subject):
        """只有已知分母严格为正时才能将人均门槛安全移到乘积上。"""
        m = self.take(rf"{subject}(?:必须|要|需)?(?:为正|({CMP})([0零]|{_N})人?)")
        if not m[1]:
            return ">", 0
        op = OPS[m[1]]
        count = 0 if m[2] in ("0", "零") else number(m[2])
        require(op == ">" or (op in (">=", "=") and count > 0))
        return op, count

    def rate(self, basis, *, part=""):
        """比较符与分母同处一个从句。重复说明是否含边界时，核对数值和方向。"""
        prefix = rf"({CMP})(?:{basis})的?({_RATE})"
        portion = rf"占(?:{basis})的?(?:({CMP})({_RATE})|({_RATE})(及以上|及以下|以上|以下))"
        m = self.take(rf"(?:{part})(?:{prefix}|{portion})")
        op = OPS[m[1] or m[3]] if m[1] or m[3] else (">=" if m[6].endswith("上") else "<=")
        rate = _fraction(m[2] or m[4] or m[5])
        marker = self.take(
            rf"(含|包括|不含|不包括)(?:刚好|恰好|正好)?({_RATE})|(?:正好|恰好|等于)({_RATE})(也算|也计入|不算|不计入)",
            optional=True,
        )
        if marker:
            included = (marker[1] or marker[4]).startswith(("也", "含", "包括"))
            require(_fraction(marker[2] or marker[3]) == rate and included == ("=" in op))
        return RatioBound(op, rate)


def _fraction(value: str) -> Fraction:
    if value == "一半":
        rate = Fraction(1, 2)
    elif value.startswith("百分之"):
        rate = Fraction(number(value[3:]), 100)
    elif "分之" in value:
        denominator, numerator = value.split("分之")
        rate = Fraction(number(numerator), number(denominator))
    elif value.endswith(("成", "%", "％")):
        rate = Fraction(number(value[:-1]), 10 if value.endswith("成") else 100)
    else:
        rate = Fraction(value)
    require(0 < rate < 1)
    return rate


@dataclass(frozen=True)
class RatioBound:
    op: str
    value: Fraction

    def compare(self, part: str, whole: str) -> str:
        # “金额超过总额的几分之几”不先做有损除法，也不自行添加分母为正的条件。
        return f"{part} * {self.value.denominator} {self.op} {whole} * {self.value.numerator}"


def ratio(part, whole):
    return f"1.0*{part}/NULLIF({whole},0)"


def labels(cols: Columns, vocabulary: dict, *required: str) -> tuple[str, ...]:
    return bind_columns(cols.items, vocabulary, required)


def numeric(rows: Relation, *keys: str) -> None:
    for key in keys:
        kind = str(rows.field(key).get("column_type") or "").strip()
        require(_NUMBER.match(kind))


def grain(rows: Relation, *keys: str) -> None:
    """尊重已声明的主键，拒绝将关联表、拉链或版本明细当作一行一对象。"""
    fields = {rows[key].lower() for key in keys}
    primary = {name for name, attr in rows.fields.items() if attr.get("is_primary_key")}
    require(not primary or primary == fields)
    require(not {"start_date", "end_date", "version_id", "snapshot_date"} & rows.fields.keys())


def fact(cat: Catalog, layer: str, keys, *values, exclude=()):
    # 已声明分层时直接按层绑定。没有分层标识的自定义源须由完整字段集合唯一定位。
    if any(
        re.match(rf"^{layer}_", name, re.I)
        or re.search(rf":{layer}[.]", str(meta.get("table_id") or ""), re.I)
        for name, meta in cat.tables.items()
    ):
        rows = cat.table(*keys, *values, exclude=exclude, layer=layer)
    else:
        rows = cat.table(*keys, *values, exclude=exclude)
        tid = str(cat.tables[rows.name.lower()].get("table_id") or "")
        require(not (tid.startswith("table:") and "." in tid))
        require(not re.match(r"^(?:ods|dim|ads|dws|dwm|dwd)_", rows.name, re.I))
    grain(rows, *keys)
    numeric(rows, *(k for k in values if k.endswith(("_amount", "_cnt"))))
    return rows


def stable_value(field: str) -> str:
    """只返回同键记录一致的单值，冲突或不完整时保持未知。"""
    stable = f"MIN({field})=MAX({field}) AND COUNT({field})=COUNT(*)"
    return conditional(stable, f"MIN({field})", "NULL")


def keyed(rows: Relation, key: str, *values: str) -> Layer:
    """实体属性由业务键决定。Hive 不强制唯一，合并同键的重复上报后再关联。"""
    grain(rows, key)
    return Layer(
        rows,
        {key: rows[key], **{attr: stable_value(rows[attr]) for attr in values}},
        group=(rows[key],),
        label="按订单号归并订单属性" if key == "order_id" else "按业务键归并维度属性",
    )


def link(cat: Catalog, owner: Relation, source: Relation, key: str):
    """不覆盖元数据中的复合条件，也不通过隐式转换连接。"""
    shared_key(owner, source, key)
    require(owner.name.lower() != source.name.lower())
    names = {owner.name.lower(), source.name.lower()}
    for edge in cat.schema.get("relationships") or ():
        a, b = ((edge.get(side) or "").lower() for side in ("from_table", "to_table"))
        if {a, b} == names:
            pair = (
                (owner[key], source[key]) if a == owner.name.lower() else (source[key], owner[key])
            )
            require(tuple(edge.get(s) for s in ("from_column", "to_column")) == pair)
            require(
                not any(edge.get(s) for s in ("condition", "conditions", "additional_conditions"))
            )


def lookup(cat: Catalog, owner: Relation, source: Relation, key: str, value: str):
    link(cat, owner, source, key)
    return keyed(source, key, value)
