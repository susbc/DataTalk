# E4.1.3 Neo4j 快照投影、失效删除与对账

## 实现边界

- `core/graph_builder/snapshot_projection.py`：复用 `Neo4jGraphBuilder.build()`，追加 generation／版本标记、Tombstone、受管对象清理、Projection marker 和精确 validator。
- `core/knowledge/neo4j_client.py`：事务内 validator 在最后的写操作之后、提交之前运行；带 validator 禁止拆分提交。

## 投影与失效策略

只有 `snapshot_managed=true` 且 `data_source_id` 相同的对象属于治理范围。CONNECTS、DERIVES_TO、DEPENDS_ON 及其他显式受管关系统一失效；不使用 `DETACH DELETE` 清理业务节点，历史学习和手工关系不会被级联删除。

物理删除前，同事务创建 `GraphTombstone`。若手工／历史关系仍阻止节点删除，精确对账发现 extra，整个事务回滚。

Projection marker 和每个受管对象保存 `capture_generation`。marker 只按 generation 单调 CAS 推进，同 generation 仅允许同快照重建；`captured_at` 和 `snapshot_id` 不再决定新旧。旧投影者即使已经开始写入，也无法通过 marker、对象 generation 和 Hash 的事务内精确校验，必须回滚。

## 完整性与恢复

对账报告 `missing`、`extra`、`content_hash_mismatch`、`snapshot_version_mismatch`、`duplicates`、`marker_mismatch` 和 `unmanaged_relationships`，并给出投影延迟。数量相同但键、generation 或 Hash 不同仍判定失败。

SQLite active 仅在 Neo4j 提交且精确验证后推进。回执丢失或进程崩溃后，以真实图对账恢复，不宣称跨库全局 exactly-once。

## 验证结果

真实 Neo4j **3 passed、0 skipped**，覆盖完整生命周期、两个投影者并发竞争、旧 generation stale write 回滚、删除保护、Hash 破坏与重建、回执丢失、进程硬崩溃和 8 路并发 JOIN。

最终 E4.1 **52 passed**；全量回归 **1508 passed、34 skipped、0 failed**。竞争实测日志见 `p0-snapshot-competition-tests.log`。
