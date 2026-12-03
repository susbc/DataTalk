# E1 Checkpoint、多租户安全与回归验证报告

日期：2026-12-01  
结论：以下结果均来自实际执行，不包含预填测试数据。

## 1. 全新环境与依赖

- 环境：`.tmp/e1-fresh-venv`。
- 完整安装：E0 的 152 项候选 lock，使用 `--no-deps` 安装后执行 `pip check`。
- 实际结果：`No broken requirements found.`。
- LangGraph：`0.6.11`；`langgraph-checkpoint-postgres`：`2.0.25`。
- 生产 `requirements.txt` 未修改；主环境默认 Legacy 不导入 Checkpointer 可选依赖。

证据：`logs/e1/fresh-environment-install.log`、`docs/e0/e1-fresh-installed-lock.txt`。

## 2. 真实 PostgreSQL Checkpoint 验证

E1.1 在独立 Schema 中执行真实 `PostgresSaver.setup()`，运行最小 Router → Agent → Response 图，并验证：

1. 实际写入 Checkpoint，而非内存 Saver。
2. 新连接、新 Saver 实例重新读取相同 Checkpoint ID。
3. `thread_id`、`run_id`、tenant、AgentResponse 内容与输入一致。
4. `list` 能读取实际 Checkpoint 历史。
5. E1.2 五类现有领域 Agent、Fallback、多轮上下文和顺序子任务均通过真实 Checkpoint 执行。

最终 E1 测试还核对了每次故障恢复前后的真实 Checkpoint ID，以及 `task_run.latest_checkpoint_id` 与最新 Checkpoint 的一致性。

## 3. 多租户与运行角色安全

### 3.1 角色事实

- Migration、Application、Checkpointer 三个登录角色均为非超级用户且无 `BYPASSRLS`。
- Application 和 Checkpointer 不拥有测试 Schema 中任何表。
- FORCE RLS 与真实非所有者运行账号共同生效，不是仅创建策略的静态检查。

### 3.2 Application Runtime Role

| 检查 | 实际结果 |
|---|---|
| 同租户 SELECT | 可见本租户行 |
| 跨租户 SELECT | 返回 0 行 |
| 跨租户 UPDATE／DELETE | 影响 0 行 |
| 未设置 tenant 的查询 | 默认拒绝，返回 0 行 |
| 运行账号 DDL | `InsufficientPrivilege` |
| 连接归还连接池 | tenant 设置清空 |

### 3.3 Checkpointer Runtime Role

| 操作 | 跨租户实际结果 |
|---|---|
| get | `TenantAccessError` |
| put | `TenantAccessError` |
| put_writes | `TenantAccessError` |
| list | `TenantAccessError` |
| delete | `TenantAccessError` |
| resume | `TenantAccessError` |

授权适配层在每次操作前使用 Checkpointer 运行账号查询受 RLS 保护的 `workflow_thread`，不是只检查 State 中的 `tenant_id`。裸 thread ID 删除没有配置或绑定身份时默认拒绝。

Checkpointer 运行账号执行 `setup()` 被拒绝，直接读取 `business_task` 被数据库拒绝。Checkpoint 框架表不增加伪造 tenant 列；隔离边界是应用必须使用的 `AuthorizedPostgresSaver`，原始数据库凭据不得暴露给调用方。

证据：`logs/e1/pytest-e1-3-security.log`、`logs/e1/pytest-e1-final-full.log`。

## 4. 审批、取消、重试与幂等正常路径

4 项专项测试全部通过：

- pending → 真实数据库审批决定 → `Command(resume=...)` → completed；审批只消费一次，外部操作和 Artifact 各 1 个。
- pending 时取消；resume 后保持 canceled，外部操作 0 个。
- 外部服务前两次明确返回可重试 503；`max_retries=2` 时第 3 次成功，总 attempt=3，但外部 operation=1。
- completed 后再次 recover；Checkpoint ID 不变，不新增外部操作或 Artifact。

业务成功、幂等终态、结果 SHA-256 和 Artifact 在同一事务提交。Artifact 包含租户命名空间 URI、canonical JSON size、schema version 和结果摘要。

证据：`logs/e1/pytest-e1-3-reliability.log`。

## 5. 最终自动化回归

| 范围 | 命令范围 | 结果 | 日志 |
|---|---|---:|---|
| 全部 E1 | `tests/e1` | **29 passed** | `logs/e1/pytest-e1-all.log` |
| 全新环境全量 | 全部 pytest | **1419 passed, 10 skipped** | `logs/e1/pytest-e1-final-full.log` |
| 主环境现有业务 | `--ignore=tests/e1` | **1390 passed, 10 skipped** | `logs/e1/pytest-e1-final-main-legacy.log` |
| 主环境默认装配 | 空 Feature Flag | `main-env-default-legacy-ok` | 最终装配烟测实际输出 |

10 个 skipped 为现有条件跳过项，不是失败。主环境因未安装 PostgreSQL Checkpointer 而不收集 E1 测试；E1 的真实验证全部在完整 lock 的全新环境中执行。

## 6. 安全边界说明

- 当前 UI 不提供已验证租户身份；LangGraph 启用会 fail closed，不伪造 `default` tenant。
- 外部副作用测试服务使用独立 HTTP 进程与 PostgreSQL 持久化，测试结束已终止。
- 未以模拟异常、内存模型或 `sys.exit` 替代真实 Checkpoint、真实数据库和 SIGKILL 故障测试。
