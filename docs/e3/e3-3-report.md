# E3.3 远程任务生命周期与真实故障注入报告

日期：2026-12-02

## 生命周期能力

- Agent Discovery、Task 创建／查询／取消、Message、Artifact 和 SSE 进度均使用正式 A2A SDK。
- 服务端原子幂等映射与 SDK PostgreSQL TaskStore 分离，不引入 Outbox／Inbox。
- 重复提交恢复原 Task；请求摘要或 Run 变化拒绝；活跃任务不重复执行领域操作。
- 客户端只对网络、传输、流中断和超时执行恢复；401、协议与契约错误不误重试。
- 在取得 Task ID 之前断连时，按 Context＋幂等键＋请求摘要查询原 Task。
- 在取得 Task ID 之后断连时，查询原任务；长时间未终态才用同一幂等请求接管。
- 支持超时、取消、有限恢复等待、服务重启接管、Artifact Schema 与 SHA-256 核对。

## 自动化结果

`tests/e3/test_e3_3_lifecycle.py` 的 4 项真实 HTTP／SSE 测试通过：

1. 重复提交返回原 Task／Artifact，领域服务只调用一次，绑定变化拒绝。
2. 首个真实 SSE 事件后、Client 暴露 Task ID 前强制断连，仍恢复原 Task，领域服务只执行一次。
3. 取得 Task ID 后发生真实读取超时，恢复原 Artifact，不重复执行。
4. 取消返回 `A2A_TASK_CANCELED`；服务端超时返回 `A2A_METADATA_TIMEOUT` 和失败终态。

## 真实 PostgreSQL＋独立进程 SIGKILL

测试：`tests/e3/test_e3_3_postgres_recovery.py`  
服务：`scripts/e3/fault_agent_server.py`，仅测试使用。  
数据库：本机真实 PostgreSQL；每次使用独立临时 Schema，结束清理。

实际顺序：

```text
独立 A2A Python 进程
  → 已进入真实领域处理并记录 PID
  → SIGKILL，观察进程终止
  → 同端口启动全新 Python 进程
  → Client 恢复原 Task
  → 相同请求接管未完成操作
  → 核对完成状态、Artifact 和数据库唯一记录
```

最新单独复验：`1 passed`，约 7.53 秒。核对结果：

- 恢复前后 Task ID 相同。
- 恢复响应和重复提交 Artifact SHA-256 相同。
- 客户端确实经历断连并触发原请求接管事件。
- 新进程 PID 与被强杀进程不同。
- `datatalk_a2a_operations` 只有一条映射。
- `datatalk_a2a_tasks` 只有一条对应完成 Task，且只有一份 Artifact。

该结果证明 E3 A2A 进程崩溃恢复，不与 E1 的五类通用工作流故障窗口混为一谈；E1 FW-01～FW-05 另由全量真实数据库回归执行。
