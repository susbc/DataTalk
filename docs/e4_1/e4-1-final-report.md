# DataTalk E4.1 最终验收报告（P0 修订版）

日期：2026-12-02  
范围：元数据快照、Neo4j 图谱一致性、JOIN 历史学习幂等、生产指标基线  
状态：两项 P0 修订及生产边界说明完成，等待正式冻结验收

## 1. 最终结论

本轮在既有 E4.1 实现上完成最小范围修订，没有重写 MetadataService、GraphBuilder 或 Neo4j Repository，没有修改 E1～E3 已验收协议，没有引入 Kafka、Outbox、Inbox、Topic、DLQ 或 Worker，也没有启动 E4.2、E4.3 或 E5。

最终实际验证：

- 全量回归：**1508 passed、34 skipped、0 failed**，44.57 秒。
- E4.1 专属测试：**52 passed、0 failed**。
- 真实 Neo4j 专属测试：**3 passed、0 skipped**。
- P0 新旧快照竞争点名场景：**4 passed**，含真实 Neo4j 并发投影。
- P0 JOIN 身份点名场景：**5 passed**。
- Ruff：**All checks passed**。
- Warning：12 条既有 A2A／Protobuf 依赖弃用提示，无测试失败；跳过项未计为通过。

## 2. P0-1：capture_generation 版本排序

### 2.1 开始采集前原子发号

`MetadataSnapshotStore.begin_capture(data_source_id)` 在源端采集开始前执行：

1. 通过 SQLite `BEGIN IMMEDIATE` 串行化发号。
2. 原子递增每个 `data_source_id` 的 `last_allocated_generation`。
3. 在 `metadata_capture_allocations` 记录 generation 和开始时间。
4. 写入 `capture_started` 审计。

`MetadataSnapshot.capture` 必须显式接收 `capture_generation`；未通过 `begin_capture` 分配的 generation 不允许导入快照仓。同一 generation 不允许完成多个不同快照。

### 2.2 身份与顺序分离

- `capture_generation`：唯一的新旧版本排序依据。
- `snapshot_id`：内容身份，不再承担版本排序。
- `captured_at`：采集完成时间，不参与新旧判断。
- `content_hash`：只覆盖规范化 Schema 内容，不包含 generation 或采集时间。

因此，旧采集即使更晚完成、得到更大的 `captured_at`，也不能覆盖后开始但具有更高 generation 的新采集。

### 2.3 SQLite active 单调 CAS

`metadata_active_snapshots` 保存 active generation。`complete_projection` 在事务内同时执行项目性检查和数据库条件更新：

```text
candidate generation > 当前 active generation（不同快照）
或同 active 快照显式重建
        │
        ▼
INSERT ... ON CONFLICT ... DO UPDATE
WHERE active.capture_generation <= candidate.capture_generation
        │
        ├── 条件失败：回滚，拒绝旧 generation 覆盖
        └── 条件成功：推进 active 并记录审计
```

已补充“旧投影已进入 `projecting`，新快照随后完成 active，旧投影最后提交”的测试，最终 active 仍保持新 generation。

### 2.4 Neo4j marker 单调 CAS 与 stale write 拒绝

受管节点、关系和 `MetadataProjection` marker 均保存 `capture_generation`。marker 只接受：

- 更高 generation；或
- 同 generation、同 snapshot_id 的显式重建。

事务内 validator 同时核对 marker generation、每个对象的 generation、snapshot_id、Schema 版本、对象键和 Hash。旧投影者即使已开始写入，也无法通过校验，整个 Neo4j 事务回滚。

### 2.5 新旧快照竞争实测

`docs/e4_1/p0-snapshot-competition-tests.log` 保存了实际运行输出，覆盖：

| 测试 | 实际结果 |
| --- | --- |
| 旧采集先开始、晚完成；新采集后开始、先完成 | 旧快照导入为 `late_superseded`，新快照保持 active |
| 旧 generation 的 `captured_at` 更大 | 仍按 generation 判旧，不能覆盖新 active |
| 旧投影已开始，新 active 先推进，旧回执最后提交 | generation 检查／CAS 拒绝，active 不变 |
| 两个真实 Neo4j 投影者并发竞争 | 新 generation 最终一致；随后旧投影者 stale write 整批回滚 |

另有 16 线程执行 64 次并发原子发号测试，实际返回 generation 恰好为 1～64，无重复。

## 3. P0-2：JOIN 历史学习事件身份

### 3.1 自动学习身份

自动历史学习现在必须同时提供：

- 稳定 `source_sql_id`；
- 完整 SQL 的小写 SHA-256；
- 内部算法版本 `JOIN_LEARNING_VERSION`。

默认事件身份为：

```text
event_id = SHA256(
  source_sql_id + sql_sha256 + join_learning_version
)
```

缺少来源 ID 或完整 SQL Hash 时直接拒绝自动学习。已删除“仅通过规范化 JOIN 内容生成自动 event_id”的回退路径。

### 3.2 显式 event_id 边界

调用方仍可显式传入 SHA-256 `event_id`。此时去重边界由调用方负责；JOIN 内容 Hash 只用于审计，不参与事件身份。显式 event_id 且未提供 SQL Hash 时，也不会退回 JOIN 内容自动去重。

### 3.3 权重算法保持不变

原 `_apply_history_joins` 的权重计算公式未修改。`JoinLearningBatch.event_id` 唯一约束、同事务 marker 和关系更新、失败回滚机制继续保留：

- 同一历史 SQL 重复提交：返回 `duplicate=1`，不增加 `occurrence_count`。
- 两条不同 SQL 即使 JOIN 完全相同：生成不同 event_id，分别学习。
- 并发创建冲突：只有查询到获胜方已提交 marker 后才返回 duplicate。
- marker 不保存原始 SQL。

历史页手动入口继续传历史记录 ID 和完整 SQL SHA-256。

### 3.4 JOIN 身份实测

`docs/e4_1/p0-join-identity-tests.log` 保存了实际运行输出：

- 同一 SQL 第一次学习使测试关系计数从 3 增至 4，重复提交保持 4。
- 两条不同 SQL 的 JOIN 内容完全相同，事件 ID 分别为不同 SHA-256；计数依次从 3 增至 4、5。
- 日志显示原权重算法连续计算 `0.500 → 0.550 → 0.595`，证明不是跳过第二条 SQL。
- 缺来源 ID、缺 SQL Hash、只有 JOIN 内容均按预期拒绝。
- 显式 event_id 测试通过。

## 4. 其余 E4.1 能力保持有效

### 4.1 Snapshot 契约和时间语义

`core/metadata/snapshot.py` 与 `contracts/metadata/v1/metadata-snapshot.schema.json` 包含：

- `data_source_id/snapshot_id/capture_generation/schema_version/content_hash`。
- `source_updated_at/observed_at/captured_at/snapshot_created_at/projected_at`。
- `source/is_complete/parent_snapshot_id` 和规范化四类 Schema 内容。

源端无法提供 `source_updated_at` 时严格为 `null`。旧 `SourceInfo.updated_at` 仅是观测时间兼容别名，未修改 E2／E3 封闭 MCP envelope。

### 4.2 Schema Diff 与快照状态机

`core/metadata/schema_diff.py` 继续提供数据库、表、字段、关系和概念级 added／removed／changed 及前后 Hash。

状态为 `captured → projecting → projected`，失败进入 `failed`，旧 generation 晚到进入 `late_superseded`。不完整快照禁止激活，普通导入不提前替换 active。

默认仓文件仍为独立的 `data/metadata_snapshots.db`，不污染业务历史表。

### 4.3 Neo4j 一致性与恢复

继续复用 `Neo4jGraphBuilder.build()`，并保留：

- 受管对象版本标记和事务内精确 validator。
- CONNECTS、DERIVES_TO、DEPENDS_ON 及其他受管关系失效。
- 删除前 `GraphTombstone` 审计。
- 不使用 `DETACH DELETE` 清理业务节点；历史／手工关系阻止删除时整批回滚。
- missing、extra、Hash、generation／版本、重复对象、marker 和非受管关系对账。
- active 重建和真实只读 recovery 回执。

真实进程测试仍在 Neo4j 提交后、SQLite 回执前通过 `os._exit(23)` 硬终止；新进程对账恢复 active，无重复对象。该路径不宣称跨 Neo4j／SQLite 全局 exactly-once。

### 4.4 指标更名

原：

```text
datatalk_task_backlog{kind="active_inprocess"}
```

已更名为：

```text
datatalk_active_tasks{operation="metadata_a2a",data_class="..."}
```

该 Gauge 仅表示当前 A2A 进程内活跃任务数，不再使用 backlog 名称，不表示数据库全局队列深度。

其余 SQL、Metadata、MCP、A2A、Graph、Snapshot、JOIN 和恢复指标保留。`DATATALK_DATA_CLASS` 仅接受 `test/manual/business/unknown`，敏感信息和高基数 ID 不得进入标签。

## 5. 生产边界与生产门禁

### 5.1 当前明确边界

**SQLite SnapshotStore 仅适用于单实例或受控环境。**

本轮的发号、active CAS 和真实 Neo4j 并发测试证明当前实现能够处理所测进程内竞争及单写者恢复语义，但不证明：

- 多服务实例共享 SnapshotStore；
- 跨进程投影调度和互斥；
- 投影者宕机后的 Lease 接管；
-  stale 投影者的分布式 Fencing；
- 多副本全局任务积压或统一监控聚合。

这些能力没有在本轮提前重写，也没有宣称完成。

### 5.2 正式生产部署前门禁

| 门禁 | 当前状态 | 未来验收证据要求 |
| --- | --- | --- |
| 共享 PostgreSQL SnapshotStore | 未实施 | 多实例共享仓、事务发号、active CAS、迁移与回滚测试 |
| 跨进程并发投影协调 | 未实施 | 多进程竞争、调度互斥、故障接管和结果核对 |
| Lease／Fencing Token | 未实施 | Lease 过期、接管、旧持有者写入拒绝和进程崩溃测试 |
| 多实例指标聚合 | 未实施 | 外部采集、实例聚合、标签基数与持久化验证 |
| 生产集群性能与容量 | 未验收 | 生产等比数据量、P50／P95／P99、并发与故障场景 |

以上属于生产部署前独立门禁，不在本次 E4.1 中提前实施。

## 6. 真实 Neo4j 与性能复测

### 6.1 真实测试覆盖

三项真实 Neo4j 测试均实际执行、未跳过：

1. 完整生命周期、重复导入、历史关系保护、Tombstone、旧版本拒绝、Hash 破坏检测、active 重建、回执恢复和 8 路并发 JOIN。
2. 真实子进程在图提交后、SQLite 回执前硬崩溃，新进程对账恢复。
3. 两个投影者并发竞争，新 generation 最终一致，旧 generation stale write 回滚。

所有对象使用隔离 ID 并定向清理，没有清空用户现有图谱。

### 6.2 P0 后性能复测

环境：本机真实 Neo4j，非生产集群；1 个数据库、20 张表、160 个字段、19 条关系。原始数据见 `real-neo4j-performance.json`，运行输出见 `p0-real-neo4j-performance-run.log`。

| 操作 | 样本数 | Median | P95／Max |
| --- | ---: | ---: | ---: |
| 普通 Loader 写入提交 | 5 | 16.337 ms | 33.506 ms |
| 初始快照投影 | 1 | 140.640 ms | 140.640 ms |
| 完整快照重建＋精确验证 | 5 | 36.511 ms | 37.941 ms |
| 精确只读对账 | 10 | 5.466 ms | 14.739 ms |
| 重复 JOIN 拒绝 | 10 | 0.396 ms | 1.462 ms |
| 1000 次 `inc + observe` | 1 批 | 2.851 ms／批 | 平均 2.851 µs／次 |

快照重建／普通 Loader median 比值为 **2.235**。小样本仅用于当前环境回归，不构成生产容量或生产尾延迟结论。

## 7. 最终测试命令与结果

### 7.1 E4.1

```bash
DATATALK_DATA_CLASS=test ./.tmp/e3-candidate-venv/bin/python \
  -m pytest tests/e4_1 -q
```

```text
52 passed in 1.27s
```

其中真实 Neo4j：**3 passed、0 skipped**。

### 7.2 全量回归

```bash
DATATALK_DATA_CLASS=test ./.tmp/e3-candidate-venv/bin/python -m pytest -q
```

```text
1508 passed, 34 skipped, 12 warnings in 44.57s
```

### 7.3 Ruff

```bash
./.tmp/e3-candidate-venv/bin/python -m ruff check \
  core/metadata/snapshot.py core/metadata/schema_diff.py \
  core/metadata/snapshot_store.py core/observability \
  core/graph_builder/snapshot_projection.py \
  core/graph_builder/loader/weight_initializer.py \
  core/graph_builder/loader/neo4j_writer.py core/graph_builder/main.py \
  core/a2a_agents/server.py scripts/e4_1 tests/e4_1
```

```text
All checks passed!
```

## 8. 本轮 P0 修改文件

核心代码：

- `core/metadata/snapshot.py`：generation 契约、校验、序列化及 IR 元数据。
- `core/metadata/snapshot_store.py`：原子发号、分配审计、generation 排序和 active CAS。
- `core/graph_builder/snapshot_projection.py`：对象／marker generation、单调推进和对账。
- `core/graph_builder/loader/weight_initializer.py`：来源 SQL 事件身份，移除 JOIN-only 自动回退。
- `core/a2a_agents/server.py`：`datatalk_active_tasks` 指标更名及静态检查清理。
- `contracts/metadata/v1/metadata-snapshot.schema.json`：generation 必填约束。

测试和工具：

- `tests/e4_1/test_e4_1_1_snapshot_contract.py`
- `tests/e4_1/test_e4_1_2_snapshot_store_diff.py`
- `tests/e4_1/test_e4_1_3_projection.py`
- `tests/e4_1/test_e4_1_4_join_idempotency.py`
- `tests/e4_1/test_e4_1_6_real_neo4j.py`
- `scripts/e4_1/run_real_neo4j_benchmark.py`

证据与文档：

- `docs/e4_1/p0-snapshot-competition-tests.log`
- `docs/e4_1/p0-join-identity-tests.log`
- `docs/e4_1/p0-real-neo4j-performance-run.log`
- `docs/e4_1/real-neo4j-performance.json`
- `docs/e4_1/test-metrics-snapshot.json`
- `docs/e4_1/e4-1-1-snapshot-contract.md`
- `docs/e4_1/e4-1-2-snapshot-store-diff.md`
- `docs/e4_1/e4-1-3-neo4j-projection.md`
- `docs/e4_1/e4-1-4-join-idempotency.md`
- `docs/e4_1/e4-1-5-metrics.md`

## 9. 回滚边界

- Snapshot 服务仍未接入 Legacy 主链路；可停止调用并保留旧 GraphBuilder 路径。
- 新增 generation 仓和审计文件可停止读写并归档，不需要清空业务历史库。
- 已产生的 marker、generation 属性和 Tombstone 应按 `data_source_id` 定向审计处理，禁止全图清理。
- JOIN 原权重算法无需回滚；若回退事务外层，必须保留“禁止 JOIN-only 自动身份”的安全约束，不能重新引入 P0-2。
- 指标更名无持久化迁移；旧 backlog 时序不再产生，新指标为 `datatalk_active_tasks`。
- 回滚后必须重跑 E4.1、真实 Neo4j 和全量回归。

## 10. 冻结验收对照

| 评审要求 | 证据 | 状态 |
| --- | --- | --- |
| 原子递增 capture_generation | `begin_capture`、16 线程执行 64 次发号测试 | 完成 |
| 开始采集时分配 | 分配表、采集前审计、未分配导入拒绝 | 完成 |
| Marker 与 active generation 单调 CAS | SQLite 条件更新、Neo4j marker validator | 完成 |
| 旧 generation 晚完成拒绝 | 两组采集竞争＋projecting CAS 测试 | 完成 |
| snapshot_id 不承担排序 | generation 独立比较，时间反序测试 | 完成 |
| 并发投影与 stale write | 真实 Neo4j 竞争日志 | 完成 |
| JOIN 来源 SQL 稳定身份 | source ID＋完整 SQL Hash＋算法版本 | 完成 |
| 禁止 JOIN-only 自动身份 | fail-closed 测试 | 完成 |
| 不同 SQL 相同 JOIN 分别计数 | 两条事件及 3→4→5 实测日志 | 完成 |
| 原权重算法保留 | `_apply_history_joins` 未改公式，日志验证 | 完成 |
| SQLite 生产边界 | 第 5 节 | 已明确 |
| PostgreSQL／跨进程／Lease／Fencing | 第 5.2 节生产门禁 | 未实施，不虚报 |
| 指标语义更名 | `datatalk_active_tasks` | 完成 |
| 全部回归与静态检查 | 52／3／1508 及 Ruff | 通过 |

**E4.1 到此停止，等待正式冻结验收；不进入 E4.2、E4.3 或 E5。**
