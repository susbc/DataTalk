# E0 关键节点故障窗口矩阵

## 1. 适用范围与一致性原则

本矩阵是 E0 的恢复契约设计，不表示 LangGraph、A2A 或真实外部系统的故障注入已经完成。E0 已用可执行内存模型验证五类恢复语义；真实 Checkpointer 故障注入属于 E1，真实 A2A 网络故障属于 E3，外部 SQL 执行和审批的端到端故障注入属于 E5。

必须遵守以下不变量：

1. `business_task` 是业务生命周期的权威来源，LangGraph Checkpoint 只保存图执行和恢复状态；图内仅保存最近已核对的 `business_version`，`task_run.latest_checkpoint_id` 负责关联，不复制完整业务 State。
2. 外部操作必须先保留稳定的 `(tenant_id, operation, idempotency_key)`、请求摘要和 `external_operation_id`，再进入执行边界。租约到期不等于操作失败。
3. 外部结果未知时只能查询、核对和补偿，不能盲目重放。若外部系统既不支持幂等也不支持按操作 ID 查询，任务必须进入 `unknown` 并转人工核对。
4. 业务状态、幂等结果、Artifact 引用及审批消费记录应在同一 PostgreSQL 业务事务中提交。Checkpoint 是随后推进的恢复进度，不作为业务提交凭证。
5. 恢复时先验证已认证身份对应的租户归属，再读取 `workflow_thread` 和业务记录；`tenant_id` 不采用客户端自由输入值。
6. 所有重试都有次数、退避和总 deadline 上限。对账只推进到已证实的业务版本，不用旧 Checkpoint 覆盖新业务状态。

推荐提交顺序：

```text
预留业务任务与幂等记录（提交）
  -> 调用具有相同幂等键的外部操作
  -> 查询／接收外部回执
  -> 业务任务 + 幂等结果 + ArtifactRef + 审计索引（同一事务提交）
  -> 写 LangGraph Checkpoint
  -> 客户端确认
```

外部系统无法参与 PostgreSQL 事务，因此不存在跨两者的原子提交；本设计以幂等记录、可查询回执和恢复对账闭合窗口。

## 2. 故障窗口矩阵

| ID | 故障窗口 | 可观察状态 | 恢复方式 | 幂等策略 | 状态核对机制 | E0 测试与未来真实测试 |
|---|---|---|---|---|---|---|
| FW-01 | 外部操作成功，但 LangGraph Checkpoint 写入失败 | 外部已有回执；业务任务可能已完成；Checkpoint 仍为旧节点 | 重启后读取幂等记录和外部回执；先完成业务事务，再推进 Checkpoint；不重新执行外部节点 | 全链路复用同一幂等键和 `external_operation_id`；成功回执只记录一次 | 比对任务状态、`business_version`、外部回执、Artifact 哈希和 Checkpoint ID；缺失业务提交时先补业务记录 | E0 `FW-01`：外部调用计数必须为 1；E1 在 Checkpoint put 故障点终止进程并恢复；E5 对真实执行服务验证回执 |
| FW-02 | PostgreSQL 业务状态提交成功，但工作流状态未推进 | `business_task=completed/failed` 且版本已增加；图仍为 `running` 或旧 interrupt | 以业务任务为权威做单调对账，将图推进到对应完成／失败节点；禁止反向回滚业务状态 | 不重新获取幂等租约，不重新执行副作用；重复对账只产生相同关联 | 核对 `task_run.run_id`、`task_id`、`latest_checkpoint_id`、业务版本和终态；版本旧于业务时才更新 | E0 `FW-02`：业务版本 6→7 的关联恢复且外部调用为 0；E1 在业务提交后、图推进前崩溃并做重复恢复 |
| FW-03 | A2A Agent 已完成任务，但客户端连接中断 | 远程任务为终态并已有 Artifact；本地任务／图尚未确认 | 使用原 `remote_task_id` 重连查询任务和 Artifact；校验 Agent Card、任务 ID、schema 和哈希后再确认本地完成 | 首次提交使用稳定幂等键；重连不创建替代任务。若首次响应和 remote ID 均丢失，按幂等键向服务端查询，不能确认时进入 `unknown` | 核对本地 `task_id`、remote ID、Agent ID／版本、ArtifactRef、payload 哈希和业务版本；Registry 只用于发现，不转发结果 | E0 `FW-03`：提交次数为 1 并可拉取原 Artifact；E3 注入 SSE／HTTP 断连、服务重启、重复提交与取消 |
| FW-04 | 人工审批完成，但工作流恢复前进程崩溃 | `task_approval=approved`；图仍等待 interrupt；副作用尚未执行或结果未知 | 恢复后读取原审批，核对请求哈希、有效期、租户和权限；原子标记审批已消费并创建执行记录，再从对应 interrupt 恢复 | `(tenant_id, task_id, action_type)` 仅允许一个 pending；审批消费使用条件更新；审批不等于可重复执行凭证 | 比对审批 ID、run ID、请求哈希、decided_by／decided_at、消费状态及后续执行回执；过期或哈希变化必须重新审批 | E0 `FW-04`：审批请求和恢复消费均只发生 1 次；E1 做审批后崩溃／重复 resume；E5 做真实执行审批绕过测试 |
| FW-05 | 工作流恢复时重复触发外部操作 | 同一节点因旧 Checkpoint 被再次调度，或第一次结果处于未知状态 | 已成功：直接返回已存结果；未知：先查询原 `external_operation_id` 再对账；确认未执行且原请求未改变时才允许有限重试 | 数据库唯一键 `(tenant_id, operation, idempotency_key)` + 外部幂等键；请求摘要不一致必须拒绝；成功记录保留期不得短于最大重试／恢复窗口 | 比对幂等记录、租约、外部回执、任务版本、Artifact 和审计索引；发现两个不同操作 ID 时停止自动恢复并告警 | E0 `FW-05`：成功重试与未知结果恢复后外部调用总数均为 1；E1／E5 分别做图节点重复调度和真实执行端重复请求 |

## 3. 各场景的恢复决策

### 3.1 外部结果状态机

```text
reserved
  |-- 明确失败且可重试 --> failed_retryable --有限重试--> reserved
  |-- 已收到成功回执 -----> succeeded
  |-- 超时／断连／进程崩溃 -> unknown --查询原操作--> succeeded
                                      |--确认未执行--> failed_retryable
                                      |--仍无法确认--> 人工核对
```

`succeeded` 必须有 `external_operation_id`；仅凭本地锁超时不能推断“未执行”。同一幂等键的请求摘要变化属于新请求或协议错误，不得覆盖原记录。

### 3.2 业务与 Checkpoint 对账

- 业务版本高于 Checkpoint 关联版本：从业务权威记录恢复图位置，禁止重新执行已完成的副作用节点。
- 业务版本等于 Checkpoint 关联版本：重复恢复应为无操作。
- 业务版本低于 Checkpoint 关联版本：属于异常，不应以旧业务数据覆盖图状态；停止自动推进并审计。
- `latest_checkpoint_id` 只是关联指针，不是业务状态副本；框架内部 Checkpoint 的写入和迁移由 LangGraph 管理。

### 3.3 A2A 断连核对

Metadata Node 必须持久化本地 task、remote task、Agent ID／版本和请求摘要的关联。Artifact 只有在任务终态、契约版本、来源和 SHA-256 均通过校验后，才写入 `artifact_ref` 并确认主流程完成。RemoteAgentRegistry 不参与该数据传输。

### 3.4 审批消费

审批决定与恢复执行不是同一事务，因此需要“已审批”和“已消费”两个不同事实。消费必须是带版本的单事务条件更新；消费后、执行前崩溃由 FW-01／FW-05 的幂等记录继续闭合，不能通过重新审批解决。

## 4. E0 实际执行结果

执行命令：

```bash
.venv/bin/python scripts/e0/validate_failure_windows.py
.venv/bin/python -m pytest -q tests/e0/test_failure_windows.py
```

机器可读结果见 `docs/e0/failure-window-validation-results.json`。五个模型均实际运行，验证了：外部操作最多一次、未知结果先查询、业务状态向图进度单调对账、A2A 原任务结果可拉取、审批不会重复消费。

这些结果只证明恢复契约模型按预期工作，不证明真实组件已经具备故障恢复能力。E1／E3／E5 必须保留对应测试编号，提交真实故障注入日志后才能关闭该项验收。

## 5. E1 真实进程故障注入阻断门禁

E1 必须至少实现 `FW-01-REAL`，完整覆盖“LangGraph Node → 外部操作成功 → 强制终止 Python 进程 → 新进程启动 → 恢复 Checkpoint → 查询原操作记录 → 对账且不重复执行”。该用例是 E1 的阻断项，不能用抛异常、`sys.exit()`、回滚事务、进程内状态重置或现有内存模型替代。

### 5.1 测试拓扑与确定性故障点

- 在独立子进程中运行真实 LangGraph 图和 `PostgresSaver`，业务状态、Checkpoint 和幂等记录使用真实 PostgreSQL。
- 外部副作用由可控的独立测试服务执行，并将 `idempotency_key`、`external_operation_id`、请求摘要、结果和调用次数持久化；不得仅以子进程内存计数作为证据。
- 通过测试专用同步点确认外部操作已经提交并生成回执，然后在下一次 Checkpoint 写入前对工作进程发送 `SIGKILL`（或非 POSIX 环境的等价强制终止）。父进程必须确认进程异常退出，而不是正常返回。
- 启动全新 Python 进程，重新创建图和 Checkpointer，使用原 `tenant_id + thread_id + run_id` 恢复；不得复用旧进程的内存对象或模块状态。
- 恢复入口先按稳定幂等键／外部操作 ID 查询原操作，核对请求摘要和回执，再完成业务状态与 Checkpoint 对账。外部结果未知时先查询，不能盲目重放。

### 5.2 必须断言的结果与留证

1. 外部操作持久化记录和 `external_operation_id` 均只有 1 份，恢复前后调用总数严格为 1。
2. 恢复后的业务终态、`business_version`、幂等回执、Artifact 哈希与 Checkpoint 进度一致，最终图状态符合预期。
3. 对同一运行再次执行恢复仍为无操作，不产生第二个外部操作、审批消费或 Artifact。
4. 日志必须记录故障点、被强杀 PID 及退出状态、重启 PID、原／新 Checkpoint ID、幂等键、外部操作 ID、对账结果和外部调用次数；敏感值必须脱敏。
5. E1 还需按矩阵完成其负责的 FW-02、FW-04、FW-05 真实场景。E1 的独立外部测试服务只证明通用副作用恢复链路，不替代 E3 的真实 A2A 断连和 E5 的真实 SQL 执行服务故障注入。
