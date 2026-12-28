"""在生成 SQL 前分开决定统计粒度、分组资格、实体角色和指标来源。"""

from __future__ import annotations

from dataclasses import dataclass

from .analytical_intent import AnalyticalIntent, analytical_intent
from .ledger_intent import LedgerIntent, ledger_intent
from .account_intent import AccountIntent, account_intent
from .transaction_scope import TransactionScope, transaction_scope
from .transaction_intent import TransactionIntent, transaction_intent
from .aggregation_plan import AggregationPlan
from .business_intent import BusinessIntent
from .entity_plan import EntityPlan, entity_plan
from .flow_plan import FlowPlan, flow_plan
from .group_scope import GroupPlan, group_plan
from .layer_plan import LayerPlan, layer_plan
from .metric_plan import MetricPlan, metric_plan
from .output_plan import OutputPlan, output_plan
from .relational_intent import RelationalIntent, relational_intent
from .query_contract import QueryContract, query_contract
from .warehouse_plan import WarehousePlan, warehouse_plan
from .role_scope import RolePlan, role_plan


@dataclass(frozen=True, slots=True)
class SemanticPlan:
    aggregation: AggregationPlan
    intent: BusinessIntent
    group: GroupPlan
    roles: RolePlan
    metrics: MetricPlan
    output: OutputPlan
    entities: EntityPlan
    layers: LayerPlan
    warehouse: WarehousePlan
    contract: QueryContract
    flow: FlowPlan
    relational: RelationalIntent
    accounts: AccountIntent
    transactions: TransactionIntent
    scope: TransactionScope
    ledger: LedgerIntent
    analysis: AnalyticalIntent

    @classmethod
    def from_question(cls, question: str) -> SemanticPlan:
        transactions = transaction_intent(question)
        return cls(
            AggregationPlan.from_question(question),
            BusinessIntent.from_question(question),
            group_plan(question),
            role_plan(question),
            metric_plan(question),
            output_plan(question),
            entity_plan(question),
            layer_plan(question),
            warehouse_plan(question),
            query_contract(question),
            flow_plan(question),
            relational_intent(question, transactions),
            account_intent(question),
            transactions,
            transaction_scope(question),
            ledger_intent(question),
            analytical_intent(question),
        )

    def guidance(self, *, daily_source: bool = False) -> list[str]:
        specific = self.output.guidance() + self.entities.guidance() + self.layers.guidance()
        notes = (
            self.ledger.guidance()
            + self.transactions.guidance()
            + self.analysis.guidance()
            + self.aggregation.guidance()
            + self.group.guidance()
            + self.roles.guidance()
            + self.metrics.guidance(daily_source)
            + (specific or self.contract.guidance())
            + ((self.warehouse.guidance() + self.flow.guidance()) or self.relational.guidance())
        )
        # 某些复杂交易有专门的校验规则，也可能无需额外的提示。
        # 不用单一维度或单一状态的提示替代完整的主体资格和窗口约束。
        if notes or self.transactions.has_scoped_operation:
            return notes
        return self.scope.guidance(join_planned=self.aggregation.keep_unmatched)
