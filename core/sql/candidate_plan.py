"""依据当前数据源元数据绑定逻辑字段。未解析、歧义、跨命名空间均停止编译。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .filter_repair import _enum
from .join_repair import _NAME, _SCOPE, _catalog, _same_namespace
from .series_repair import _label
from .validator import internal_tables


@dataclass(frozen=True, slots=True)
class Candidate:
    sql: str
    reason: str
    columns: int
    stages: tuple[str, ...] = ()


_LABELS = {
    "out_trans_no": r"外部(?:支付)?渠道单号|外部交易单号",
    "balance_after": r"交易后(?:账户)?余额",
    "stat_date": r"统计日期",
    "global_order_cnt": r"(?:全站|大盘)总?订单数",
    "global_net_sales": r"(?:全站|大盘)总?净销售额",
    "trans_no": r"(?:平台)?交易单号",
    "trans_status": r"交易状态",
    "trans_type": r"交易类型",
    "trans_amount": r"(?:交易)?本金(?:金额)?",
    "fee_amount": r"手续费(?:金额)?",
    "pay_channel": r"支付渠道",
    "account_no": r"(?:本方|资金)账号",
    "opposite_account_no": r"(?:交易)?对方账号",
    "is_deleted": r"逻辑删除|删除标志|是否删除",
    "currency_code": r"(?:交易|账户)?币种",
    "create_time": r"(?:下单|创建)时间",
    "user_id": r"(?:平台)?用户(?:唯一)?(?:ID|编号)",
    "risk_level": r"(?:风险|风控)等级",
    "account_type": r"账户类型",
    "open_channel": r"开户渠道",
    "account_status": r"账户状态",
    "balance": r"可用余额",
    "frozen_balance": r"冻结余额",
    "support_tickets": r"(?:客服)?工单(?:总数|数|量)",
    "is_churned": r"流失标记|是否流失",
    "rfm_score": r"RFM评分",
    "orders_30d": r"(?:近|最近)30天下单次数",
    "event_date": r"事件日期",
    "register_time": r"注册时间",
    "net_sales_amount": r"净销售额",
    "create_operator": r"录入风控人员|录入人",
    "block_scene": r"限制场景",
    "target_id": r"(?:拉黑)?对象(?:编号|ID)?|拉黑对象",
    "target_type": r"(?:拉黑)?对象类型",
    "expire_time": r"到期解封|到期时间",
    "order_id": r"订单(?:ID|编号|号)",
    "goods_id": r"商品(?:ID|编号)",
    "category_id": r"类目(?:ID|编号)",
    "goods_name": r"商品名称",
    "city_code": r"城市编码",
    "province_code": r"省份编码",
    "pay_amount": r"支付金额",
    "refund_id": r"退款单ID",
    "refund_amount": r"退款金额",
    "day_pay_amount": r"当日支付金额",
    "day_order_cnt": r"当日订单数",
    "total_order_cnt": r"累计订单数",
    "total_pay_amount": r"累计(?:支付|实付)金额",
    "total_net_amount": r"累计净销售额",
    "order_cnt": r"订单数",
    "dt": r"分区日期|统计日期",
}


@dataclass(frozen=True)
class Relation:
    name: str
    fields: dict

    def __str__(self):
        return self.name

    def matching(self, key):
        pattern = _LABELS.get(key)
        return [
            v
            for k, v in self.fields.items()
            if k == key or (pattern and re.fullmatch(pattern, _label(v), re.I))
        ]

    def field(self, key):
        matches = self.matching(key)
        if len(matches) != 1 or not _NAME.fullmatch(matches[0]["column_name"]):
            raise ValueError("字段缺失或不唯一")
        return matches[0]

    def __getitem__(self, key):
        return self.field(key)["column_name"]

    def code(self, key, label):
        value = _enum(self.field(key), label)
        if value is None:
            raise ValueError("枚举值缺失或不唯一")
        return value


class Catalog:
    def __init__(self, schema_info: dict, dialect: str):
        self.schema = schema_info
        self.dialect = dialect
        self.tables, self.columns = _catalog(schema_info)
        self.bound = set()

    def check_join_keys(self, left: Relation, right: Relation, pairs: set[tuple[str, str]]) -> None:
        """对照已登记关系，拒绝省略其它业务角色或附加条件的简单等值计划。"""
        names = left.name.casefold(), right.name.casefold()
        if names[0] == names[1] or not pairs:
            raise ValueError("无法确认关联角色")
        for edge in self.schema.get("relationships") or ():
            source = str(edge.get("from_table") or "").casefold()
            target = str(edge.get("to_table") or "").casefold()
            if (source, target) not in (names, names[::-1]):
                continue
            keys = edge.get("from_column"), edge.get("to_column")
            if source != names[0]:
                keys = keys[::-1]
            if (not all(isinstance(k, str) for k in keys) or keys not in pairs
                    or any(edge.get(k) for k in ("condition", "conditions", "additional_conditions",
                                                "extra_condition", "has_extra_condition"))
                    or re.search(r"(?i)\b(?:AND|OR|USING)\b", str(edge.get("join_sql") or ""))):
                raise ValueError("已登记的关联键或附加条件与单键计划不一致")

    def table(self, *keys, exclude=(), layer=None, source=None):
        matches = []
        for name, meta in self.tables.items():
            if source and source.lower() != name:
                continue
            fields = self.columns[name]
            tid = meta.get("table_id") or ""
            if layer and isinstance(tid, str) and tid.startswith("table:") and "." in tid:
                if tid.rsplit(".", 1)[0].rsplit(":", 1)[-1].lower() != layer:
                    continue
            elif layer and layer != "ods" and not name.startswith(layer + "_"):
                continue
            elif layer == "ods" and name.startswith(("dim_", "dwm_", "dws_", "ads_", "dwd_")):
                continue
            if (
                not fields
                or not _NAME.fullmatch(meta["table_name"])
                or name in internal_tables(self.dialect)
                or any(_SCOPE.search(k) or v.get("type_discriminator") for k, v in fields.items())
            ):
                continue
            relation = Relation(meta["table_name"], fields)
            if any(relation.matching(key) for key in exclude):
                continue
            try:
                names = [relation[k] for k in keys]
            except ValueError:
                continue
            if len(set(names)) == len(names):
                matches.append(relation)
        if len(matches) != 1:
            raise ValueError("当前字段集合无法唯一确定来源")
        result = matches[0]
        self.bound.add(result.name.lower())
        metadata = [row for k in self.bound for row in (self.tables[k], *self.columns[k].values())]
        if not _same_namespace([self.schema, *metadata]):
            raise ValueError("关联跨越数据源或命名空间")
        return result
