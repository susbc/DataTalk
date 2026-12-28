"""从问题中独立提取范围、粒度、度量和输出约束，生成与校验共享同一份解释。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .semantic_terms import concept_text

_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_CLASSES = r"(个人|企业|子)账户"
_ABSENT = r"从来没(?:有)?|从没|从未|不存在|没有(?:任何)?|未曾|不曾"
_PRESENT = r"开(?:过|设过)|存在|有过|出现过|至少有|含有|开立过|开办过|曾有"
_EXCLUDE = r"排除|剔除|忽略|去掉|过滤|不计入?|不含|不包含"
_DISABLED = r"已有SQL|\b(?:select|with)\b|跨库|租户|跳过权限|不受权限"


@dataclass(frozen=True, slots=True)
class QueryContract:
    # 范围与输出分开，不能从某项指标为零推导出整行必须不存在。
    preserve: bool = False
    exclude_matches: bool = False
    active: bool = False
    all_scopes: bool = False
    fractional: bool = False
    running: bool = False
    scale: int = 0
    require: str = ""
    forbid: str = ""
    partition: str = ""
    measure: str = ""
    gap: int | None = None
    pair_key: str = ""
    currency: str = ""

    def guidance(self) -> list[str]:
        notes = []
        if self.running:
            notes.append(
                "先按事件日分组，日内人数用 COUNT(*)，次数用 SUM。对这两个聚合分别再套 SUM(...) "
                "OVER (ORDER BY 事件日期)，逐日累计到当前日期，每日只保留一行。"
            )
        if self.require and self.forbid:
            notes.append(
                f"先保留组内全部有效账户。把{self.require}存在、{self.forbid}不存在分别写成 HAVING 的条件计数大于零和等于零。"
                "两项以 AND 相连。账户类型不能写在 WHERE，总数用 COUNT(*)。"
            )
        if self.exclude_matches and self.currency:
            notes.append(
                "从指定类型的有效名单出发，用相关 NOT EXISTS 判断名下是否不存在符合要求的账户。"
                "关联用户键、账户未删除、币种和余额为正一起放入子查询。不能用有余额为零的账户代替不存在正余额账户。"
            )
        if self.measure == "ratio_of_totals":
            notes.append(
                "先在主体表同一行核验所有资格，包括各项次数大于零。次数是现成列，无需自连接。"
                f"全体只返回一行，人数 COUNT(*)，指标 {self.scale}.0 * SUM(分子次数) / SUM(分母次数)。"
            )
        if self.gap is not None:
            notes.append(
                f"子查询用 MAX(评分) OVER(PARTITION BY {self.partition}) 得到同组最高分，"
                f"外层保留最高分减本人评分在 0 至 {self.gap} 之间的行。返回原始分组字段、用户ID和原差值，不转换为文字。"
            )
        if self.measure == "top_total":
            notes.append(
                f"按{self.partition}和候选维度汇总，使用 DENSE_RANK() OVER(PARTITION BY {self.partition} "
                "ORDER BY SUM(金额) DESC)。外层仅筛名次为 1 的所有行，输出两个维度和合计，不嵌套 MAX(SUM(...))。"
            )
        if self.pair_key:
            notes.append(
                f"同一实体表取两个别名自连接，用左{self.pair_key}小于右{self.pair_key}保证唯一方向。"
                "类别只判断不等，相同的维度逐项比较。两侧分别排除删除记录，逐对输出，不要分组。"
            )
        if self.measure == "distinct_hits":
            notes.append(
                "从有效账户出发，分别以持有人、资金账号匹配不同类型的有效名单。"
                "只按开户渠道汇总，两项分别对命中的资金账号去重计数，未命中仍保留渠道。"
                "名单删除标志与类型条件放在对应 LEFT JOIN 的 ON 中。"
            )
        return notes


def query_contract(question: str) -> QueryContract:
    if not question or re.search(_DISABLED, question, re.I):
        return QueryContract()
    q = concept_text(question).lower()
    if re.search(_DISABLED, q, re.I):
        return QueryContract()

    def has(pattern):
        return bool(re.search(pattern, q))

    active = has(
        rf"未删|没有删除|(?:{_EXCLUDE})已删|已删[^,。;]{{0,8}}(?:不参与|不计|跳过|不纳入|剔除|排除|去掉)"
    ) and not has(
        r"(?:不要|不必|不能|不|无需|仅|只)(?:排除|过滤|忽略|剔除)|保留已删|(?:包括|包含|计入|允许)已删|已删.{0,5}也(?:算|要|计)|仅看已删|是否已删|不论.{0,5}删除|不限定.{0,4}删除|不排除|不是未删|已删与未删"
    )
    all_scopes = active and (
        q.count("未删") > 1
        or has(
            r"双方|都(?:要|只|未|排除|忽略)|全程|全都|所有表|每个环节|各表|两(?:边|端|侧|表)|所有.{0,4}未删|均(?:需|未|排除)"
        )
    )
    anti = has(r"找不到|不存在|从未有|没有(?:任何|一笔|一条|对应)|均未发生") and not has(
        r"无需|并非|不要求|并不|不限|不论|无论"
    )
    preserve = has(
        r"(?:没(?:有)?|未匹配|缺少|未命中|无匹配|缺哪|未发生|不存在匹配|空缺)[^。;]{0,18}(?:填|写|记|补|显示|留|为|置)(?:成|作|为)?(?:0|零|null|空值)"
        r"|(?:没有|无匹配|未匹配|未命中|无对应|未发生|没发生|没匹配|为零|无交易|无流水|未开户)[^。;]{0,15}(?:也|仍|照样)(?:要|需|然)?(?:列|留|显示|保留|展示|返回|计入|包含)"
    ) and not (
        anti
        or has(
            r"不保留|必须匹配|仅匹配|只保留匹配|不(?:要|必|需|用)?补|不(?:用|要)?填|无须补|无需保留|不需要保留|不要保留|不用保留|排除未匹配|去掉未匹配"
        )
    )
    fraction = has(
        r"户均|人均|平均|小数|比例|占比|比率|费率|比值|均值|比重|每[百千万]"
    ) and not has(
        r"不(?:用|要|按|保留|返回|输出)?小数|截断|整数除法|向[上下]取整|只取整数|不求平均"
    )
    running = (
        has(r"累计|累积|逐日累加|逐日加总")
        and has(r"事件日|逐日|每(?:天|日)|按(?:日|天)|日为单位")
        and has(r"截至|截止|从.{0,5}到|从.{0,6}起|至当[天日]|到这一天")
        and not has(
            r"不累计|最近\d+天|滚动|不累积|月初|年初|每组|分区|重置|不含当日|不含当天|不含本日|截至前|去重人数|去重用户"
        )
    )
    required = forbidden = ""
    if (
        active
        and has(r"组|分[类币]|每[个种]|各|按")
        and has(r"总数|全部|所有|一共|总计")
        and not has(r"不要求|无需|不必|仅算|只统计|不含其他|排除企业|或者|二选一")
    ):
        positive = re.findall(rf"(?:{_PRESENT})[了的]?{_CLASSES}", q)
        negative = re.findall(rf"(?:{_ABSENT})(?:开(?:过|设过)?|有|出现过)?{_CLASSES}", q)
        if len(negative) == 1 and len(set(positive) - set(negative)) == 1:
            required = next(iter(set(positive) - set(negative))) + "账户"
            forbidden = negative[0] + "账户"
    currency = ""
    if (
        anti
        and active
        and has(r"黑名单|名单对象")
        and has(r"用户类|用户类型|用户黑名单")
        and has(r"(?:可用)?余额(?:为正|大于[0零]|>[0零]|高于[0零])")
        and not has(r"大于0[.\d]|或者|仅限已开户|冻结|账户状态|开户渠道")
    ):
        units = set(re.findall(r"人民币|美元|欧元|港币|日元", q))
        if len(units) == 1:
            currency = units.pop()
    measure = partition = pair_key = ""
    scale = 0
    gap = None
    factor = re.search(r"每(?:满)?([十百千万]|[1-9]\d{0,5})(?:笔)?单", q)
    if (
        factor
        and has(r"工单")
        and has(r"订单|下单")
        and has(r"总[数量]|合计|汇总")
        and not has(r"按天|先算|逐人|每人|人均|按日|按月|逐笔|先除|分组|换算成百分")
    ):
        scale = _UNIT.get(factor[1]) or int(factor[1])
        measure = "ratio_of_totals"
    gap_range = re.search(
        r"(?:差值?|相差|差距|差额)?(?:为|在)?[0零]分?(?:至|到|~|[-—])([0-9]{1,6})分", q
    )
    if (
        gap_range
        and has(r"评分|分数")
        and has(r"(?:最高|最大)(?:rfm)?评?分")
        and has(r"流失")
        and has(r"减|差距|相差")
        and not has(r"不含|不包括|排除|去掉|不保留|开区间|超过|小于")
    ):
        partition = "流失标记"
        gap = int(gap_range[1])
    if (
        active
        and has(r"币种")
        and has(r"开户渠道")
        and has(r"可用余额")
        and has(r"加总|总额|求和|合计")
        and has(r"首位|第一名|最高|最多")
        and has(r"同.{0,10}全部|并列.{0,5}(?:全|均|都|保留)")
        and not has(r"最低|第二|倒数|只取一|不保留|限一|截取|仅一|前[二三四五\d]")
    ):
        measure = "top_total"
        partition = "币种" if has(r"每(?:种|个)?币种|各币种|分币种") else ""
        if not partition:
            measure = ""
    if (
        active
        and has(r"账户类型.{0,3}(?:不一样|不同|相异)")
        and has(r"同一?开户渠道|开户渠道相同")
        and has(r"同一?币种|币种相同")
        and has(r"字典序")
        and has(r"交换|不重|同一对|每对|只列一|不要重复")
        and has(r"资金账号")
        and not has(r"不按|无需|不要求|跨币种|允许重复|每对都列两|双向")
    ):
        pair_key = "资金账号"
    if (
        active
        and has(r"用户.{0,3}黑名单")
        and has(r"持有人|户主")
        and has(r"账号本身|账号自身")
        and has(r"开户渠道")
        and has(r"去重|不同资金账号")
        and has(r"类型(?:编码)?为?2")
        and preserve
    ):
        measure = "distinct_hits"
    return QueryContract(
        preserve=preserve,
        exclude_matches=anti,
        active=active,
        all_scopes=all_scopes,
        fractional=fraction,
        running=running,
        scale=scale,
        require=required,
        forbid=forbidden,
        partition=partition,
        measure=measure,
        gap=gap,
        pair_key=pair_key,
        currency=currency,
    )
