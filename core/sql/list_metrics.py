"""通过元数据确定黑名单主体与账户的关系。按账户、名单行和对照配对分别选择关联方向。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .candidate_plan import Relation
from .account_candidates import _flag
from .relational import Join, Layer, conditional, over


@dataclass(frozen=True, slots=True)
class Members:
    flags: Relation
    accounts: Relation
    kind: str

    def roster(self, by_scene=False):
        b = self.flags
        columns = {"owner_id": b["target_id"]}
        if by_scene:
            columns["scene"] = b["block_scene"]
        return Layer(
            b,
            columns,
            distinct=True,
            where=(f"{_flag(b, 'is_deleted')}=0", f"{b['target_type']}={self.kind}"),
            label="按统计范围为名单主体去重",
        )

    def active(self, alias):
        return f"{alias}.{_flag(self.accounts, 'is_deleted')}=0"

    def classified(self, t, outputs):
        """名单是主体，匹配不到的账户也必须保留。"""
        codes = [
            re.findall(pattern, t)
            for pattern in (
                r"(?:找不到|未匹配|没找到|无账户|未找到|没有账户)(?:时)?(?:记|填|标记为|写)([0-9]{1,3})",
                r"(?:账户|状态)正常(?:时)?(?:记|填|标记为|写)([0-9]{1,3})",
                r"(?:账户|状态)(?:不正常|异常)(?:时)?(?:记|填|标记为|写)([0-9]{1,3})",
            )
        ]
        if not (
            all(len(x) == 1 for x in codes)
            and len({x[0] for x in codes}) == 3
            and len(outputs) == 3
            and "对象ID" in outputs[0]
            and "风险等级" in outputs[1]
            and re.search("分类|状态|标志", outputs[2])
            and not re.search(
                "分组|统计|汇总|场景|去重|仅保留|只看|忽略异常|只列正常|可用余额|冻结|账户类型|币种|录入|最高|最低|账号|最新|最早|最小|至少|只返回正常",
                t,
            )
        ):
            return
        a, b = self.accounts, self.flags
        absent, valid, other = [int(x[0]) for x in codes]
        classification = (
            f"CASE WHEN a.{a['account_no']} IS NULL THEN {absent} "
            f"WHEN a.{a['account_status']}={a.code('account_status', '正常')} THEN {valid} ELSE {other} END"
        )
        return Layer(
            b,
            {
                "subject": f"b.{b['target_id']}",
                "severity": f"b.{b['risk_level']}",
                "classification": classification,
            },
            alias="b",
            joins=(
                Join(
                    a, "a", f"b.{b['target_id']}=a.{a['user_id']} AND {self.active('a')}", left=True
                ),
            ),
            where=(f"b.{_flag(b, 'is_deleted')}=0", f"b.{b['target_type']}={self.kind}"),
            label="保留名单行，分类缺失和不同状态的账户",
        ).candidate("账户有效性条件放在外连接中，缺失的记录保留独立分类。")

    def by_scene(self, t, outputs):
        if not (
            len(outputs) == 4
            and "场景" in outputs[0]
            and "币种" in outputs[1]
            and re.search("账号数|账户数|户数", outputs[2])
            and re.search("合计|总和|之和|总额", outputs[3])
            and "正常" in t
            and re.search("只算一遍|只算一次|只计一次|去重", t)
            and not re.search(
                "不正常|非正常|状态不限|异常|风险|保留|没有账户|大于|少于|超过|不低于|人均|平均|用户数|仅统计|只统计|非零|为正|开户|指定|账户类型",
                t,
            )
        ):
            return
        keys = [
            k
            for label, k in [("可用余额", "balance"), ("冻结余额", "frozen_balance")]
            if label in outputs[3]
        ]
        if len(keys) != 1:
            return
        a = self.accounts
        cols = {"scene": "b.scene", "currency": f"a.{a['currency_code']}"}
        return Layer(
            a,
            {**cols, "accounts": "COUNT(*)", "amount": f"SUM(a.{a[keys[0]]})"},
            alias="a",
            joins=(Join(self.roster(True), "b", f"a.{a['user_id']}=b.owner_id"),),
            group=tuple(cols.values()),
            where=(self.active("a"), f"a.{a['account_status']}={a.code('account_status', '正常')}"),
            label="先去重主体与场景，再按账户口径累计",
        ).candidate("同一场景重复命中按一次计算，正常状态和币种从账户取得。")

    def matched(self, t):
        if not (
            re.search("对照|配对|匹配一个", t)
            and re.search("最接近|尽量接近|最相近|最近|绝对差最小", t)
            and re.search("不(?:能)?在.{0,4}黑名单|未命中.{0,4}黑名单|持有人(?:没|未|不)上榜", t)
            and re.search("币种.{0,3}相同|同币种", t)
            and "可用余额" in t
            and re.search("每个|每户|每一", t)
            and re.search("差距相同|并列|同样接近|差额相同", t)
            and re.search("找不到|未匹配|没有对照|没有配对", t)
            and re.search("NULL|留空|空值", t, re.I)
            and re.search("原(?:资金)?账号、(?:对照|配对)(?:资金)?账号(?:和|、|与).{0,14}绝对", t)
            and not re.search(
                "账户状态|正常|冻结|大于|超过|至少|小于|不足|低于|高于|只保留|同一用户|不同用户|不重复|不可重复|每个对照|不允许|只用一次|一对一|不在同|风险|场景|开户|渠道|平均|百分|同一类型|非零|为正|正余额",
                t,
            )
        ):
            return
        tie = re.findall(
            "账号(?:较|更|最)([小大])",
            t.replace("账号排在最前", "账号最小").replace("账号排在最后", "账号最大"),
        )
        if len(tie) != 1:
            return
        a = self.accounts
        classified = Layer(
            a,
            {
                "acct": f"a.{a['account_no']}",
                "currency": f"a.{a['currency_code']}",
                "amount": f"a.{a['balance']}",
                "listed": conditional("m.owner_id IS NOT NULL"),
            },
            alias="a",
            joins=(Join(self.roster(), "m", f"a.{a['user_id']}=m.owner_id", left=True),),
            where=(self.active("a"),),
            label="在未删账户内标记名单资格",
        )
        diff = "ABS(x.amount-y.amount)"
        rank = over(
            "ROW_NUMBER()", ("x.acct",), (diff, "y.acct" + (" DESC" if tie[0] == "大" else ""))
        )
        pairs = Layer(
            classified,
            {"subject": "x.acct", "peer": "y.acct", "gap": diff, "pos": rank},
            alias="x",
            joins=(Join(classified, "y", "x.currency=y.currency AND y.listed=0", left=True),),
            where=("x.listed=1",),
            label="按主体选择同币种且未命中的最近对照",
        )
        return pairs.filter_rows(
            "pairs", ("subject", "peer", "gap"), "pos=1", label="保留无对照的主体"
        ).candidate("分开主体与对照资格，按余额差和账号择取唯一对照。")


def _account_coverage(plan, catalog):
    """先按名单行归类。已删户与未删户并存时，优先判为有未删匹配。"""
    from .aggregate_repair import _unique_key

    labels = plan.ir.outputs
    roles = dict(plan.ir.roles)
    t = plan.ir.text
    if not (
        set(roles) == {"user_id", "account_no"}
        and len(set(roles.values())) == 2
        and len(labels) == 4
        and "类型" in labels[0]
        and re.search("未删|未删除", labels[1])
        and re.search("只.{0,5}已删", labels[2])
        and re.search("完全|没有匹配", labels[3])
        and re.search("未删除的名单|未删名单|名单未删", t)
        and re.search("只归一类|归到一类|不重复计|互斥", t)
        and re.search("不看到期|不考虑过期|无论是否过期", t)
        and re.search("其他类型不|只查.{0,12}类型|仅统计.{0,14}类型", t)
        and not re.search(
            "金额|状态|按月|日期|风险|场景|排序|升序|降序|每个用户|去重人数|优先|录入|创建|账户类型|最近|仅保留|不限类型|不含已删",
            t,
        )
    ):
        return
    b = catalog.table("target_type", "target_id", "is_deleted", "id")
    a = catalog.table("account_no", "user_id", "balance", "is_deleted")
    if not _unique_key(b.fields, b["id"].lower()):
        return
    kind = "b." + b["target_type"]
    link = " OR ".join(
        f"({kind}={code} AND b.{b['target_id']}=a.{a[field]})" for field, code in roles.items()
    )
    flags = Layer(
        b,
        {"kind": kind, "deleted": f"MIN(a.{_flag(a, 'is_deleted')})"},
        alias="b",
        joins=(Join(a, "a", link, left=True),),
        group=("b." + b["id"], kind),
        where=(
            f"b.{_flag(b, 'is_deleted')}=0",
            f"{kind} IN ({','.join(map(str, roles.values()))})",
        ),
        label="同一名单行匹配多个账户时确认是否存在有效账户",
    )
    buckets = ("deleted=0", "deleted=1", "deleted IS NULL")
    return Layer(
        flags,
        {
            "kind": "kind",
            **{f"members_{i}": f"SUM({conditional(test)})" for i, test in enumerate(buckets)},
        },
        alias="row_status",
        group=("kind",),
        label="按对象类型计算互斥状态",
    ).candidate("区分有未删账户、仅有已删账户和无账户三种情况，每条名单只贡献一次。")


def build(plan, catalog):
    t = plan.ir.text
    if catalog.dialect in ("mysql", "sqlite") and "黑名单" in t and len(plan.ir.roles) == 2:
        if c := _account_coverage(plan, catalog):
            return c
    if not (
        catalog.dialect in ("mysql", "sqlite")
        and "黑名单" in t
        and "用户ID" in t
        and re.search("账户|资金账号", t)
        and plan.ir.condition("is_deleted")
        and re.search(
            "账户和名单|名单和账户|账户与名单|名单与账户|两边|双方|两张表|已删账号.{0,4}已删名单", t
        )
        and re.search(
            "不管是否到期|过期.{0,5}也算|不看到期|不论是否到期|不用考虑到期|忽略有效期", t
        )
        and not re.search(
            "交易|转账|流水|额外|另外|另列|升序|降序|按时间|排序|只要有效|未过期|未到期|尚未到期|已过期的不要|仅限|用户画像|最近[0-9]|[0-9]年|人民币|美元|不排除|排除正常|不算正常",
            t,
        )
    ):
        return
    codes = re.findall(r"(?<!账户)类型(?:编码)?(?:为|是|用|等于)?([0-9]{1,3})(?![0-9])", t)
    if len(codes) != 1:
        return
    b = catalog.table("target_id", "target_type", "is_deleted")
    a = catalog.table("account_no", "user_id", "is_deleted", "balance")
    if b.code("target_type", "用户") != codes[0]:
        return
    members = Members(b, a, codes[0])
    return (
        members.classified(t, plan.ir.outputs)
        or members.by_scene(t, plan.ir.outputs)
        or members.matched(t)
    )
