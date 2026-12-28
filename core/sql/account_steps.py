"""按明细、分区和输出粒度组合画像、资金账户和名单的统计。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .step_scope import consume, finish, bind_columns, project as _project

from ..chain.query_plan import QueryPlan
from .account_candidates import _flag
from .aggregate_repair import _unique_key
from .candidate_plan import Candidate, Catalog
from .detail_predicates import _numeric
from .filter_repair import _enum
from .relational import Join, Layer, conditional, number, over
from .transaction_candidates import _identifier_type

_NUM = r"([一二两三四五六七八九十]{1,3}|[1-9][0-9]{0,4})"
_ACCOUNT = r"(?:(?:资金)?账户|户)"
_NO = r"(?:资金)?(?:账号|账户号)"
_LIST = r"(?:用户)?(?:黑)?名单"
_UNIT = r"(?:账户)?币种"
_OWNER = r"(?:(?:持有人|户主)的?)?用户ID"
_SCORE = r"(?:RFM)?(?:分数|评分|得分)"
_TICKETS = r"(?:客服)?工单"
_MARKER = r"(?:依次)?(?:列出|输出|展示|列明|给出|给我|返回(?!NULL)|附上|分别看(?=这两)|(?<![^。!?,;])(?:请)?要(?=[^,。;!?]*、))"
_SEPARATOR = r"、|,?(?:以及|还有|(?<!涉)及|与)|(?<![总之])和(?!计)"
_GLUE = (
    r"[,。;!?、:]|我想知道|帮我|请|想|一下|按照|根据|分别|查询|统计|汇总|看看|找出|"
    r"为准|所有|全部|哪些|每个|各个|每种|每位|每|各|的|有|是|以|按|在|看|查|用|"
    r"从|把|对|做|里|中|内|和|与|且|并|先|再"
)


def _require(ok):
    if not ok:
        raise ValueError("账户查询的条件或输出无法唯一绑定")


@dataclass
class _Scope:
    """每个限定都要绑定一次。截取后留出分隔符，避免把左右词语拼成新条件。"""

    text: str

    def take(self, pattern, *, optional=False):
        self.text, match = consume(self.text, pattern, optional=optional, keep_offsets=True)
        return match

    def finish(self, *terms):
        finish(self.text, _GLUE, *terms)

    def columns(self, labels, *, required=None):
        """只认一份完整清单，逐项绑定后按提问次序投影。括注仍须满足字段语义。"""
        m = self.take(rf"{_MARKER}:?([^,。;!?]+(?:,(?:以及|还有|及|与|和)[^,。;!?]+)*)")
        items = re.split(rf"(?:{_SEPARATOR})(?![^()]*\))", m[1])
        if items[0] in ("这两项", "这两列", "这两个字段"):
            dims = re.search(r"按([^,。;!?、]+)、([^,。;!?、]+)$", m.string[: m.start()])
            _require(dims)
            items[:1] = dims.groups()
        return bind_columns(items, labels, labels if required is None else required)

    def active(self, *, both=False, listing=False):
        """双表联合限定与单表限定分别处理，不能从账户状态推断名单状态。"""
        active = r"(?:未|没(?:有)?)删除?|(?:排除|跳过|剔除|去掉|忽略)(?:所有)?已删除?(?:记录|项)?"
        deleted = r"(?:已删除?|删除过)的?"
        skip = r"(?:不参与|不算|跳过|不计|排除)"
        if both:
            pair = rf"(?:{_LIST}[和与及、]{_ACCOUNT}|{_ACCOUNT}[和与及、]{_LIST}|两表|两边|双方)"
            if self.take(
                rf"{pair}(?:都|均|一律)?(?:只看|只取)?(?:{active})|"
                rf"(?:{active})的?{pair}|{deleted}{pair}(?:都|均)?{skip}",
                optional=True,
            ):
                return
        for noun in (_ACCOUNT, _LIST) if both else ((_LIST,) if listing else (_ACCOUNT,)):
            pattern = rf"(?:{active})的?{noun}|{noun}(?:都|均)?(?:{active})|{deleted}{noun}(?:都|均)?{skip}"
            if not both:
                pattern += rf"|(?:{active})的?(?:记录|条目)|{deleted}记录{skip}"
                if not listing:
                    pattern += rf"|(?:{active})"
            self.take(pattern)

    def expiry(self):
        self.take(
            rf"(?:不管|不论|无论)(?:{_LIST})?是否(?:过期|到期)(?:都算|都要)?|"
            rf"(?:过期|到期)与否(?:无关|都算)|不看到期(?:时间)?|不看过期时间|忽略有效期|"
            rf"(?:已)?过期的?(?:{_LIST})?(?:也算|也要|也参与|也保留)"
        )


def _unique(src, key):
    _require(_unique_key(src.fields, src[key].lower()) and not src.field(key).get("is_nullable"))


def _metric(source, key):
    return _numeric(source, source[key])


def _calendar(source, key, *, nullable=False):
    field = source.field(key)
    _require(nullable or not field.get("is_nullable"))
    _require(
        re.match(
            r"(?i)(?:date|datetime|timestamp|text|varchar|char)\b", field.get("column_type") or ""
        )
    )
    return source[key]


def _period(field, size):
    return f"SUBSTR({field},1,{size})"


def _period_label(text):
    monthly = re.search(r"年月|月份|每月|各月|逐月|按月", text)
    yearly = re.search(r"每年|各年|逐年|按年(?!月)|年份", text)
    _require(bool(monthly) != bool(yearly))
    if monthly:
        return 7, r"(?:年月|月份)(?:\(YYYY-MM\))?", r"年月|月份|每月|各月|逐月"
    return 4, r"(?:四位数?的?)?(?:年份|年度)(?:\(YYYY\))?", r"每年|各年|逐年|年份|按年"


def _daily_rollup(plan, cat):
    size, period_label, units = _period_label(plan.ir.text)
    q = _Scope(plan.ir.text)
    day = r"(?:自然日|每天|按日|按天|每日)"
    total = rf"{_TICKETS}(?:总量|总和|之和|合计|总数)"
    ops = {
        "max_value": "最大|最高|峰值",
        "min_value": "最小|最低|谷值",
        "avg_value": "平均|均值|日均",
    }
    labels = {"period_key": period_label, "days_seen": r"(?:有记录的?)?(?:天数|日数)"}
    for key, pat in ops.items():
        labels[key] = rf"(?:(?:日|每天|每日)?{total}的?)?(?:{pat})值?"
    names = q.columns(labels, required=("period_key", "days_seen"))
    _require(len(names) > 2)
    q.take("事件日期")
    q.take(day)
    q.take(total)
    q.finish(
        units,
        r"用户画像|画像|按月" if size == 7 else "用户画像|画像",
        r"只要当天有(?:用户)?记录就参与日均|(?:只算|只计)有记录的日子",
        r"[零0]工单日也(?:算|要|计入)|工单(?:总数)?为[零0]的天也算",
    )
    src = cat.table("user_id", "event_date", "support_tickets")
    date = _calendar(src, "event_date")
    if not re.match(r"(?i)date\b", str(src.field("event_date").get("column_type", ""))):
        date = _period(date, 10)
    daily = Layer(
        src,
        {"day_key": date, "daily_value": f"SUM({_metric(src, 'support_tickets')})"},
        group=(date,),
        label="按有记录的自然日汇总工单，不丢失零值日",
    )
    period = _period("day_key", size)
    values = {"period_key": period, "days_seen": "COUNT(*)"}
    for key in ops:
        function = key.removesuffix("_value").upper()
        values[key] = f"{function}(daily_value)"
    return Layer(
        daily, _project(names, values), alias="d", group=(period,), label="按日汇总结果计算期间统计"
    ).candidate("以自然日为单位计算天数和工单统计。")


def _upper_bound(match):
    op = "<=" if match[1] in ("不超过", "至多") else "<"
    return f"{op}{number(match[2])}"


_BOUND = rf"(不超过|至多|不到|不足|低于|小于|少于){_NUM}分"
_NEW = r"(?:新分数?|调整后(?:的?分数|评分)?)"


def _adjust(q, u):
    names = q.columns(
        {
            "uid": "用户ID",
            "base_score": rf"(?:调整前|原始|原)的?{_SCORE}",
            "tickets": rf"{_TICKETS}(?:量|数|总数)",
            "new_score": _NEW,
        }
    )
    q.take(rf"每(?:多|增加|有)?(?:一|1)?张{_TICKETS}|每(?:个)?{_TICKETS}")
    penalty = q.take(rf"(?:扣除?|减去?|降低|下调|减掉){_NUM}分")
    q.take(r"(?:负数(?:一律)?(?:记成|记为|按|算作)|(?:最低分?|下限)(?:是|为)?)[零0]")
    bound = q.take(rf"{_NEW}(?:还)?{_BOUND}")
    order = ()
    primary = q.take(
        rf"(?:先列|先按|按)?{_NEW}(低的(?:在前)?|升序|从小到大|从低到高|降序|从高到低|从大到小)",
        optional=True,
    )
    if primary:
        tie = q.take(
            r"(?:同分时?|分数相同时?|再)按?用户ID(小的在前|大的在前|升序|降序|从小到大|从大到小)"
        )
        _require(primary.start() < tie.start())
        order = (
            "new_score DESC" if primary[1] in ("降序", "从高到低", "从大到小") else "new_score",
            "uid DESC" if tie[1] in ("大的在前", "降序", "从大到小") else "uid",
        )
    q.finish(_SCORE, r"做回访名单时|假定|假设|就让|人员|用户|人|只取|只保留")
    uid, score, tickets = u["user_id"], _metric(u, "rfm_score"), _metric(u, "support_tickets")
    raw = f"{score}-{number(penalty[1])}*{tickets}"
    values = Layer(
        u,
        {
            "uid": uid,
            "base_score": score,
            "tickets": tickets,
            "new_score": conditional(raw + "<0", "0", raw),
        },
        label="逐人扣分并应用分数下限",
    )
    return Layer(
        values,
        {k: k for k in names},
        alias="s",
        where=("new_score" + _upper_bound(bound),),
        order=order,
        label="应用调整后分数门槛",
    ).candidate("按调整后的分数筛选用户。")


def _profile(plan, cat):
    if not plan.has("RFM"):
        if plan.has("工单") and plan.has("事件日期"):
            return _daily_rollup(plan, cat)
        return
    q = _Scope(plan.ir.text)
    u = cat.table("user_id", "rfm_score")
    _unique(u, "user_id")
    if plan.has("工单"):
        return _adjust(q, u)
    monthly = plan.has("月份|年月|当月|同月")
    prefix = r"(?:同月份?|当月|该月|本月)" if monthly else r"(?:同组|本组|组内|各组)"
    peak_name = rf"{prefix}的?(?:最高分|最大分|最高评分)"
    labels = {
        "uid": "用户ID",
        "score_value": rf"(?:本人|个人)?{_SCORE}",
        "peak_score": peak_name,
        "score_gap": rf"(?:{peak_name}减去?(?:本人|个人)的?{_SCORE}的?)?(?:分差|差距|差额|差值|差)",
    }
    if monthly:
        labels["event_day"] = "事件日期"
    else:
        labels["churn_flag"] = "流失标记"
    names = q.columns(
        labels, required=("uid", "score_value", "event_day" if monthly else "churn_flag")
    )
    if monthly:
        q.take(r"事件日期的?(?:月份|年月)")
        key = _calendar(u, "event_date")
        part = _period(key, 7)
    else:
        q.take(r"流失和未流失|未流失和流失|按流失标记(?:分组)?")
        key = part = u["is_churned"]
    bound = q.take(rf"{peak_name}(?:相差|的?差距|的?分差|差){_BOUND}", optional=True)
    if not bound:
        _require("score_gap" in names)
        q.take(rf"(?:比|与){peak_name}(?:低多少|差多少|相差多少)")
    q.finish(
        r"(?:最高分(?:本人|用户)?|并列最高分)也(?:要|算|保留)|差(?:值)?记[零0]",
        r"用户画像|画像|用户|人|比",
        _SCORE,
    )
    score = _metric(u, "rfm_score")
    peak = over(f"MAX({score})", (part,))
    values = {
        "uid": u["user_id"],
        "score_value": score,
        "event_day" if monthly else "churn_flag": key,
        "peak_score": peak,
        "score_gap": f"{peak}-{score}",
    }
    if bound:
        if "score_gap" in names:
            distance = "score_gap"
        else:
            distance = "peak_score-score_value"
            values.pop("score_gap")
        ranked = Layer(u, values, label="在完整分区上求最高分")
        return ranked.filter_rows(
            "r", names, distance + _upper_bound(bound), label="按与最高分的距离筛选"
        ).candidate("保留达到分区分差要求的全部用户。")
    return Layer(u, _project(names, values), label="分区最高分减个人评分").candidate(
        "在同组用户明细上计算分差。"
    )


def _opened(plan, cat):
    q = _Scope(plan.ir.text)
    size, label, units = _period_label(q.text)
    names = q.columns(
        {
            "period_key": label,
            "channel_key": r"(?:开户)?渠道",
            "holders": r"(?:开过户的?)?(?:不同的?用户|用户(?:ID)?去重|去重用户)(?:人?数|个数|数量)",
            "currencies": r"(?:开过的?)?(?:不同的?币种|币种去重|去重币种)(?:个数|数量|数)",
        }
    )
    q.active()
    q.take(r"(?:创建时间(?:算|作为)开户时间|开户时间|创建时间)")
    q.take("开户渠道")
    q.finish(units, _ACCOUNT, r"做张|开户统计表|开户统计|一行", r"按月" if size == 7 else r"按年")
    a = cat.table("open_channel", "currency_code", "user_id", "is_deleted", "create_time")
    key = _period(_calendar(a, "create_time"), size)
    channel = a["open_channel"]
    values = {
        "period_key": key,
        "channel_key": channel,
        "holders": f"COUNT(DISTINCT {a['user_id']})",
        "currencies": f"COUNT(DISTINCT {a['currency_code']})",
    }
    return Layer(
        a,
        _project(names, values),
        where=(f"{_flag(a, 'is_deleted')}=0",),
        group=(key, channel),
        label="同一期间和渠道内独立去重",
    ).candidate("按开户时间与渠道分别计算去重用户和币种数。")


def _extremes(plan, cat):
    q = _Scope(plan.ir.text)
    names = q.columns(
        {
            "currency": _UNIT,
            "high_no": rf"(?:最高|高)余额的?{_NO}",
            "low_no": rf"(?:最低|低)余额的?{_NO}",
            "spread": r"(?:两户的?)?(?:余额)?差(?:额|值)?(?:\(高减低\))?",
        }
    )
    q.active()
    q.take(rf"(?:按|各|每种|同一?){_UNIT}")
    amount = q.take(r"(可用|冻结)余额(?:相差最大|差(?:额|值)?最大|最大差(?:额|值)?)")
    q.take(
        r"(?:最大)?差(?:额|值)?为[0零]的?币种(?:不列|不显示|排除)|排除(?:最大)?差(?:额|值)?为[0零]的?币种"
    )
    q.take(
        r"(?:所有|全部)(?:搭配|组合|配对)(?:列全|列出|保留)?|(?:搭配|组合|配对)(?:都|全部)(?:列出|保留)"
    )
    q.finish(r"出现多个|最高户或最低户时|并列时?|两个|哪两个|仅看|只看", _ACCOUNT)
    metric = "balance" if amount[1] == "可用" else "frozen_balance"
    a = cat.table("currency_code", "account_no", metric, "is_deleted")
    _unique(a, "account_no")
    unit, value = a["currency_code"], _metric(a, metric)
    rows = Layer(
        a,
        {
            "unit": unit,
            "acc": a["account_no"],
            "amt": value,
            "hi": over(f"MAX({value})", (unit,)),
            "lo": over(f"MIN({value})", (unit,)),
        },
        where=(f"{_flag(a, 'is_deleted')}=0",),
        label="计算币种内上下界，不消除并列账户",
    )
    values = {"currency": "h.unit", "high_no": "h.acc", "low_no": "l.acc", "spread": "h.amt-l.amt"}
    return Layer(
        rows,
        _project(names, values),
        alias="h",
        joins=(Join(rows, "l", "h.unit=l.unit"),),
        where=("h.amt=h.hi", "l.amt=l.lo", "h.hi>l.lo"),
        label="配对全部不同余额的极值账户",
    ).candidate("在币种内保留全部极值搭配。")


def _recent(plan, b):
    q = _Scope(plan.ir.text)
    names = q.columns(
        {
            "scene": "(?:限制)?场景",
            "object_kind": "对象类型(?:编码|码)?",
            "object_id": "对象ID",
            "created_at": "创建时间",
            "author": "录入人",
            "scene_total": rf"(?:(?:该|本|每个|这个)?(?:限制)?场景)?(?:全部|所有)?(?:未删除?的?)?(?:{_LIST})?的?(?:在?(?:抽取|抽样|筛选)前)?(?:总条数|总数|全部条数|一共有多少条)",
        }
    )
    q.active(listing=True)
    q.take(r"(?:各|每个|按)限制场景")
    order = q.take(r"创建时间(?:由|从)?(近到远|新到旧|降序|远到近|旧到新|升序|判断新旧)")
    n = q.take(rf"(哪|前|最近|最新|最早){_NUM}(?:条|笔)")
    if order[1] == "判断新旧":
        _require(n[1] in ("最近", "最新", "最早"))
        latest = n[1] != "最早"
    else:
        latest = order[1] in ("近到远", "新到旧", "降序")
        _require(n[1] in ("哪", "前") or latest == (n[1] in ("最近", "最新")))
    limit = number(n[2])
    short = q.take(rf"只有{_NUM}条就(?:给|取){_NUM}条", optional=True)
    _require(not short or number(short[1]) == number(short[2]) < limit)
    q.take(r"同一时刻|同一时间|同时创建|时间相同时?|并列时?")
    tie = q.take(r"(?:主键(?:id)?|记录id)(?:较|更)?(大|小|升序|降序)")
    q.finish(
        "最近|最新" if latest else "最早",
        _LIST,
        r"加进|记录|条目|只查|只看|每条|逐条|选|取|只有一条的场景也保留|不足也保留",
        r"优先|抽样|计数|抽|都|给我",
    )
    _unique(b, "id")
    key = b["block_scene"]
    cols = {
        "scene": key,
        "object_kind": b["target_type"],
        "object_id": b["target_id"],
        "created_at": b["create_time"],
        "author": b["create_operator"],
        "scene_total": over("COUNT(*)", (key,)),
    }
    order = (
        _calendar(b, "create_time") + (" DESC" if latest else ""),
        b["id"] + (" DESC" if tie[1] in ("大", "降序") else ""),
    )
    rows = Layer(
        b,
        {**cols, "pos": over("ROW_NUMBER()", (key,), order)},
        where=(f"{_flag(b, 'is_deleted')}=0",),
        label="在完整场景内计数，按时间和主键编号",
    )
    return rows.filter_rows("r", names, f"pos<={limit}", label="按分区序号截取明细").candidate(
        "保留每个场景的指定条数和截取前总数。"
    )


def _members(b, kind, scene=False):
    keys = {"member_id": b["target_id"]}
    if scene:
        keys["scene"] = b["block_scene"]
    return Layer(
        b,
        keys,
        where=(f"{_flag(b, 'is_deleted')}=0", f"{b['target_type']}={kind}"),
        distinct=True,
        label="按目标及需要的场景去重，防止名单重复放大账户",
    )


def _buckets(rows, group, conditions):
    return Layer(
        rows,
        {
            group: group,
            **{label: f"SUM({conditional(pred)})" for label, pred in conditions.items()},
        },
        alias="m",
        group=(group,),
        label="对互斥分类条件逐项计数",
    ).candidate("按主体粒度归类，每个主体只计一次。")


def _target(q, subject, *, shorthand=False, lookup=False):
    """类型码就近绑定对应业务键，不以问句中同时出现两类字段为依据。"""
    code = r"(?:对象)?类型(?:编码)?(?:为|是|=|等于)?([1-9][0-9]{0,3})"
    target = rf"(?:{_LIST})?{code}(?:时拿|时用|的|、|且)?对象ID"
    compare = r"(?:等于|=|对得上|匹配|关联|去对|命中|对应)"
    options = [
        rf"{target}{compare}{subject}",
        rf"{target}[和与]{subject}(?:能对上|匹配|相同|一致)",
        rf"{subject}(?:是否)?{compare}{target}",
    ]
    if shorthand:
        options.append(rf"为([1-9][0-9]{{0,3}})时{compare}{subject}")
    if lookup:
        role = "用户类" if subject == _OWNER else "账号类"
        options.append(
            rf"(?:{role}(?:{_LIST})?)?(?:\({code}\)|{code}),?(?:用|按)?对象ID"
            rf"(?:查找?|匹配|关联){subject}(?:相同|一致)?"
        )
    m = q.take("|".join(options))
    return next(int(x) for x in m.groups() if x), m.start()


def _check_kind(b, code, label):
    """业务标签与类型码同时出现时，不能覆盖目录内同名枚举的含义。"""
    expected = _enum(b.field("target_type"), label)
    _require(expected is None or int(expected) == code)


def _classify(plan, a, b):
    q = _Scope(plan.ir.text)
    q.expiry()
    holder, account = f"a.{a['user_id']}", f"a.{a['account_no']}"
    user_code, user_pos = _target(q, _OWNER)
    by_record = plan.has("按对象类型|每种对象类型")
    account_code, account_pos = _target(q, _NO, shorthand=by_record)
    _require(user_code != account_code)
    if by_record:
        q.take(r"(?:按|每种)对象类型")
        q.take(r"其余忽略|忽略其余类型|其他类型不计|仅统计这两类")
        _require(not a.field("is_deleted").get("is_nullable"))
        type_field = q.take(r"(?:先写|输出|列出|给出)(?:对象)?类型(?:编码|码)?")
        counts = q.take(r"三类(?:名单|记录|名单记录)的?(?:数量|条数|记录数)")
        _require(type_field.start() < counts.start())
        q.take(r"(?:每条|每条记录|每条名单)(?:只计|只算)一次|按名单主键去重")
        # MIN 能区分任一未删、仅有已删、无匹配。输出类别次序必须与定义一致。
        categories = {
            "active_count": ("state=0", r"至少(?:匹配到|有)(?:一|1)个未删除?的?账户"),
            "deleted_count": ("state=1", r"匹配的账户(?:全|全部|都)已删除?"),
            "missing_count": ("state IS NULL", r"(?:一个也没匹配到|没有匹配|未匹配)"),
        }
        order = sorted((q.take(pat).start(), k) for k, (_, pat) in categories.items())
        q.active(listing=True)
        q.finish(
            _LIST,
            _ACCOUNT,
            r"核对|能否找到|对应|保留|记录数|记录|一行|出|写|依次",
            r"某一类没有就写[0零]|缺的记[0零]",
        )
        _unique(b, "id")
        kind, target = f"b.{b['target_type']}", f"b.{b['target_id']}"
        on = f"({kind}={user_code} AND {target}={holder}) OR ({kind}={account_code} AND {target}={account})"
        rows = Layer(
            b,
            {"kind": kind, "state": f"MIN(a.{_flag(a, 'is_deleted')})"},
            alias="b",
            joins=(Join(a, "a", on, left=True),),
            where=(f"b.{_flag(b, 'is_deleted')}=0", f"{kind} IN ({user_code},{account_code})"),
            group=(f"b.{b['id']}", kind),
            label="按名单主键归并匹配记录，区分存在未删账户、仅有已删账户与未匹配",
        )
        return _buckets(rows, "kind", {k: categories[k][0] for _, k in order})

    q.active(both=True)
    names = q.columns({"unit": _UNIT, "counts": r"(?:上述)?三类各自的?账户数|三类账户数"})
    _require(names == ("unit", "counts"))
    q.take(rf"每(?:个)?{_NO}只(?:计|算)一次|按{_NO}去重")
    first = q.take(r"(?:命中就)?归(?:为)?第一类")
    second = q.take(r"归(?:为)?第二类")
    third = q.take(r"其余归(?:为)?第三类")
    _require(user_pos < first.start() < account_pos < second.start() < third.start())
    q.finish(_UNIT, _ACCOUNT, _LIST, r"清点|命中情况|剩下|缺的记[0零]")
    _unique(a, "account_no")
    unit = f"a.{a['currency_code']}"
    rows = Layer(
        a,
        {
            "unit": unit,
            "bucket": conditional(
                "h.member_id IS NOT NULL", "1", conditional("n.member_id IS NOT NULL", "2", "3")
            ),
        },
        alias="a",
        joins=(
            Join(_members(b, user_code), "h", f"{holder}=h.member_id", left=True),
            Join(_members(b, account_code), "n", f"{account}=n.member_id", left=True),
        ),
        where=(f"a.{_flag(a, 'is_deleted')}=0",),
        label="优先判断持有人，再判断账号，保留未命中账户",
    )
    return _buckets(rows, "unit", {f"class_{i}": f"bucket={i}" for i in range(1, 4)})


def _risk_pairs(q, a, b, code):
    compared = r"(?:其中)?账户风险等级(?:编码)?比名单(?:风险等级)?(低|高)的(?:记录)?对数"
    sign = re.search(compared, q.text)
    _require(sign)
    names = q.columns(
        {
            "channel_key": "(?:开户)?渠道",
            "listed_risk": "名单(?:风险)?等级(?:编码)?",
            "pairs": "(?:成功)?(?:匹配的?)?(?:记录|匹配)?对数",
            "compared": compared,
        }
    )
    q.take(r"开户渠道")
    q.take(r"名单风险等级")
    q.finish(
        _LIST,
        _ACCOUNT,
        r"每条记录|每条|记录|这个人|名下|比对|只核对|核对",
    )
    key, risk = f"a.{a['open_channel']}", f"b.{_metric(b, 'risk_level')}"
    comparison = f"a.{_metric(a, 'risk_level')}" + ("<" if sign[1] == "低" else ">") + risk
    values = {
        "channel_key": key,
        "listed_risk": risk,
        "pairs": "COUNT(*)",
        "compared": f"SUM({conditional(comparison)})",
    }
    return Layer(
        a,
        _project(names, values),
        alias="a",
        joins=(Join(b, "b", f"a.{a['user_id']}=b.{b['target_id']}"),),
        where=(
            f"a.{_flag(a, 'is_deleted')}=0",
            f"b.{_flag(b, 'is_deleted')}=0",
            f"b.{b['target_type']}={code}",
        ),
        group=(key, risk),
        label="保留每一对账户与名单记录，按各自来源比较风险",
    ).candidate("以匹配记录对为粒度比较风险等级。")


def _scene_total(q, a, b, code):
    names = q.columns(
        {
            "scene": "限制场景",
            "unit": _UNIT,
            "accounts": rf"正常(?:{_NO}|{_ACCOUNT})的?(?:数量|个数|户数|数)",
            "total": r"冻结余额(?:之和|合计|总和)",
        }
    )
    q.take(rf"(?:一户|每户|每个{_NO})只(?:贡献|计|算)一次|按{_NO}去重")
    q.take(_UNIT)
    q.finish(
        rf"{_LIST}上?", r"用户|已经上了|名下|还有|正常户|我只要|同一|限制场景|凡|都算上榜|上榜"
    )
    _unique(a, "account_no")
    normal = a.code("account_status", "正常")
    unit = f"a.{a['currency_code']}"
    values = {
        "scene": "b.scene",
        "unit": unit,
        "accounts": "COUNT(*)",
        "total": f"SUM(a.{_metric(a, 'frozen_balance')})",
    }
    return Layer(
        a,
        _project(names, values),
        alias="a",
        joins=(Join(_members(b, code, True), "b", f"a.{a['user_id']}=b.member_id"),),
        where=(f"a.{_flag(a, 'is_deleted')}=0", f"a.{a['account_status']}={normal}"),
        group=("b.scene", unit),
        label="按场景币种统计正常账户",
    ).candidate("将名单压缩至每人每场景一行后汇总余额。")


def _marked(q, a, b, code):
    names = q.columns(
        {
            "listed": r"(?:(?:上榜|命中)标记|是否命中名单)\((?:是1、?否0|命中为1、?未命中为0|1命中、?0(?:没|未)命中)\)",
            "unit": _UNIT,
            "acc": rf"(?:入选)?{_NO}",
            "amount": "冻结余额",
        }
    )
    q.take(
        rf"(?:持有人|户主)在{_LIST}上?和不在{_LIST}上?(?:两组)?|上榜和未上榜两组|"
        rf"(?:持有人|户主)进过{_LIST}的和没进过的分开(?:挑|选|取)"
    )
    q.take(rf"每组每种{_UNIT}|按上榜标记和{_UNIT}|同一?{_UNIT}下")
    q.take(rf"两类(?:{_ACCOUNT})?各一户|一户|一个账户")
    first = q.take(r"冻结余额最(?:高|大)的?")
    second = q.take(r"(?:并列|相同)先(?:选|取)可用余额高的?|再比可用余额(?:高的?)?")
    third = q.take(rf"(?:再|仍并列就)(?:选|取|挑){_NO}小的?")
    _require(first.start() < second.start() < third.start())
    q.finish(_ACCOUNT, r"分为|只看|只查|就算上榜|算上榜|名单只认|每类|优先|结果|抽|取|挑|我")
    _unique(a, "account_no")
    marked = Layer(
        a,
        {
            "listed": conditional("b.member_id IS NULL", "0", "1"),
            "unit": f"a.{a['currency_code']}",
            "acc": f"a.{a['account_no']}",
            "available": f"a.{_metric(a, 'balance')}",
            "amount": f"a.{_metric(a, 'frozen_balance')}",
        },
        alias="a",
        joins=(Join(_members(b, code), "b", f"a.{a['user_id']}=b.member_id", left=True),),
        where=(f"a.{_flag(a, 'is_deleted')}=0",),
        label="保留上榜与未上榜账户两组",
    )
    ranked = Layer(
        marked,
        {
            **{k: k for k in names},
            "pos": over(
                "ROW_NUMBER()", ("listed", "unit"), ("amount DESC", "available DESC", "acc")
            ),
        },
        alias="m",
        label="按冻结余额、可用余额及账号依次决胜",
    )
    return ranked.filter_rows("r", names, "pos=1", label="每组保留一户").candidate(
        "先判定持有人是否在名单中，再分组取首。"
    )


def _check_targets(cat, a, b, keys):
    """只接受问句明确绑定的目标键，禁止隐式跨类型对照及遗漏复合条件。"""
    _require(_identifier_type(b.field("target_type")) == "integer")
    for key in keys:
        _require(_identifier_type(a.field(key)) == _identifier_type(b.field("target_id")))
    cat.check_join_keys(a, b, {(a[key], b["target_id"]) for key in keys})


def _ticket_groups(plan, cat):
    """在分组前限定用户集合，均值和总数使用同一批画像记录。"""
    q = _Scope(plan.ir.text)
    flag = r"(?:是否流失|流失(?:标记|标志|状态))"
    q.take(rf"(?:提交过|提交了|提过|有过?|至少有一张){_TICKETS}的?(?:人|用户|客户)")
    q.take(rf"(?:按照?|根据){flag}(?:分开|分组)?")
    by = q.take(rf"(?:按)?(?:{flag}|标记)(升序|降序|从小到大|从大到小)", optional=True)
    metrics = {
        "people": r"用户总?数|总?人数|客户总?数",
        "avg_orders": r"(?:(?:最?近30天)(?:人均|平均)|(?:人均|平均)(?:最?近30天))(?:订单数|下单次数)",
        "ticket_total": rf"{_TICKETS}(?:总数|总量|合计|总和)",
    }
    positions = sorted((q.take(pat).start(), k) for k, pat in metrics.items())
    if out := q.take(rf"{_MARKER}{flag}", optional=True):
        if out.start() > positions[-1][0]:
            q.take(r"(?:这|上述)(?:三|3)项")
        else:
            _require(out.start() < positions[0][0])
    q.finish(
        r"用户画像|只看|仅看|只统计|计算|算出|这群人|这批用户|每组|各组|列出|输出|返回|以及",
        r"不对均值取整|(?:均值|平均值)不取整",
    )
    u = cat.table("user_id", "support_tickets", "orders_30d", "is_churned")
    _unique(u, "user_id")
    group = _flag(u, "is_churned")
    tickets = _metric(u, "support_tickets")
    values = {
        "people": "COUNT(*)",
        "avg_orders": f"AVG({_metric(u, 'orders_30d')})",
        "ticket_total": f"SUM({tickets})",
    }
    descending = by and by[1] in ("降序", "从大到小")
    return Layer(
        u,
        {"churn_flag": group, **_project([k for _, k in positions], values)},
        where=(f"{tickets}>0",),
        group=(group,),
        order=((f"{group} DESC" if descending else group),) if by else (),
        label="先筛选有工单的用户，再按流失标记分组",
    ).candidate("按用户汇总订单均值和工单总数，保留均值精度。")


def _target_code(b, labels):
    codes = [v for label in labels if (v := _enum(b.field("target_type"), label)) is not None]
    _require(len(codes) == 1)
    return codes[0]


def _target_groups(plan, cat):
    """按对象类型绑定键，防止同值的用户标识和资金账号交叉命中。"""
    q = _Scope(plan.ir.text)
    q.active(both=True)
    holder = r"(?:持有人(?:用户)?|用户|户主)ID"
    q.take(rf"(?:只有|仅)?用户类(?:按|用){holder}(?:匹配|关联)")
    q.take(rf"(?:只有|仅)?账户类(?:按|用){_NO}(?:匹配|关联)")
    q.take(r"(?:其他|其余)类型(?:不计|不算|忽略)|仅统计这两类")
    dims = {"kind": r"(?:黑名单)?对象类型", "scene": "限制场景"}
    order = sorted((q.take(pat).start(), k) for k, pat in dims.items())
    total = q.take(rf"(?:不同|去重)的?{_NO}(?:数量|数|个数)")
    _require(total.start() > order[-1][0])
    q.finish(
        rf"账户(?:可能)?因{holder}或{_NO}(?:本身)?命中黑名单",
        r"只列命中组合|仅保留命中组合|命中的|黑名单|分组|列出|计算|各组|记录",
    )
    a = cat.table("user_id", "account_no", "is_deleted")
    b = cat.table("target_type", "target_id", "block_scene", "is_deleted")
    _check_targets(cat, a, b, ("user_id", "account_no"))
    user = _target_code(b, ("用户", "用户ID"))
    labels = ["账户", "账号", "资金账号", "资金账户"]
    # 仅在明确指定资金账号且目录无独立卡号字段时，沿用流水名单的银行卡别名。
    if (
        plan.has("账户类(?:按|用)资金账号")
        and "资金账号" in (a.field("account_no").get("column_comment") or "")
        and not any(
            "card" in k or "卡号" in (f.get("column_comment") or "") for k, f in a.fields.items()
        )
    ):
        labels.extend(("银行卡", "银行卡号"))
    account = _target_code(b, labels)
    _require(int(user) != int(account))
    kind, target = f"b.{b['target_type']}", f"b.{b['target_id']}"
    on = (
        f"({kind}={user} AND {target}=a.{a['user_id']}) OR "
        f"({kind}={account} AND {target}=a.{a['account_no']})"
    )
    keys = _project([k for _, k in order], {"kind": kind, "scene": f"b.{b['block_scene']}"})
    return Layer(
        a,
        {**keys, "accounts": f"COUNT(DISTINCT a.{a['account_no']})"},
        alias="a",
        joins=(Join(b, "b", on),),
        where=(f"a.{_flag(a, 'is_deleted')}=0", f"b.{_flag(b, 'is_deleted')}=0"),
        group=tuple(keys.values()),
        label="按指定对象键关联未删记录，逐类型和场景去重计数",
    ).candidate("用户类匹配持有人，账户类匹配资金账号，只返回实际命中的组合。")


def _membership(plan, cat):
    b = cat.table("block_scene", "target_type", "target_id", "is_deleted")
    if not plan.has("持有人|名下|户主|用户ID"):
        return _recent(plan, b)
    a = cat.table("user_id", "account_no", "currency_code", "is_deleted")
    if plan.has("三类|第三类"):
        _check_targets(cat, a, b, ("user_id", "account_no"))
        return _classify(plan, a, b)
    _check_targets(cat, a, b, ("user_id",))
    q = _Scope(plan.ir.text)
    q.active(both=True)
    q.expiry()
    code, _ = _target(q, _OWNER)
    if plan.has("用户黑名单"):
        _check_kind(b, code, "用户")
    if plan.has("风险等级"):
        return _risk_pairs(q, a, b, code)
    if plan.has("限制场景"):
        return _scene_total(q, a, b, code)
    return _marked(q, a, b, code)


def build(plan: QueryPlan, cat: Catalog) -> Candidate | None:
    if (
        cat.dialect not in ("mysql", "sqlite")
        or len(plan.text) > 2000
        or plan.numeric_filters
        or plan.ratio
    ):
        return None
    try:
        if plan.has("工单") and plan.has("流失") and plan.has("订单|下单"):
            return _ticket_groups(plan, cat)
        if (
            plan.has("黑名单")
            and plan.has("对象类型")
            and plan.has("用户类")
            and plan.has("账户类")
        ):
            return _target_groups(plan, cat)
        if plan.has("黑名单"):
            return _membership(plan, cat)
        if plan.has("账户|资金账号|开户渠道"):
            if plan.has("差"):
                return _extremes(plan, cat)
            return _opened(plan, cat)
        return _profile(plan, cat)
    except (ValueError, KeyError):
        return None
