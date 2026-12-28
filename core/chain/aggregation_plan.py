"""从本轮明确的统计要求提取粒度和行保留约束。不给未命名的表或字段赋值。"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AggregationPlan:
    count_subset: bool
    keep_unmatched: bool
    exclude_deleted: bool
    exclusive: bool
    aggregate_before_join: bool
    distinct_entities: bool
    per_group_first: bool

    @classmethod
    def from_question(cls, question: str) -> AggregationPlan:
        def mentions(pattern: str) -> bool:
            return bool(re.search(pattern, question))

        # 区分“全部实体及其中命中数”和“每个实体的命中标记 / 明细笔数”。
        subset = (
            mentions(r"总数|全部|所有|总体")
            and mentions(r"其中|命中|符合条件|满足条件")
            and mentions(r"总数|数量|[一-鿿]数(?:[，。？、和及]|$)")
            and not mentions(r"[笔行次条]数|[按逐每][笔次条行]|命中标记|不去重|允许重复|重复(?:计数|统计|计入)|多次.{0,8}计")
        )
        once = mentions(r"只[能算计].{0,8}一次|不能重复|避免重复|不可重复|只能计入|不能多算")
        monetary = mentions(r"金额|余额|支付额|销售额|费用|总价|总额|实付")
        return cls(
            count_subset=subset,
            keep_unmatched=mentions(r"也要保留|记为?\s*[0零]|填\s*[0零]|有无(?:关联|匹配|命中)|命中标记|也保留"),
            exclude_deleted=(
                mentions(r"(?:^|[。；？！;])\s*(?:排除|剔除|忽略|不含)(?:掉)?已删除(?:的)?记录(?:$|[，。；？！,;])"
                         r"|(?:双方|两边|两侧|两张表|各表|所有表|[和及与、][^，。；]{1,10}(?:均|都))"
                         r"(?:均|都)?(?:须|需|应|要)?(?:排除已|忽略已|未)删")
                and not mentions(r"不(?:要|用)?(?:排除|剔除|忽略)|包括已删|(?<!不)含已删|保留已删|仅(?:对|过滤)|只排除"
                                 r"|是否(?:已)?删|(?:无论|不论|不管|不限|无需).{0,10}删|删.{0,8}(?:不限|也要|也列)")
            ),
            exclusive=mentions(r"只有.+(?:从未|没有|其他)|全部.+(?:从未|没有其他)|从未出现其他"),
            aggregate_before_join=(once and monetary)
            or mentions(r"(?:减|扣除|减去).{0,6}(?:退款|退货|折扣|赔付)"),
            distinct_entities=(once and not monetary) or mentions(r"有.{1,8}记录的.{1,6}数和累计"),
            per_group_first=(
                mentions(r"每[个位种家笔]|各[一-鿿]|按.+(?:分组|渠道|类别|找)")
                and mentions(r"最[早晚近]|第一[笔名条]|并列(?:时)?取")
                and mentions(r"(?:同(?:一|额|时|价)|并列|相同)[^，。；]{0,8}(?:选|取|优先)")
                and not mentions(r"(?:都|全部)列出|保留并列|并列都保留")
            ),
        )

    def guidance(self) -> list[str]:
        notes = []
        if self.exclusive:
            notes.append("判断所有明细均符合某条件时，保留全部有效明细，按实体分组，在 HAVING 中同时检查有明细且不符合条件的笔数为零。")
        if self.aggregate_before_join:
            notes.append("先明确每个金额属于哪个实体。仅判断是否存在用 EXISTS。两侧金额分别按关联键汇总后再连接，不能用 SUM(DISTINCT 金额) 去重。")
        if self.distinct_entities:
            notes.append("按被统计对象的标识 COUNT(DISTINCT ...) 计数，不能用明细行数代替。统计全体及命中数时从全体出发，命中数只计有匹配的对象。")
        if self.per_group_first:
            notes.append("每组只选一条时用 ROW_NUMBER 按组键分区，按指定字段及并列时的优先顺序排序，外层只取序号 1。")
        return notes
