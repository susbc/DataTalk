# DataTalk E4.1 冻结记录

日期：2026-12-02  
冻结标识：`E4.1-2026-12-02`  
状态：**P0 修订版已正式验收并冻结；E4.2、E4.3 暂缓；E5 仅进行实施前规划。**

## 1. 冻结依据

本记录依据正式验收结论建立，不重写验收时的实现、测试日志和报告。冻结范围包括 E4.1 核心实现、集成点、契约、测试、脚本及交付证据，共 39 个文件；逐文件 SHA-256 见 `e4-1-freeze-sha256.txt`。

Git 基线提交为：

```text
c72f1a272f62cfffd6ebef443d11fed3ded9e406
```

该提交是仓库基线，**不是 E4.1 完整内容的可恢复提交**。当前多项 E0～E4.1 成果尚未进入 Git 提交，因此本次以验收时的逐文件内容摘要识别冻结版本，不伪称已经形成 Git Tag 或不可变发布包。本次未提交、未推送、未打标签。

## 2. 已验收能力

1. `capture_generation` 在采集开始前原子分配，`snapshot_id` 只承担内容身份。
2. SQLite active 与 Neo4j Projection Marker 按 generation 单调推进；旧快照晚完成和旧投影者 stale write 均被拒绝。
3. JOIN 自动历史学习以来源 SQL ID、完整 SQL SHA-256 和算法版本确定事件身份；不同 SQL 即使 JOIN 相同也分别计数。
4. 真实 Neo4j 并发投影、图提交后硬崩溃及新进程对账恢复通过；不宣称 Neo4j／SQLite 全局 exactly-once。
5. E4.1 52 passed，其中真实 Neo4j 3 passed、0 skipped；全量 1508 passed、34 skipped、0 failed；Ruff 通过。
6. 专项实测日志：新旧快照竞争 4 passed，JOIN 身份 5 passed。

原始结果和测试命令以 `e4-1-final-report.md` 为准。本次冻结只登记既有实测证据，没有把文档工作冒充新一轮业务回归。

## 3. 保留的生产边界

- `MetadataSnapshotStore` 的 SQLite 实现仅适用于单实例或受控环境。
- 共享 PostgreSQL SnapshotStore、跨进程投影协调、Lease／Fencing、多副本投影和指标聚合尚未完成。
- 现有 `datatalk_active_tasks` 是进程内活跃任务 Gauge，不是全局积压或多实例汇总。
- 不引入 Kafka、Outbox、Inbox、Topic、DLQ 或 Worker；E4.2、E4.3 保持暂缓。
- E1～E3 已验收协议保持兼容，生产流量默认 Legacy 的回退原则不变。

## 4. 冻结后的变更规则

1. 不再对 E4.1 进行大规模架构调整；E5 通过适配、组合和新增生产治理能力复用本基线。
2. 安全修复或缺陷修复如必须修改冻结文件，须先提交变更原因、影响范围和回滚方案，经评审后形成新冻结标识。
3. 任一冻结文件变化后，旧 SHA-256 只用于识别原版本，不再证明修改后内容通过验收。
4. 重新验收至少运行 E4.1 全部测试、真实 Neo4j 测试、全量回归和 Ruff；涉及状态或协议时还要重跑对应 E1～E3 契约与恢复测试。
5. 禁止以重建图谱、清空业务历史或恢复 JOIN-only 自动身份作为变更／回滚手段。

## 5. 摘要校验

摘要对应 E4.1 冻结时的实现和原始日志。公开分支将快照竞争与 JOIN 身份日志中的本机路径相对化，原始日志保存在本地验收归档。归档摘要用于复核冻结时点的文件。

在仓库根目录可使用支持 `sha256sum` 的环境执行：

```bash
sha256sum -c docs/e4_1/e4-1-freeze-sha256.txt
```

macOS 若没有 `sha256sum`，可用 Python 按相同格式逐行计算并比较 SHA-256。摘要文件不包含连接串、凭据、业务数据或 Neo4j 数据转储。

**E4.1 到此冻结。后续 E5 方案完成前不进入实施。**
