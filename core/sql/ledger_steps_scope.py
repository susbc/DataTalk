"""分开解析流水的取数范围、结果清单与排序。未绑定的限定或输出不能丢弃。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .step_scope import consume, finish, bind_columns

from .aggregate_repair import _unique_key
from .transaction_layers import _INTEGER, _OPERATORS
from .transaction_metrics import _RANGE

N = _INTEGER
OP = _RANGE
KIND = r"充值|提现|转账支出|转账收入"
ACCT = r"(?:本方)?(?:资金)?账号"
UNIT = r"(?:交易|流水)?币种"
TICKET = r"(?:平台)?(?:交易单号|流水号)"
TOTAL = r"(?:合计|累计|之和|总和|总额|总计)"
COUNT = r"(?:交易|流水)?(?:笔数|次数)"
ID = r"(?:人|方)?的?用户ID"
PARTY = r"(?:人|方)?的?(?:资金)?账[号户]"
MAIN = r"(?:交易)?本金(?:金额)?"
# 同一分组内可以同时存在多种指标，不能将“其中”后面的限定下推到 WHERE。
SEPARATOR = r"、|以及|(?<![总之])和(?!计)|(?<!参)与|(?<!涉)及"
_OUTPUT = (
    r"(?:依次)?(?:列出|给出|给我|返回|展示|输出|显示|列明|每行给|依次要|"
    r"(?<![^,;。!?])(?:请)?(?:要(?!求)|列))[:]?([^,;。!?]+)"
)
_ACTIVE = r"(?:未删|没(?:有)?删)除?|(?:排除|忽略|过滤掉?|略过|剔除)(?:已)?删除?(?:项|记录)?"
_SKIP = r"不算|不计|不看|不参与|略过|跳过|剔掉|剔除|排除|忽略"
_ENTITY = r"(?:交易|流水|记录)"
_BOTH = r"(?:流水|交易)(?:和|与|及|、)(?:两个)?(?:资金)?账户|(?:资金)?账户(?:和|与|及|、)(?:流水|交易)|两表|两张表"
_GLUE = (
    r"[,;。!?、:()]|我想知道|我想了解|我想|能帮我|帮我|帮|算一下|请|想|一下|"
    r"看看|查询|计算|统计|核对|汇总|分组|分别|按照|根据|通过|使用|作为|"
    r"流水|交易|记录|成功|全期|只用|只看|只算|只从|仅用|只列|"
    r"所有|全部|各个|每个|每种|同一个|同一|每|各|的|从|在|按|先|再|用|看|算|查|以|对|和|与|且|并|中|里|内|下"
)


def require(ok):
    if not ok:
        raise ValueError("无法确认流水条件的作用域或字段")


def comparison(word):
    return _OPERATORS[word]


def _split(text):
    """结果清单保留列序。括注中的公式还属于条件区，不能作为描述直接抛弃。"""
    require(len(text) <= 2000)
    text = re.sub(r"没到(?=(?:该户|当前|可用))", "低于", text)
    text = re.sub("交易之?后的?余额", "交易后余额", text)
    text = re.sub("删掉的记录", "已删记录", text)
    text = re.sub(r"(?:合在一起|合并起来|合起来)(?:算)?", "合并", text)
    text = re.sub(r"(?:交易|流水)本方(?:资金)?账号", "本方账号", text)
    text = re.sub(r"(?:最先|初次)", "首次", text)
    text = text.replace("提过现", "提现过").replace("充过值", "充值过")
    text = re.sub(r"(排除|忽略|过滤掉?|剔除)已删除?[和与及、]未成功", r"\1已删", text)
    outputs = [m for m in re.finditer(_OUTPUT, text) if re.search(SEPARATOR, m[1])]
    require(len(outputs) == 1)
    m = outputs[0]
    # 仅在明确清单之前绑定分组维度，防止尾部改写粒度或缩减原来的投影。
    tail = text[m.end() :]
    require(
        not re.search(r"(?:只|仅)(?:算|看|用|按|给|显示)|按[^,;。!?]{1,20}(?:分组|汇总|统计)", tail)
    )
    items = re.split(SEPARATOR, m[1])
    scope = text[: m.start()] + "," + text[m.end() :]
    if items[0] in ("这两个字段", "这两项", "这两列"):
        pair = re.search(r"(?:按|分)([^,;。!?、]+?)(?:和|与|、)([^,;。!?、]+?)$", text[: m.start()])
        require(pair)
        items[:1] = pair.groups()
    for i, item in enumerate(items):
        detail = re.fullmatch(r"([^()]+)\(([^()]+)\)", item)
        if detail:
            items[i] = detail[1]
            scope += "," + detail[2]
    return scope, tuple(items)


@dataclass
class Request:
    text: str
    scope: str
    items: tuple[str, ...]

    @classmethod
    def parse(cls, text):
        return cls(text, *_split(text))

    def has(self, *patterns):
        return all(re.search(pattern, self.text, re.I) for pattern in patterns)

    def columns(self, labels, *required):
        return bind_columns(self.items, labels, required)

    def take(self, pattern, *, optional=False):
        self.scope, match = consume(self.scope, pattern, optional=optional)
        return match

    def finish(self, *terms):
        finish(self.scope, _GLUE, *terms)

    def active(self, *, accounts=False, listing=False, parties=False):
        """单表的删除范围不能传播给其他角色。并列实体有明确共同限定时一起消费。"""
        deleted = rf"(?:已)?删除?的?(?:记录|项|数据)?(?:都|均|就)?(?:{_SKIP})"
        active = rf"(?:{_ACTIVE}|{deleted})"
        joint = r"三(?:张表|表|处)" if listing else _BOTH
        if not listing:
            joint += "|三处" if parties else "|双方"
        if accounts and self.take(
            rf"(?:{joint})(?:都|均|任一)?(?:只用|只看)?{active}", optional=True
        ):
            return
        require(not listing)
        if accounts:
            # 账号全集上的“未删”可以在分母列中明确给出。
            if not any(
                re.fullmatch(r"(?:所有|全部)?未删除?的?(?:资金)?账[号户]数", i) for i in self.items
            ):
                self.take(rf"(?:{_ACTIVE})的?(?:资金)?账户|(?:资金)?账户(?:都|均)?{active}")
            self.take(
                rf"(?:{_ACTIVE})的?{_ENTITY}|{_ENTITY}(?:都|均)?{active}|(?:已)?删除?的?{_ENTITY}(?:都)?(?:{_SKIP})"
            )
            return
        self.take(rf"(?:{_ACTIVE})|(?:已)?删除?的?{_ENTITY}(?:都)?(?:{_SKIP})|{deleted}")

    def order(self, event, *, latest=False):
        """时点、同刻决胜方向和业务键唯一性共同决定稳定顺序。"""
        require(_unique_key(event.fields, event["trans_no"].lower()))
        require(not any(event.field(k).get("is_nullable") for k in ("trans_no", "create_time")))
        asc = r"升序|从小到大|最小|较小|小的在前"
        desc = r"降序|从大到小|最大|较大|大的在前"
        tie = self.take(rf"{TICKET}(?:为|的)?({asc}|{desc})的?")
        self.take(r"同一时刻|同一时间|同刻|时间相同|时间一样|相同时|若?并列")
        if latest:
            self.take(r"创建时间(?:最晚|降序|从晚到早)|最晚创建")
        else:
            self.take(r"创建时间(?:最早|升序|从早到晚)|最早创建|先后看创建时间")
        return (
            f"t.{event['create_time']}" + (" DESC" if latest else " ASC"),
            f"t.{event['trans_no']}" + (" DESC" if re.fullmatch(desc, tie[1]) else " ASC"),
        )
