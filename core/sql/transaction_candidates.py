"""把交易问题中已确定的主体、状态、方向和窗口层次编译为独立候选。

表名、标识列和枚举都取自元数据。只有语义条件可同时落到查询中才给出候选。
"""

from __future__ import annotations

from dataclasses import dataclass
import re

from ..chain.ledger_intent import LedgerIntent, ledger_intent
from ..chain.query_plan import QueryPlan
from ..chain.semantic_ir import SemanticIR
from ..chain.transaction_intent import TransactionCheck, transaction_check
from . import transaction_layers as layers
from .transaction_metrics import compile_metrics, compile_summary
from .transaction_peaks import compile_detail
from .transaction_rollups import compile_rollups
from .aggregate_repair import _unique_key
from .candidate_plan import Candidate, Catalog, Relation
from .filter_repair import _enum
from .relational import Join, Layer, conditional


def _normalise(text: str) -> str:
    # 删除范围、排序措辞与实体标签先统一，再解析主体和状态。
    text = re.sub(
        r"(?<![未没不已])删除的(?=(?:交易|流水|账户)(?:不参与|不算|不计|不纳入|排除|剔除))",
        "已删除的",
        text,
    )
    text = re.sub(r"(?<=创建时间)(?:的)?先后(?=顺序|排|比较|看|[，,。;]|$)", "升序", text)
    text = re.sub(r"(?<=币种)(?:合在一起|一起算|一起统计|不拆分)", "合并", text)
    text = re.sub(r"(?<=[按和与、])流水的?(?=本方(?:资金)?账号)", "", text)
    text = re.sub(r"(?:都|均)列(?=(?:本方|资金|账户|交易|支付|用户))", "列出", text)
    # 只有明确指出账户和流水时，才将“两张表”或“两端”解释为共同排除。
    if re.search("资金账[户号]|开户渠道|账户类型|账户币种", text) and not re.search(
        "名单|订单|客户|用户画像", text
    ):
        text = re.sub(
            r"(?:两[个张]?表|双方)的?已删除?(?:的)?(?:项|记录|数据)?(?:都|均|全部)?(?:不要|不计入|不算|过滤掉|去掉|排除|剔除)",
            "账户和流水都排除已删",
            text,
        )
    text = re.sub(
        r"(两端|两边|双方)(?:的)?(?=账户(?:都|均)(?:只看|排除|只取|忽略|剔除|未删))", "", text
    )
    text = re.sub(r"(都|均)(?:只|仅)(?:看|取|算|统计)(?=未删)", r"\1", text)
    # 并列主语已经明确时，避免在“...两边都...”后再重复补一次主语。
    text = re.sub(
        r"((?:交易|流水|账户)[、和与及](?:交易|流水|账户))(?:两边|双方)(?=都|均)", r"\1", text
    )
    text = re.sub(r"(?<![不无])过滤掉?(?=已删)", "排除", text)
    text = re.sub(r"(?:汇款|汇出|付款)(?=账[户号]|方(?!向)|人)", "付款", text)
    text = re.sub(r"(?:受款|收款|收取)(?=方(?!向)|人)", "收款", text)
    text = re.sub(r"(?:查得|查找得|找得)到", "查到", text)
    text = re.sub(r"只保留((?:两端|双方|两边)(?:账户)?都(?:能)?查到的(?:交易|流水))", r"\1", text)
    text = re.sub(
        r"已删除?(?:的)?(流水|交易|账户)(?:和|与|及|、)已删除?(?:的)?(流水|交易|账户)(?:都|均)(?:排除|剔除|不算|不要|不计)",
        r"\1和\2都排除已删",
        text,
    )
    # 列举的状态只形成账户分类，不把“从未成功”下推为单行状态过滤。
    text = re.sub(r"已删除?的?(流水|交易|账户|名单)(?:记录)?除外", r"排除已删\1", text)
    text = re.sub(r"(?<![不无])不看已删(?!除?(?:标志|状态|标记|与否))", "排除已删", text)
    text = re.sub(
        r"删掉的((?:资金)?账[户号][、和与及](?:交易)?(?:交易|流水))(?:都|均)?不(?:参与|算|计入)",
        r"\1都排除已删除项",
        text,
    )
    text = re.sub(
        r"(?:两边|两[张个]?表)(?:都|均)(?=(?:排除|忽略|略去|剔除)?(?:已|未)删)",
        "账户和流水都",
        text,
    )
    text = re.sub(r"([三3])个(?:不同)?(账[户号]数)", r"三类\2", text)
    text = re.sub(r"((?:分别|分开)(?:统计|计算|数))((?:成功|失败)过)", r"\1曾经\2", text)
    text = re.sub(r"两个(?:资金)?账号(?=都|均)", "两个账户", text)
    text = re.sub(r"外部(?:支付)?渠道(?:流水号|交易编号)", "外部渠道单号", text)
    text = re.sub(r"缺填|未录入|未填写|没有填写", "未填", text)
    # 并列实体共同限定删除状态。不得将“流水中已删”传播给未明确提及的账户。
    pair = r"((?:交易|流水|账户|黑名单)[和与及、](?:交易|流水|账户|黑名单))"
    text = re.sub(
        pair + r"(?:中|里)的已删除?(?:项|记录)?(?:都|均)?(?:排除|不计|不算|忽略)",
        r"\1都排除已删",
        text,
    )
    text = re.sub(pair + r"全程(?=(?:排除|剔除|忽略)已删)", r"\1均", text)
    if re.search("流水|交易", text) and not re.search(
        "名单|账户|持有人|用户|开户|订单|客户|商品", text
    ):
        text = re.sub(r"((?:排除|剔除|忽略)已删除?的?)(?=[,;。!?]|$)", r"\1流水", text)
    if not re.search("名单|持有人|用户|开户|可用余额|账户币种|账户状态|账户类型", text):
        text = re.sub(r"((?:排除|忽略|剔除)已删除?的?)记录", r"\1流水", text)
    text = text.replace("两边都能", "两端都能")
    text = re.sub(
        r"(至少(?:有)?[一二两三四五六七八九十0-9]{1,4})类(?:不同的?)?(?:交易|业务)(?!类型)",
        r"\1种交易类型",
        text,
    )
    return text.replace("完全没交易", "没有交易")


@dataclass(frozen=True)
class _Request:
    plan: QueryPlan
    ir: SemanticIR
    text: str
    flow: TransactionCheck
    ledger: LedgerIntent

    def needs(self, *parts: str) -> bool:
        return all(re.search(p, self.text, re.I) is not None for p in parts)

    def window(self, operation, ties=""):
        return any(
            w.operation == operation and (not ties or w.ties == ties) for w in self.plan.windows
        )

    @property
    def both(self) -> bool:
        return {"event", "owner"} <= set(self.flow.active_roles)


def _active(source: Relation, alias: str) -> str:
    field = source.field("is_deleted")
    code = _enum(field, "未删") or _enum(field, "未删除")
    if code is None:
        # 仅无枚举的标准布尔删除标记允许回退到约定值。反向或重复枚举不能猜。
        if (
            field["column_name"].lower() != "is_deleted"
            or re.search(r"\d", field.get("column_comment") or "")
            or not re.match(
                r"(?:TINYINT|SMALLINT|INT|BOOL|BIT)", field.get("column_type") or "", re.I
            )
        ):
            raise ValueError("不能确认未删除的编码")
        code = "0"
    return f"{alias}.{source['is_deleted']} = {code}"


def _accounts(catalog: Catalog, event: Relation, *, peer=False) -> Relation:
    account = catalog.table("account_no", "user_id", "is_deleted", exclude=("trans_no",))
    owner = account.field("account_no")
    if not _unique_key(account.fields, owner["column_name"].lower()):
        raise ValueError("资金账号无法唯一确定账户")
    fields = ("account_no", "opposite_account_no") if peer else ("account_no",)
    if not owner.get("column_type") or any(
        event.field(key).get("column_type") != owner["column_type"] for key in fields
    ):
        raise ValueError("账号类型不一致")
    return account


def _identifier_type(field):
    """名单 ID 可比账号列更长，但数值和字符串不能依赖隐式转换匹配。"""
    kind = (field.get("column_type") or "").lower()
    if re.match(r"(?:n?varchar|n?char|text|string)\b", kind):
        return "text"
    if re.match(r"(?:tiny|small|medium|big)?int(?:eger)?\b", kind):
        return "integer"
    raise ValueError("不支持的标识列类型")


def _ranked(source, fields, partition, ordering, *, limit=1, dense=False, extra=""):
    """按已聚合的键排名。仅在外层筛选排名，保留计算总体。"""
    rank = "DENSE_RANK" if dense else "ROW_NUMBER"
    return (
        f"WITH measured AS ({source}), numbered AS (SELECT measured.*{extra}, "
        f"{rank}() OVER (PARTITION BY {partition} ORDER BY {ordering}) AS pick_no FROM measured) "
        f"SELECT {fields} FROM numbered WHERE pick_no <= {limit}"
    )


def _number(s: str) -> int:
    if s.isdigit():
        return int(s)
    return "零一二三四五六七八九十".index(s.replace("两", "二"))


_COUNT = r"([1-9][0-9]{0,3}|[一二两三四五六七八九十])"


def _by_currency(q, e, where):
    """各账号、交易币种内的统计与跨账号排名共享基础分组键。"""
    if not q.needs("交易币种|流水币种|按币种|每个币种|各币种", "本金") or q.needs(
        "开户渠道|支付渠道|持有人|账户币种|对方|分日|每天|每日|同比|上一笔|最少金额|最小金额"
    ):
        return
    amount = f"t.{e['trans_amount']}"
    keys = f"t.{e['account_no']}, t.{e['currency_code']}"
    grouping = f"t.{e['account_no']} AS acct_key, t.{e['currency_code']} AS unit_key"
    base = f"FROM {e} t WHERE {where}"
    limit = q.flow.rank_limit
    if not limit and q.needs("最高.{0,3}次高", "两档|二档|2档"):
        limit = 2
    if (
        limit
        and q.window("rank", "dense")
        and q.needs(
            "并列|同档|同一档",
            "不跳号|连续编号|同档|同一档|密集排名",
            "排名|名次|档位|排行|榜|排在",
        )
        and not q.needs(
            "从低到高|最低|按账号(?:排序|破|升序)|仅保留一个|仅取一个|只取一个|从[0零]开始|笔数|大于|小于|至少|超过|倒数|不保留并列|排除最高|不列档位|不显示名次|不含排名|无需排名|不输出排名|不用排名|不用列出档位|只要账号|排除次高|不跳号以外"
        )
    ):
        grouped = f"SELECT {grouping}, SUM({amount}) AS principal_total {base} GROUP BY {keys}"
        sql = _ranked(
            grouped,
            "unit_key, acct_key, principal_total, pick_no",
            "unit_key",
            "principal_total DESC",
            limit=limit,
            dense=True,
        )
        return Candidate(
            sql,
            "按币种内的账号累计金额连续排名，在最外层筛选档位。",
            4,
            stages=("账号与币种汇总", "币种内密集排名", "按名次过滤"),
        )

    minimum = re.search(rf"(?:至少|最低|>=)(?:有)?(?:成功)?{_COUNT}笔", q.text)
    if (
        minimum
        and q.needs(
            "最大|最高",
            "其余|其他|剩余|余下",
            "之和|合计|总和|加总",
            "多出|差额|多了|超出",
            "超过|还多|高于|大于",
        )
        and not q.needs(
            "次大|不高于|不大于|低于|不多于|大于等于|小于|前两|前二|不超过|等于|倍|比例|除以|少于|(?:多出|超出|超过)[0-9]|(?:其余|其他).{0,6}超过最大"
        )
    ):
        # 最大一笔只从总数扣一次。并列时也不可按金额去重。
        peak = f"MAX({amount})"
        rest = f"(SUM({amount}) - {peak})"
        sql = (
            f"SELECT {keys}, {peak} AS peak_amount, {peak} - {rest} AS excess_amount "
            f"{base} GROUP BY {keys} HAVING COUNT(*) >= {_number(minimum[1])} AND {peak} > {rest}"
        )
        return Candidate(
            sql,
            "在满足最低笔数的账号和币种内，比较最大单笔与其余交易合计。",
            4,
            stages=("组内最大值与总和", "比较其余笔合计"),
        )

    threshold = re.findall(
        r"(达到或超过|达到|不低于|至少|>=|突破|超过|大于|>)([0-9]{1,14}(?:\.[0-9]{1,4})?)(?![.0-9万千百亿%])",
        q.text,
    )
    if (
        len(threshold) == 1
        and q.window("running")
        and _unique_key(e.fields, e["trans_no"].lower())
        and q.needs(
            "首次|第一次|首笔",
            "累计|累加",
            "交易单号",
            "创建时间|发生时间",
            "升序|从小到大|从早到晚",
        )
        and not q.needs(
            "降序|逆序|从晚到早|从大到小|不超过|小于|首次之后|只计正|达标前|没达标|未达标|未达到|未满|不达标"
        )
    ):
        word, value = threshold[0]
        op = ">" if word in ("突破", "超过", "大于", ">") else ">="
        sequence = f"t.{e['create_time']}, t.{e['trans_no']}"
        sql = (
            f"WITH accumulated AS (SELECT {grouping}, t.{e['trans_no']} AS event_key, t.{e['create_time']} AS created_at, "
            f"SUM({amount}) OVER (PARTITION BY {keys} ORDER BY {sequence} ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS running_amount {base}), "
            "qualified AS (SELECT acct_key, unit_key, event_key, running_amount, "
            "ROW_NUMBER() OVER (PARTITION BY acct_key, unit_key ORDER BY created_at, event_key) AS pick_no "
            f"FROM accumulated WHERE running_amount {op} {value}) "
            "SELECT acct_key, unit_key, event_key, running_amount FROM qualified WHERE pick_no = 1"
        )
        return Candidate(
            sql,
            "以交易时间和交易单号稳定排序，在累计窗口外按阈值取首次达标记录。",
            4,
            stages=("逐笔累计", "筛选达标记录", "每组取最早一笔"),
        )


def _history(q, e, a):
    status = q.ledger.partition_status
    if (
        status
        and q.needs("账户类型", "账户币种|类型和币种|类型、币种")
        and not q.needs(
            "开户渠道|账户状态|只列有|仅显示有|全是成功|总账户数|总账号数|账号总数|所有账户数"
        )
    ):
        subject = f"a.{a['account_no']}"
        dims = f"a.{a['account_type']}, a.{a['currency_code']}"
        sql = (
            f"WITH history_flags AS (SELECT t.{e['account_no']} AS acct_key, "
            f"MAX(CASE WHEN t.{e['trans_status']} = {e.code('trans_status', status)} THEN 1 ELSE 0 END) AS seen "
            f"FROM {e} t WHERE {_active(e, 't')} GROUP BY t.{e['account_no']}) "
            f"SELECT {dims}, SUM(CASE WHEN h.seen = 1 THEN 1 ELSE 0 END) AS hits, "
            "SUM(CASE WHEN h.seen = 0 THEN 1 ELSE 0 END) AS misses, "
            "SUM(CASE WHEN h.seen IS NULL THEN 1 ELSE 0 END) AS idle "
            f"FROM {a} a LEFT JOIN history_flags h ON h.acct_key = {subject} "
            f"WHERE {_active(a, 'a')} GROUP BY {dims}"
        )
        return Candidate(
            sql,
            f"按账户汇总是否有过{status}，无流水账户另列，三类互斥。",
            5,
            stages=("按本方账号判断状态", "按账户维度分类计数"),
        )


def _transfer(q, e, a, where):
    ledger = q.ledger
    if ledger.positive_side and ledger.direction == "双向" and q.needs("转账|转入|转出"):
        field = {
            "用户ID": "user_id",
            "类型": "account_type",
            "风险等级": "risk_level",
            "开户渠道": "open_channel",
        }[ledger.party_attribute]
        outgoing = e.code("trans_type", "转账支出")
        incoming = e.code("trans_type", "转账收入")
        if outgoing == incoming:
            return
        own, peer = e["account_no"], e["opposite_account_no"]
        kind = f"t.{e['trans_type']}"
        payer = f"CASE WHEN {kind} = {outgoing} THEN t.{own} ELSE t.{peer} END"
        payee = f"CASE WHEN {kind} = {outgoing} THEN t.{peer} ELSE t.{own} END"
        first, second = ("r", "p") if ledger.receiver_first else ("p", "r")
        aliases = {"p": "payer", "r": "recipient"}
        roles = ", ".join(f"{ref}.{a[field]} AS {aliases[ref]}_{field}" for ref in (first, second))
        principal = f"t.{e['trans_amount']}"
        value = f"CASE WHEN {kind} = {e.code('trans_type', ledger.positive_side)} THEN {principal} ELSE -{principal} END"
        sql = (
            f"SELECT {roles}, t.{e['currency_code']}, SUM({value}) AS net_delta FROM {e} t "
            f"JOIN {a} p ON p.{a['account_no']} = {payer} AND {_active(a, 'p')} "
            f"JOIN {a} r ON r.{a['account_no']} = {payee} AND {_active(a, 'r')} "
            f"WHERE {where} AND {kind} IN ({outgoing}, {incoming}) "
            f"GROUP BY p.{a[field]}, r.{a[field]}, t.{e['currency_code']}"
        )
        return Candidate(
            sql,
            "按方向映射收付双方，再按指定符号累计本金，允许单边流水。",
            4,
            stages=("角色与方向绑定", "两端分别匹配", "按币种计算差额"),
        )

    if (
        (q.flow.kind == "转账支出" or q.needs("成功的?转账支出", "独立入账|分别入账"))
        and {"本方", "对方"} <= set(q.plan.roles)
        and q.needs(
            "本方.{0,8}[流转]出",
            "对方.{0,8}[流转]入",
            "[流转]入本金",
            "[流转]出本金",
            "[流转]入.{0,8}减去?.{0,3}[流转]出",
            "账户币种",
            "同币种|币种相同|币种一致",
            "(?:另一端|对方|一端).{0,8}(?:也照?算|也计|也保留|也要算|也要计)|不要求.{0,6}匹配",
            "所有|每个|每户|全部",
            "(?:填|记|补|写|按|算作)[零0]",
        )
        and not q.needs(
            "收入流水|转账收入|双方都|两端都|只列有|只看有|正本金|绝对值|大于|小于|笔数|不算|不计|"
            "风险|零值不列|排除自转|不含自转|净额不为|只列非零|开户渠道|[流转]出.{0,5}减[流转]入|"
            "本方[^,。;]{0,6}[转流]入|对方[^,。;]{0,6}[转流]出|收入记录|方向相反"
        )
    ):
        # 一条支出即可产生两个端点。无需匹配另一条收入记录，也无需另一端账户存在。
        edges = []
        for key, credit, debit in [
            ("account_no", "0", f"t.{e['trans_amount']}"),
            ("opposite_account_no", f"t.{e['trans_amount']}", "0"),
        ]:
            edges.append(
                f"SELECT t.{e[key]} AS acct_key, t.{e['currency_code']} AS unit_key, {credit} AS received, {debit} AS sent FROM {e} t WHERE {where} AND t.{e['trans_type']} = {e.code('trans_type', '转账支出')}"
            )
        keys = f"a.{a['account_no']}, a.{a['currency_code']}"
        inc = "COALESCE(SUM(x.received), 0)"
        out = "COALESCE(SUM(x.sent), 0)"
        totals = [f"{inc} AS total_in", f"{out} AS total_out"]
        if q.needs("[流转]出本金.{0,6}[流转]入本金"):
            totals.reverse()
        sql = (
            f"WITH endpoints AS ({' UNION ALL '.join(edges)}) SELECT {keys}, {', '.join(totals)}, "
            f"{inc} - {out} AS net_in FROM {a} a LEFT JOIN endpoints x ON x.acct_key = a.{a['account_no']} "
            f"AND x.unit_key = a.{a['currency_code']} WHERE {_active(a, 'a')} GROUP BY {keys}"
        )
        return Candidate(
            sql,
            "每笔支出的本方记流出、对方记流入，按端点分别核对账户和币种。",
            5,
            stages=("单笔映射两端", "保留所有账户", "按账号币种求净额"),
        )


def _channel(q, e, a, where):
    channel = f"t.{e['pay_channel']}"
    holder = f"a.{a['user_id']}"
    join = f"FROM {e} t JOIN {a} a ON a.{a['account_no']} = t.{e['account_no']} WHERE {where} AND {_active(a, 'a')}"
    cutoff = re.search(rf"(?:至少|达到|>=){_COUNT}个?(?:不同(?:的)?)?支付渠道", q.text)
    if (
        q.flow.status in ("any", "成功")
        and q.needs(
            "交易日|有流水的天数",
            "天数|多少天|几天",
            "创建时间|发生时间",
            "用户ID",
            "没交易|无交易|没有交易|无流水|没有流水",
            "填0|补0|写0|记0|填零|补零|写零|记零",
        )
        and not q.needs("交易币种|账户币种|按月|连续|全部天数|占比|开户渠道|笔数")
        and (cutoff or q.needs("不止一个支付渠道|多个不同支付渠道|多渠道"))
    ):
        minimum = _number(cutoff[1]) if cutoff else 2
        date = f"DATE(t.{e['create_time']})"
        sql = (
            f"WITH daily_usage AS (SELECT t.{e['account_no']} AS acct_key, {date} AS day_key, "
            f"COUNT(DISTINCT {channel}) AS methods FROM {e} t WHERE {where} GROUP BY t.{e['account_no']}, {date}) "
            f"SELECT a.{a['account_no']}, {holder}, COUNT(d.day_key) AS days_used, "
            f"COUNT(CASE WHEN d.methods >= {minimum} THEN 1 END) AS qualified_days FROM {a} a "
            f"LEFT JOIN daily_usage d ON d.acct_key = a.{a['account_no']} "
            f"WHERE {_active(a, 'a')} GROUP BY a.{a['account_no']}, {holder}"
        )
        return Candidate(
            sql,
            "按账号和自然日先数不同渠道，再分别统计交易日和满足渠道数阈值的天数。",
            4,
            stages=("按日去重渠道", "按账户计天数"),
        )
    if q.flow.status != "成功" or q.needs("按币种|开户渠道|按天|对方|未匹配|只看高风险"):
        return
    if q.needs(
        "中高风险|中风险和高风险", "总数|总人数", "其中", "去重|不同持有人", "匹配|找得到"
    ) and not q.needs("只看中高|只统计中高|占比|全部账户都是|低风险|仅限中高"):
        mid, high = (a.code("risk_level", v) for v in ("中", "高"))
        codes = re.findall(r"风险等级(?:编码)?(?:为|是|=)(\d+)(?:或|和|、)(\d+)", q.text)
        if mid == high or any({left, right} != {mid, high} for left, right in codes):
            return
        sql = (
            f"SELECT {channel}, COUNT(DISTINCT {holder}) AS holder_total, "
            f"COUNT(DISTINCT CASE WHEN a.{a['risk_level']} IN ({mid}, {high}) THEN {holder} END) AS elevated "
            f"{join} GROUP BY {channel}"
        )
        return Candidate(
            sql,
            "总人数和风险子集分别按账户持有人去重。",
            3,
            stages=("本方账户关联", "按支付渠道条件去重"),
        )
    if q.needs(
        "最常用|笔数最多|次数最多",
        "并列|相同",
        "字典序最小|字典序升序|名称最小",
        "全部成功笔数|成功的?总笔数|成功总数|总成功笔数|所有渠道.{0,6}成功笔数",
        "所有币种|跨币种|不分币种|币种(?:都|一起)?(?:合并|合计|合起来)",
    ) and not q.needs(
        "每个账号|按账号|前[两二2三3]|并列都|全部并列|字典序最大|金额|本金|分币种统计|按交易币种|每个币种"
    ):
        counts = f"SELECT {holder} AS holder_key, {channel} AS channel_key, COUNT(*) AS used_count {join} GROUP BY {holder}, {channel}"
        sql = _ranked(
            counts,
            "holder_key, channel_key, used_count, total_count",
            "holder_key",
            "used_count DESC, channel_key ASC",
            extra=", SUM(used_count) OVER (PARTITION BY holder_key) AS total_count",
        )
        return Candidate(
            sql,
            "先合并持有人全部账户的渠道使用量，再计算总笔数和使用量首位。",
            4,
            stages=("按持有人与渠道统计", "持有人内合计和排名", "按名次过滤"),
        )


def _channel_activity(q, e, where):
    """活动总体取成功流水。笔数和账号数的去重层不同，子集条件不能改变总体。"""
    if not q.needs("本方", "去重|不同|不重复", "其中|之中|里面") or q.needs(
        "对方|持有人|用户|按币种|(?<!不)分币种|按交易币种|开户渠道|本金|交易类型|至少|大于|小于|次数最多|"
        "(?:只|仅)(?:显示|列出?|看|统计|算|取|保留)有?(?:漏填|缺失|未填|首次|新增|缺单号)|不去重|重复计|"
        "只列有|只看有|只统计有|未填.{0,3}除外|不包含缺|排除缺|每个币种|每种币种|"
        "(?:无|没有|未发生)(?:成功|交易).{0,8}(?:也要|也保留|也列|也显示)|含已删"
    ):
        return
    channel, owner = f"t.{e['pay_channel']}", f"t.{e['account_no']}"
    if q.needs(
        "外部(?:支付)?渠道单号|外部交易单号",
        "漏填|缺少|缺失|未填|没填|缺单号",
        "NULL",
        "空串|空字符串",
        "成功.{0,5}笔数",
        "(?:漏填|缺失|未填|缺单号|没填).{0,4}笔数",
    ) and not q.needs(
        "(?:NULL|空串|空字符串).{0,3}不(?:算|计|含|包括)|仅算|只算NULL|空格|空白|非空|另给|已填|不为空|每天|每日|日期|币种"
    ):
        if _identifier_type(e.field("out_trans_no")) != "text":
            return
        external = f"t.{e['out_trans_no']}"
        missing = f"{external} IS NULL OR LENGTH({external}) = 0"
        return Candidate(
            f"SELECT {channel}, COUNT(*) AS successes, COUNT(CASE WHEN {missing} THEN 1 END) AS missing_count, "
            f"COUNT(DISTINCT CASE WHEN {missing} THEN {owner} END) AS affected_accounts "
            f"FROM {e} t WHERE {where} GROUP BY {channel}",
            "保留有成功流水的每个渠道，在条件计数中区分缺少外部单号的笔数和受影响的账号数。",
            4,
            stages=("筛选成功流水", "按渠道统计全体与缺失子集"),
        )
    if q.needs(
        "每天|每日|按天|自然日|按日",
        "创建时间|发生时间",
        "账号数|账号数量|多少账号",
        "(?:首次|第一次|头一次).{0,6}(?:该|这个|此|本)(?:支付)?渠道|(?:该|这个|此|本)(?:支付)?渠道.{0,4}(?:首次|第一次|头一次)",
        "(?:首次|第一次|头一次)[^,。;]{0,10}成功",
        "所有币种|全部币种|不分币种|跨币种|币种合并",
    ) and not q.needs(
        "全平台|任意渠道|跨渠道|全局|开户|注册|回访|重复交易|非首次|不是首次|首次之前|外部|笔数|没有交易|补零|填0|"
        "不是第一次|首次不论|不限状态|与状态无关|不分状态|最后一次"
    ):
        # 先压成每个渠道、账号、日唯一的一行，避免同一天多笔重复贡献。
        if e.field("account_no").get("is_nullable") or e.field("create_time").get("is_nullable"):
            return
        day = f"DATE(t.{e['create_time']})"
        events = (
            f"SELECT {channel} AS method_key, {day} AS calendar_day, "
            f"ROW_NUMBER() OVER (PARTITION BY {channel}, {owner} ORDER BY {day}) AS day_index "
            f"FROM {e} t WHERE {where} GROUP BY {channel}, {owner}, {day}"
        )
        return Candidate(
            f"SELECT method_key, calendar_day, COUNT(*) AS active_total, "
            f"COUNT(CASE WHEN day_index = 1 THEN 1 END) AS first_total FROM ({events}) activity "
            "GROUP BY method_key, calendar_day",
            "每个账号在各渠道分别记录首次成功日，同日多笔合并后计算当天总账号和新增账号。",
            4,
            stages=("按渠道账号与自然日去重", "渠道内标记首日", "汇总每天的账号"),
        )


def _listed_transfers(q, e, catalog, where):
    """名单是集合，重复的名单项不能放大交易笔数。"""
    if not (
        {"listing", "event"} <= set(q.flow.active_roles)
        and q.needs(
            "转账",
            "转账支出|支出流水",
            "转账收入|收入流水",
            "交易币种|流水币种",
            "总笔数|全部(?:成功的?)?(?:转账|交易|流水)?笔数",
            "命中.{0,3}笔数",
            "命中.{0,8}本金",
            "合计|总额|总和|总计",
            "不考虑到期|忽略到期|不管是否到期|不看到期|过期的也算",
            "记[0零]|填[0零]|补[0零]",
            "对象ID|对象编号",
        )
    ) or q.needs(
        "用户|持有人|录入|场景|限制|未过期|未到期|有效期|交易时间|当天|按天|按日|支付渠道|未命中笔数|风险等级|每个账号|"
        "(?:仅|只)(?:统计|算|看|保留|列出?)(?:已?命中|转账)|(?:不算|不含|不计|排除|忽略|不包括)转账|"
        "未命中(?:流水|交易|转账)的?本金|未命中的?笔数|不含未命中|按账号|按对象|去重笔数|"
        "(?:仅|只|不计|排除|不算|忽略|不含)(?:算|看|统计)?(?:支出|收入)流水|仅看已命中|不计未命中"
    ):
        return
    sides = [key for key in ("本方", "对方") if key in q.plan.roles]
    codes = re.findall(
        r"(?:对象|名单|(?<=对照)|(?<=匹配))类型(?:编码)?(?:为|是|=)([0-9]+)(?![\d、或和.])",
        q.text,
    )
    if len(sides) != 1 or not q.needs(sides[0] + "(?:资金)?账[号户]") or len(codes) != 1:
        return
    listing = catalog.table("target_type", "target_id", "is_deleted", "expire_time")
    # 只有用户要求的对象编码已由注释确认为账号或卡号时才能按账号匹配。
    kind = listing.field("target_type")
    declared = {_enum(kind, label) for label in ("资金账号", "账号", "银行卡", "银行卡号")}
    if codes[0] not in declared:
        return
    account_key = "opposite_account_no" if sides[0] == "对方" else "account_no"
    if _identifier_type(e.field(account_key)) != _identifier_type(listing.field("target_id")):
        return
    account = e[account_key]
    debit, credit = (e.code("trans_type", kind) for kind in ("转账支出", "转账收入"))
    members = Layer(
        listing,
        dict(member_id=f"b.{listing['target_id']}"),
        alias="b",
        where=(_active(listing, "b"), f"b.{listing['target_type']} = {codes[0]}"),
        distinct=True,
        label="限定名单对象集合",
    )
    unit = f"t.{e['currency_code']}"
    amount = conditional("x.member_id IS NOT NULL", layers.amount(e, "trans_amount"))
    return Layer(
        e,
        dict(
            unit_key=unit,
            transfers="COUNT(*)",
            matched_count="COUNT(x.member_id)",
            matched_amount=f"SUM({amount})",
        ),
        alias="t",
        joins=(Join(members, "x", f"x.member_id = t.{account}", left=True),),
        where=(where, f"t.{e['trans_type']} IN ({debit}, {credit})"),
        group=(unit,),
        label="逐笔匹配后按交易币种汇总",
    ).candidate(f"先限定名单对象的类型并去重，再用流水{sides[0]}账号判断命中，保留未命中转账。")


def _balance_distance(q, e, a, where):
    """先保留账户全集，再对每个账户的合格交易做选行。"""
    if not q.needs(
        "每个|各个|逐户|各账号|每户",
        "本方",
        "交易后.{0,3}余额|流水后.{0,3}余额",
        "可用余额",
        "绝对值",
        "相差最大|差额.{0,6}最大|差距最大|偏差最大|差值.{0,6}最大",
        "账户币种",
        "币种相同|同币种",
        "并列|相等|相同.{0,4}时",
        "交易单号.{0,4}(?:最小|升序)",
        "保留|也列出|也要",
        "NULL|留空",
    ) or q.needs(
        "对方|用户|本金|黑名单|金额|转账|渠道|冻结|只列有|并列都|第一笔|最早|最近|填0|记0|不保留|不留空|不相同|不同币种|差额最小|只看有|笔数|"
        "不(?:用|按|取|看|计算).{0,4}绝对值|不要求|非同币种|交易单号.{0,4}最大|只统计|大于|小于|超过|"
        "不含无流水|排除无流水|空值补|已注销|只保留有|不含没有|差额原值|带符号"
    ):
        return
    if not _unique_key(e.fields, e["trans_no"].lower()):
        return
    src = (
        f"SELECT a.{a['account_no']} AS acct_key, a.{a['currency_code']} AS unit_key, "
        f"t.{e['trans_no']} AS event_key, ABS(t.{e['balance_after']} - a.{a['balance']}) AS gap_amount "
        f"FROM {a} a LEFT JOIN {e} t ON t.{e['account_no']} = a.{a['account_no']} "
        f"AND t.{e['currency_code']} = a.{a['currency_code']} AND {where} WHERE {_active(a, 'a')}"
    )
    return Candidate(
        _ranked(
            src,
            "acct_key, unit_key, event_key, gap_amount",
            "acct_key",
            "gap_amount DESC, event_key ASC",
        ),
        "保留无交易账户，按本方同币种交易的余额偏差绝对值排名，同值取最小单号。",
        4,
        stages=("匹配账户和同币种交易", "按账户排序", "选取每组首行"),
    )


def _party_activity(q, e, a, where):
    """单向转账明细与指定角色的全量交易次数，两个统计范围彼此独立。"""
    direction = q.flow.kind
    if (
        direction not in ("转账支出", "转账收入")
        or not q.needs(
            "逐笔|每笔|每一笔",
            "交易单号",
            "(?:两端|双方|两个账[户号]).{0,6}(?:匹配|找到|查到)",
            "全部交易类型|所有交易类型|不限交易类型|不分交易类型|交易类型(?:一起|合并)",
            "类型和币种|类型及币种|所有币种|全部币种|不分币种|不限币种",
            "成功.{0,4}笔数|成功次数|成功流水数|成功交易数",
            "填[零0]|记[零0]|补[零0]",
        )
        or q.needs(
            "同币种|转账次数|本金|黑名单|渠道|只统计转账|只算转账|只看转账|没匹配|不要求|不用匹配|无需匹配|截至|当时|之前|之后|按用户|其他账号|名下|"
            "只看有|不必|除本笔|不含本笔|至少|排除自转|同一用户|大于|小于|超过|"
            "仅此币种|分日|每天|每日|按天|按日|当笔|之前的|当天|交易日期|同一个人|不含自身"
        )
    ):
        return
    roles = re.findall(r"([付收]款)(?:方|人)?的?用户ID", q.text, re.I)
    subject = re.findall(
        r"([付收]款)(?:方|人)?的?(?:资金)?账[户号](?:在(?:整个|全部)?统计期(?:间)?|.{0,3})(?:作为|当作|作)本方",
        q.text,
    )
    if len(roles) != 2 or set(roles) != {"付款", "收款"} or len(subject) != 1:
        return
    parties = layers.bind_parties(q, e, a, _active)
    if not parties:
        return
    labels = {"付款": "payer_id", "收款": "payee_id"}
    usage = layers.by_account(e, where, "COUNT(*)", "按账号统计全部成功交易")
    return Layer(
        e,
        {
            "event_no": f"t.{e['trans_no']}",
            **{labels[r]: parties.users[r] for r in roles},
            "activity_count": "COALESCE(u.n_values, 0)",
        },
        alias="t",
        joins=(
            *parties.joins,
            Join(usage, "u", f"u.subject = {parties.keys[subject[0]]}", left=True),
        ),
        where=(where, f"t.{e['trans_type']} = {e.code('trans_type', direction)}"),
        label="逐笔匹配收付款人及指定角色的使用次数",
    ).candidate(
        f"先统计每个账号以本方身份成功交易的次数，再逐笔匹配收付双方并取{subject[0]}账户的次数。"
    )


def _compile(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    if catalog.dialect not in ("mysql", "sqlite") or not plan.has(r"交易|流水|转账"):
        return
    ir = plan.ir
    text = _normalise(ir.text)
    flow = transaction_check(text)
    if not flow.active:
        return
    q = _Request(plan, ir, text, flow, ledger_intent(text))
    e = catalog.table("trans_no", "trans_status", "account_no", "is_deleted")
    active = _active(e, "t")

    def accounts(peer):
        return _accounts(catalog, e, peer=peer)

    def detail_owner():
        owner = accounts(False)
        catalog.check_join_keys(e, owner, {(e["account_no"], owner["account_no"])})
        return owner

    if detail := compile_detail(q, e, active, detail_owner, _active):
        return detail
    if "event" not in flow.active_roles:
        return
    where = active
    if flow.status == "成功":
        where += f" AND t.{e['trans_status']} = {e.code('trans_status', '成功')}"

        if layered := compile_rollups(q, e, where, accounts, _active):
            return layered
    if any(w.previous_only or w.operation == "previous" for w in plan.windows):
        return
    if simple := compile_summary(q, e, active, accounts, _active):
        return simple
    if plan.ratio:
        return
    if flow.status == "成功":
        proposal = compile_metrics(q, e, where, accounts, _active) or layers.compile_activity(
            q, e, where, accounts, _active
        )
        if proposal:
            return proposal
    if any(
        re.search("仅保留|只算|只查|只取|只看|只要|仅看|仅算", part)
        and re.search("正数|正值|大于|高于|不为|至少|非空|不为空|只看本方", part)
        for part in plan.filters
    ):
        return
    if (
        not q.needs("账号|账户")
        or q.needs(
            "已有SQL|跨库|租户|权限|最近|近[0-9一二三四五六七八九十]+天|本周|本年|本月|上月|昨天|今天|期间|截至|人民币|美元|港币|CNY|USD|EUR|手续费|实际金额|退款|红包|充值|提现|仅限|额外|另列|另加|降序排列|只取前|只列前|保留已删|包括已删|不用过滤|正常账户|企业账户|个人账户|子账户|按年|按月|只统计当天|"
            "今年|去年|范围内|[0-9]{4}[-年/]|同日|本季度|上周|[0-9]+月[0-9]+日|"
            "不需要|不必|跳过|额外|只算正|正数|正值|不为零|单笔超过|不含零|不包括零|不计零|"
            "另算|也列出本金|再列|多列|降序输出|按.{0,8}排序|指定|一个月|前[0-9]+天|批次|只看当天|微信|支付宝|银联|"
            "同时返回|同时输出|另给|多给|加一列|再加|排除已删除以外|不排除已删|不忽略已删|不剔除已删|"
            "不排除删除|全部状态|只查已删|只看已删|渠道编码|仅统计今天|不管删除"
        )
        or (q.needs("当日") and not q.needs("支付渠道", "首次|第一次|头一次", "自然日|每日|每天"))
    ):
        return
    if q.ledger.partition_status and not q.needs("黑名单|余额"):
        return _history(q, e, _accounts(catalog, e))
    if flow.status not in ("成功", "any") or q.needs("失败|未成功|已撤销|处理中|不成功|非成功"):
        return
    if q.needs("黑名单"):
        if flow.status == "成功" and not q.needs("余额"):
            return _listed_transfers(q, e, catalog, where)
        return
    if q.needs("余额"):
        if flow.status == "成功" and q.both:
            return _balance_distance(q, e, _accounts(catalog, e), where)
        return
    if q.needs("转账|转入|转出|支出流水|收入流水"):
        if flow.status == "成功" and q.both and q.needs("本金"):
            return _transfer(q, e, _accounts(catalog, e, peer=True), where)
        if flow.status == "成功" and q.both and q.needs("付款", "收款", "笔数|次数|流水数|交易数"):
            return _party_activity(q, e, _accounts(catalog, e, peer=True), where)
        return
    if q.needs("支付渠道"):
        if q.both and ("持有人" in plan.roles or q.needs("用户ID")):
            return _channel(q, e, _accounts(catalog, e), where)
        if flow.status == "成功" and set(flow.active_roles) == {"event"}:
            return _channel_activity(q, e, where)
        return
    if flow.status == "成功" and q.needs("账号") and not q.needs("风险|持有人|开户|匹配"):
        return _by_currency(q, e, where)


def build(plan: QueryPlan, catalog: Catalog) -> Candidate | None:
    """元数据无法证明键、枚举或来源唯一时，交还普通生成链。"""
    try:
        return _compile(plan, catalog)
    except (ValueError, KeyError):
        return None
