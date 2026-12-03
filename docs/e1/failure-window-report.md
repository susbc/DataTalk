# E1 五类真实进程故障窗口测试报告

日期：2026-12-01  
结果：**FW-01～FW-05 全部通过，自动化 5/5。**

机器可读原始证据：`docs/e1/failure-window-real-results.json`。  
最终一轮原始进程日志：`logs/e1/fault-e9adfc41bf/`。  
自动化日志：`logs/e1/pytest-e1-3-fault-injection.log`、`logs/e1/pytest-e1-final-full.log`。

## 1. 真实故障注入方法

每例均执行：独立 Python worker → 到达指定故障点 → `os.kill(pid, SIGKILL)` → 父进程确认退出码 **-9** → 启动全新 Python 进程 → 读取真实 PostgreSQL Checkpoint 与业务记录 → 查询原外部操作 → 对账恢复。

测试强杀点只有同时满足 `DATATALK_E1_TEST_MODE=1` 和指定 `E1_CRASH_POINT` 才启用，生产默认关闭。未使用抛异常、`sys.exit`、事务回滚或进程内状态重置代替崩溃。

## 2. 实际结果

| 窗口 | 强杀位置 | 强杀前业务状态 | 新进程恢复后 | 外部 operation | Artifact | 结果 |
|---|---|---|---|---:|---:|---|
| FW-01 | 外部成功，业务提交前 | running／reserved | completed／succeeded | 1 | 1 | 通过 |
| FW-02 | 业务提交成功，Checkpoint 推进前 | completed／succeeded | completed／succeeded | 1 | 1 | 通过 |
| FW-03 | HTTP 已提交但断连，业务标 unknown 后 | unknown | completed／succeeded | 1 | 1 | 通过 |
| FW-04 | 审批提交完成，工作流 resume 前 | running，审批 approved 未消费 | completed，审批单次消费 | 1 | 1 | 通过 |
| FW-05 | FW-01 型崩溃后连续两次新进程 recover | running／reserved | completed／succeeded | 1 | 1 | 通过 |

所有场景均观察到：

- 崩溃进程退出码为 -9，恢复进程 PID 与崩溃 PID 不同。
- 恢复前已有真实 Checkpoint；恢复后 Checkpoint ID 推进。
- `task_run.latest_checkpoint_id` 等于恢复后的真实 Checkpoint ID。
- 外部操作 ID 在恢复前后保持一致，没有重复副作用。
- `artifact_ref` 仅 1 行，Artifact SHA-256 与幂等记录及外部结果一致。
- 业务任务和 run 最终为 completed，幂等记录为 succeeded。

## 3. 各窗口恢复语义

### FW-01：外部操作成功，业务状态未提交

恢复时先从外部服务查询原幂等键对应回执，核对请求摘要后提交业务终态和 Artifact；不再次执行外部操作。

### FW-02：业务提交成功，工作流状态未推进

业务终态和 Artifact 已存在，但图仍停在旧 Checkpoint。恢复重新对账同一回执，保持相同 Artifact 和业务权威终态，再推进 Checkpoint。

### FW-03：远程任务完成，客户端连接中断

外部 HTTP 服务在 PostgreSQL 提交后主动断连。worker 将结果标为 unknown 后被 SIGKILL；新进程只查询原操作，不重新提交。该用例是**通用 HTTP 外部副作用恢复验证，不是 A2A 验收**。真实 A2A 故障注入属于 E3。

### FW-04：审批完成，恢复前进程崩溃

首个 worker 产生真实 interrupt；数据库审批提交后，另一 worker 在 resume 前被强杀。全新进程使用 `Command(resume=...)` 恢复，审批 `consumed_run_id` 与原 run 一致，只消费一次。

### FW-05：恢复时重复触发外部操作

首次恢复后，再由另一全新进程执行 recover。第二次恢复不推进 Checkpoint，不新增外部 operation、attempt、审批消费或 Artifact，结果响应和摘要保持一致。

## 4. 证据字段

JSON 中逐场景保存：崩溃点、前后 PID、退出状态、thread／run／task ID、幂等键、外部 operation ID、原／新 Checkpoint ID、业务状态与版本、审批消费字段、Artifact ID／hash／size、外部调用次数、恢复动作及原始日志路径。
