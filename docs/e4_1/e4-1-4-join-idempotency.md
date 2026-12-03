# E4.1.4 JOIN 历史学习幂等

## 实现

- 保留 `_apply_history_joins` 原有权重算法，通过事务适配器在同一事务中执行所有读取和写入。
- 自动历史学习必须同时提供 `source_sql_id` 和完整 SQL 的 `sql_sha256`。
- 默认 `event_id = SHA256(source_sql_id + SQL SHA-256 + join_learning_version)`。
- 显式 `event_id` 仍受支持，其去重范围由调用方负责。
- 缺少稳定来源 ID 或 SQL Hash 时直接拒绝自动学习，不再从规范化 JOIN 内容派生事件身份。
- JOIN 内容 Hash 只作审计；显式 event_id 且未给 SQL Hash 时，也不参与事件身份。
- `JoinLearningBatch.event_id` 具有 Neo4j 唯一约束，批次 marker 和全部权重更新在一个事务内提交。
- 重复事件返回 `duplicate=1`，不重新计算权重，不增加 `occurrence_count`。
- 历史页手动入口保留，传历史记录 ID 和完整 SQL SHA-256。

marker 保存来源 ID、SQL Hash、JOIN 内容 Hash、算法版本和数量，不保存原始 SQL。并发失败方只有查询到获胜方已提交 marker 才返回 duplicate。

## 实际验证

已验证：

1. 同一来源 SQL 重复提交只计数一次。
2. 两条不同 SQL 即使 JOIN 完全相同，也生成不同 event_id，`occurrence_count` 从 3 分别增至 4、5。
3. 仅有 JOIN 内容、缺来源 ID 或缺 SQL Hash 均 fail closed。
4. 显式 event_id、算法版本隔离、失败整批回滚和唯一约束注册。
5. 真实 Neo4j 8 路并发同一事件仅一批生效，其余 7 批 duplicate。

最终 E4.1 **52 passed**；全量回归 **1508 passed、34 skipped、0 failed**。身份与计数实测日志见 `p0-join-identity-tests.log`。
