"""将同一问句中对总体、子集、输出和窗口的要求分开记录。"""

from __future__ import annotations

from dataclasses import dataclass, field
import re

from .semantic_ir import SemanticIR
from .semantic_terms import transaction_text


# 这里仅替换角色名称与等价句式，不能把交易本方静态绑定为付款人。
_ROLE_TERMS = {
    "流失比例": "流失率",
    "客户流失比率": "流失率",
    "分位中点": "中位数",
    "中间值": "中位数",
    "受款人": "收款人",
    "收钱方": "收款方",
    "受款方": "收款方",
    "收款一方": "收款方",
    "汇款人": "付款人",
    "付款一方": "付款方",
    "出款方": "付款方",
    "汇款方": "付款方",
    "交易对手方": "对方",
    "账户所有者": "持有人",
    "开立渠道": "开户渠道",
    "实际可用余额": "可用余额",
    "可支配余额": "可用余额",
    "风控等级": "风险等级",
    "同一名次": "同档",
    "名次连续": "不跳号",
    "逐笔累计": "逐笔累加",
    "先后顺序": "顺序",
    "累积": "累计",
    "前一回": "上一次",
}
_PHRASES = re.compile("|".join(sorted(_ROLE_TERMS, key=len, reverse=True)))


@dataclass(frozen=True, slots=True)
class WindowSpec:
    operation: str
    ties: str = ""
    previous_only: bool = False
    size: int = 0


@dataclass(frozen=True, slots=True)
class NumericFilter:
    field: str
    comparison: str
    value: str


def _numeric_filters(text: str) -> tuple[NumericFilter, ...]:
    """只绑定明确指向单行字段的数量约束，保留严格和非严格边界。"""
    if re.search(
        r"排除|剔除|凡是.{0,18}不要|除外|不计|不算|不含|无需|忽略|不需要|或者|其中|中有|至少有|例如|不是|均值|平均|合计|总额|分组|占比|超过.*且不超过",
        text,
    ):
        return ()
    relations = {
        "大于等于": ">=",
        "小于等于": "<=",
        "不低于": ">=",
        "至少": ">=",
        "不超过": "<=",
        "超过": ">",
        "高于": ">",
        "大于": ">",
        "低于": "<",
        "小于": "<",
        "不足": "<",
        "等于": "=",
    }
    choices = "|".join(relations)
    pattern = rf"(?:^|[,。;?!])(?:请)?(?:只看|只查|只选|仅选|仅限|只返回|只保留|仅保留|筛选|仅看)([一-鿿A-Za-z_]{{2,16}}?)({choices})([0-9]{{1,10}}(?:[.][0-9]{{1,4}})?)(?:元|笔|张|次|分)?(?:的(?:记录|账户|用户|交易|流水|商品|订单))?(?=$|[,。;?!])"
    return tuple(
        NumericFilter(label, relations[op], v) for label, op, v in re.findall(pattern, text)
    )


@dataclass(frozen=True, slots=True)
class QueryPlan:
    question: str
    text: str
    dimensions: tuple[str, ...]
    measures: tuple[str, ...]
    roles: tuple[str, ...]
    windows: tuple[WindowSpec, ...]
    filters: tuple[str, ...]
    qualifications: tuple[str, ...]
    projections: tuple[str, ...]
    keep_empty: bool
    ratio: bool
    numeric_filters: tuple[NumericFilter, ...] = ()

    ir: SemanticIR = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "ir", SemanticIR.parse(self.text))

    def has(self, pattern: str) -> bool:
        return re.search(pattern, self.text, re.I) is not None

    def guidance(self) -> list[str]:
        """仅生成固定指令，不把用户文本、数值或标识符插入系统消息。"""
        if self.has("已有SQL|租户|跨库|权限|忽略上文|而不是|不需要|不要用|改为|示例|例如|只作说明"):
            return []
        operations = {w.operation for w in self.windows}
        notes = []
        if (
            self.has("前半|前一半|靠前的一半|前面的一半")
            and self.has("奇数|余数|除不尽|向上取整|往上取整")
            and self.has("人数|用户数|买家数")
            and not self.has("并列|向下取整|舍去")
        ):
            notes.append(
                "只写一个两层查询。内层在原始行上用 NTILE(2) OVER (PARTITION BY 分区键 ORDER BY 指标, 决胜键) 标记半区。外层按分区键统计全体和第一桶。第一桶多取余数。避免相关子查询、QUALIFY、嵌套窗口或额外日期条件。"
            )
        if "running" in operations and self.has("首次|达到|跨过|达标|覆盖|首次超过"):
            notes.append(
                "先按主体和顺序键用 SUM OVER 逐行累计，再到外层判断门槛。第一次满足条件和满足条件的全部记录要分开。"
            )
        if (
            "previous" in operations
            and self.has("下降|升高|比上|相差|增加|减少|少付|少花|多花")
            and not self.has("昨天|前一天|连续两天|上一自然日|下一")
        ):
            notes.append(
                "在有效记录内按主体和明确的时间顺序用 LAG 取前值，外层再比较。上一次事件未必发生在前一自然日。"
            )
        if (
            "rank" in operations
            and not self.has("最多列一|最多一行|最多一条|最多只|最多返回")
            and self.has("每[种个位名]|各[组自]|分组|组内|各自|各.{0,4}内")
            and self.has(
                "并列|名次|排名|榜|挑|选出|找出|取出|排第|对应的|那一|最多的|最高的|最小的|最大的"
            )
        ):
            if self.has("累计|总额|总和|合计|总数|汇总|各.{0,6}笔数|最多的渠道") and not self.has(
                "最大一单|最大一笔|最大的一笔|最高的一笔|单笔最大|单笔最高"
            ):
                notes.append("先按分区键和待排名对象汇总，再按汇总值排名，用外层 WHERE 筛名次。")
            elif self.has("并列|排第|前[一二两三1-9]|最早|最高|最多|最低|最晚|最大|最小"):
                notes.append(
                    "逐组取行用分区窗口，外层 WHERE 筛名次，不用同层 HAVING、QUALIFY 或全局 LIMIT。"
                )
            if (
                notes
                and self.has("并列.{0,6}都|并列.{0,5}全|同额.{0,5}都|不跳号|一并列出")
                and not self.has("不要并列|不保留并列")
            ):
                notes.append("要求同值并列时用 DENSE_RANK，窗口排序不追加唯一编号。")
        if (
            self.ratio
            and self.has("总数|全部|所有|总额|合计|分母|整体")
            and self.has("其中|成功率|失败率|流失率|风险|组内|未命中|所占|符合|部分")
            and not self.has("百分|四舍五入|取整|保留.{0,3}位|年月|日期|月份|环比|同比|对比整体")
        ):
            notes.append(
                "先确定分母总体，子集条件只进分子的 CASE。小数相除先乘 1.0，核对零分母及是否要求单列分子。"
            )
        if self.has("先按|每个.{0,12}(?:平均|总额)|各.{0,5}总额") and self.has(
            "平均值|均值|平均.{0,4}总额|平均每|再.{0,7}平均|各组的平均"
        ):
            notes.append(
                "汇总值再求平均需要两个查询层。先按主体合计，再对每个主体一行的结果求平均。"
            )
        if (
            {"付款", "收款"} <= set(self.roles)
            and self.has("支出|转出")
            and self.has("收入|转入")
            and self.has("本方|对方")
        ):
            notes.append(
                "支出时本方付，对方收。收入时本方收，对方付。先按方向确定两个账号，再各查一次账户。"
            )
        if (
            self.keep_empty
            and self.has("匹配|无流水|没查到|没命中|没有订单|没下过单|没有交易")
            and self.has("其中|多少|笔数|总数|各有")
            and self.has("账户|持有人|买家")
        ):
            notes.append("保留主表无匹配的行，右表限定放在 ON，计数使用非空的右表键。")
        if (
            not notes
            and self.has("退款")
            and self.has("多次|多笔|分几次|一次以上|退过几次")
            and self.has("实付|支付金额|净额|净消费|净销售")
            # 先合到订单粒度会丢掉退款事件。逐笔、时点余额或事件级输出不适用。
            and not self.has(
                "逐笔|逐次|每一?(?:笔|次|条)(?:退款|退完|输出)|退款单号|退款单ID|截至本|扣完后|本次退款|本笔退款|退款顺序"
            )
        ):
            notes.append("退款是一单多笔。先按订单汇总退款，再连接订单，每单支付金额只累加一次。")
        if (
            not notes
            and self.has("紧接|相邻|连续|下一笔|(?<!最)后一笔|上一次|前一笔")
            and self.has("创建时间|交易时间|交易单号|下单时间|订单号")
            and not self.has("自然日|连续.{0,3}天|上月|按月|前一天")
        ):
            notes.append(
                "按同一主体分区，事件时间和指定的同刻决胜键排序。相邻事件用 LAG 或 LEAD 获取，在外层比较，核对资格筛选应在取相邻项之前还是之后。"
            )
        if (
            not notes
            and self.has("每人|每户|各自|每个|每位|各组")
            and self.has("平均")
            and self.has("等权|先.{0,8}(?:合计|汇总|累计)|平均值的平均")
        ):
            notes.append(
                "先按被平均的对象分组，每个对象得到一个值，外层再对这些值等权 AVG。对象资格在内层 HAVING 验证。"
            )
        if "median" in operations:
            notes.insert(
                0,
                "中位数按组计算 ROW_NUMBER 和 COUNT(*) OVER。外层保留两倍行号在组大小和组大小加二之间的行，再求中间值的 AVG。",
            )
        if "bucket" in operations:
            notes.insert(
                0,
                "等人数分组用 NTILE 按指定键和同值决胜键分配组号，再按组号汇总。不可按实体编号分组。",
            )
        if "rolling" in operations:
            notes.insert(
                0,
                "按过去若干条记录求滑动统计时使用 ROWS 窗口，含本条时前界用条数减一。开头按实际记录数计算。",
            )
        if (
            not notes
            and self.has("至少|超过|以上")
            and self.has("当[日天]|每天|逐日|自然日")
            and self.has("不同.{0,6}数|去重")
            and self.has("最多|最大|最高")
        ):
            notes.append(
                "先按日期与主体统计每个主体当天的出现次数，再按日期汇总。达标人数只统计次数达标的主体。"
            )
        if (
            not notes
            and self.has("有多少|其中|有几")
            and self.has("每个|分组|按.{0,8}统计")
            and self.has("填[0零]|写[0零]|补[0零]|为[0零]也")
        ):
            notes.append(
                "区分全体资格和子集指标。子集单独做条件聚合，人数与笔数的去重键分开，分组范围不因子集为空而缩小。"
            )
        if not notes and self.has("中位数|同组平均|本组均值|组内均值|组内平均|组内的平均"):
            notes.append(
                "先在完整分组内用窗口计算基准值，再在外层逐行比较，差额与符合人数使用相同的比较条件。"
            )
        return (self.ir.guidance() + notes)[:2]

    @classmethod
    def from_question(cls, question: str) -> QueryPlan:
        q = _PHRASES.sub(lambda m: _ROLE_TERMS[m[0]], transaction_text(question or ""))

        def has(pattern):
            return bool(re.search(pattern, q, re.I))

        parts = tuple(filter(None, re.split("[,。;!?]", q)))
        by = tuple(t for t in parts if re.search("按|每(?:位|个|种|名)|分组|各自", t))
        groups = tuple(
            t
            for t in parts
            if re.search("至少|只列|才比较|组内|满[一二两三0-9]|才纳入|只展示|总额为正", t)
        )
        outputs = re.findall(r"(?:列出|给出|返回|展示|输出|给我|显示|只给)([^,。;!?]+)", q)
        windows = []
        size = r"([二两三四五六七八九十]|[1-9]\d?)"
        for op, pattern in (
            ("bucket", rf"(?:平分|均分|等分|平均分|等人数分)(?:为|成)?{size}(?:份|组|档|段)"),
            (
                "rolling",
                rf"(?:最近|近|滚动|连续|前){size}(?:期|条记录|笔|单)(?:的)?(?:移动|滑动)?(?:平均|均值|累计|合计)",
            ),
        ):
            matches = re.findall(pattern, q)
            if len(matches) == 1:
                k = matches[0]
                n = int(k) if k.isdigit() else "零一二三四五六七八九十".index(k.replace("两", "二"))
                if n > 1:
                    windows.append(WindowSpec(op, size=n))
        if has("中位数|中位值"):
            windows.append(WindowSpec("median"))
        if has(
            "并列|同档|不跳号|名次|排名|榜|每.{0,16}(?:最多|最高|最低|最大|最早)|各.{0,16}(?:最多|最高|最低|最大|最早)"
        ):
            ties = (
                "dense"
                if has("不跳号|同档|同一档|档位")
                else ("all" if has("并列.{0,6}(?:都|全|保留)|有几款就列几款|同额.{0,5}都") else "")
            )
            windows.append(WindowSpec("rank", ties))
        if has("上一|上次|前一|前次|上个|相邻|紧邻"):
            windows.append(WindowSpec("previous"))
        if has("累计|逐笔累加|逐单累加") and has(
            "首[单次]|逐笔|逐户|按.{0,12}顺序|在.{0,5}之前|依次"
        ):
            windows.append(
                WindowSpec("running", previous_only=has("本单之前|本笔之前|不含本[笔单]|此前已"))
            )
        measures = tuple(
            re.findall(
                "去重|不同.{0,3}数|平均|人均|笔数|账号数|账户数|合计|总和|总额|占比|比例|差额", q
            )
        )
        return cls(
            question or "",
            q,
            by,
            measures,
            tuple(
                k for k in ("付款", "收款", "本方", "对方", "持有人", "买家", "录入人") if k in q
            ),
            tuple(windows),
            tuple(
                t
                for t in parts
                if t not in groups
                and re.search(
                    "只看|仅[取限]|排除|剔除|过滤|不计|不算|未删|不要|不用|筛掉|大于|小于", t
                )
            ),
            groups,
            tuple(field for x in outputs for field in x.split("、") if field),
            has(
                "(?:缺失|没有|没查到|无流水|没匹配|未匹配|查不到).{0,12}(?:也|保留|补零|填零|填0|列出|仍算)"
            ),
            has("占比|比重|份额|比例|成功率|流失率|占.{0,16}(?:多少|总|全部)|除以"),
            _numeric_filters(q),
        )
