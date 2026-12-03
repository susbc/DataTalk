# E1 Feature Flag 与回滚方案

日期：2026-12-01

## 1. 默认与快速回滚

默认不设置任何变量，或显式设置：

```bash
DATATALK_WORKFLOW_ENGINE=legacy
```

应用继续使用现有 `DataTalkAgentService` 和 Legacy Orchestrator。回滚不需要删除任何现有 Agent，也不需要反向执行 E1 additive DDL。

推荐回滚步骤：

1. 停止接收新的 LangGraph 请求。
2. 将 `DATATALK_WORKFLOW_ENGINE` 设置为 `legacy`，或移除该变量及 E1 DSN 配置。
3. 使用原主环境和原生产依赖重启应用。
4. 验证默认服务类型为 `DataTalkAgentService`，再恢复流量。
5. 对切换前未完成的 business_task 先核对幂等记录、外部 operation 和 Artifact；不得因人工重试而重复外部副作用。

Checkpoint 与 E1 业务表可保留用于审计和恢复核对。Legacy 不读取这些表，回滚时无需删除数据。

## 2. 显式启用 LangGraph 的必要条件

以下四项缺一不可：

```bash
DATATALK_WORKFLOW_ENGINE=langgraph
DATATALK_E1_APP_DSN='postgresql://<application-runtime-role>@<host>/<db>'
DATATALK_E1_CHECKPOINT_DSN='postgresql://<checkpoint-runtime-role>@<host>/<db>'
DATATALK_E1_POSTGRESQL_SCHEMA='<explicit-schema>'
```

此外，装配调用方必须提供服务端 `identity_resolver`。应用和 Checkpointer DSN 必须明确使用不同的数据库运行角色；不接受无用户名 DSN，也不回退到管理员 DSN。

当前 Streamlit 没有已验证租户身份解析器，因此即使设置上述数据库变量也会安全拒绝装配。这是有意行为，不会生成默认租户。

## 3. 失败策略与回退语义

- 未知引擎值：报配置错误，不猜测、不自动选择。
- 缺少 DSN／Schema／身份解析器：fail closed。
- 启用过程中的连接或装配异常：关闭已创建资源并抛出异常。
- **不会在 LangGraph 配置错误时静默回退 Legacy**，避免运维人员误以为新链路已经生效。
- 快速回滚是运维人员显式切换到 `legacy` 后重启，不是同一请求内自动双写或重试。

## 4. 数据与在途任务注意事项

- `e1_migration.sql` 仅增加审批消费字段和一致性约束；Legacy 回滚不依赖这些字段。
- 不将 LangGraph Checkpoint 内部表当作业务任务权威表。
- 已从 external unknown 状态恢复的任务必须先查询原 operation；不能清空状态后盲目重放。
- 切换期间不要删除 Legacy Orchestrator，直到 E1 正式验收并完成生产观察期。

## 5. 已验证的回滚能力

Feature Flag 专项测试 **7/7 通过**，覆盖：默认 Legacy 惰性加载、真实 LangGraph 装配、身份注入、客户端 tenant 覆盖拒绝、缺失身份拒绝、缺失配置拒绝、相同角色拒绝、未知引擎拒绝及显式切回 Legacy。

证据：`logs/e1/pytest-e1-4-feature-flag.log`。
