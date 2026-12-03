# E4.1.2 权威快照存储与 Schema Diff

## 实现

- `core/metadata/schema_diff.py`：数据库、表、字段、CONNECTS 关系和概念的稳定对象键；新增、删除、修改及前后 Hash。
- `core/metadata/snapshot_store.py`：独立 SQLite 权威仓，默认 `data/metadata_snapshots.db`，仅用于单实例或受控环境。
- `metadata_capture_generations` 与 `metadata_capture_allocations`：在采集开始前通过 `BEGIN IMMEDIATE` 原子发号并记录分配。
- `metadata_snapshots`：对 `(data_source_id, capture_generation)` 唯一约束，防止一个采集序号完成多个快照。
- `metadata_active_snapshots`：保存 active generation，完成回执时使用单调 CAS 推进。

## 状态与一致性

状态为 `captured → projecting → projected`，失败进入 `failed`，晚到旧 generation 进入 `late_superseded`。不完整快照禁止投影。普通导入和开始投影不会提前替换旧 active。

同一 ID＋相同内容和 generation 返回 duplicate；同 ID 不同内容或 generation 拒绝。新旧比较不再使用 `captured_at + snapshot_id`。旧采集先开始但晚完成、旧投影已进入 projecting 后才完成等情况，都不能覆盖更高 generation 的 active。

Neo4j 与 SQLite 不宣称全局 exactly-once。Neo4j 已提交而 SQLite 回执丢失时，必须先通过真实只读精确对账，再走显式 recovery 回执恢复。

## 生产边界

SQLite 发号和 active CAS 不等于共享多实例协调。共享 PostgreSQL SnapshotStore、跨进程并发投影、Lease／Fencing Token 和多副本故障恢复仍属于生产门禁，本阶段没有提前重写存储，也不宣称这些能力完成。

## 实际验证

覆盖 16 线程执行 64 次并发原子发号、两组新旧采集完成顺序、旧 captured_at 更大仍拒绝、projecting 旧快照 active CAS、重复导入、身份冲突、Diff、失败保留 active、重建和恢复回执。

最终 E4.1 **52 passed**，全量回归 **1508 passed、34 skipped、0 failed**。点名竞争日志见 `p0-snapshot-competition-tests.log`。
