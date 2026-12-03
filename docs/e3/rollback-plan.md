# E3 默认关闭与快速回滚方案

## 1. 默认状态

- `DATATALK_WORKFLOW_ENGINE=legacy`。
- `DATATALK_A2A_ENABLED=false`。
- `DATATALK_A2A_LOCAL_FALLBACK=false`。
- `DATATALK_MCP_ENABLED=false`。
- 未提供服务端身份解析器或受限委派令牌工厂时，A2A 不得装配。
- 生产 `requirements.txt` 未修改；候选环境可独立删除，不影响原环境。

## 2. 只回滚 A2A，保留 LangGraph

1. 设置 `DATATALK_A2A_ENABLED=false` 并重启应用。
2. 确认 `DATATALK_MCP_ENABLED=false`，恢复原 MetadataService 直连。
3. 停止独立 A2A 与 MCP 服务；不要删除 PostgreSQL Task 或审计数据。
4. 核对响应 `workflow_engine` 和实际服务日志，不能只凭配置文件认定流量切换完成。

## 3. 显式本地回退

仅在已评估远程故障且确需临时继续服务时设置：

```text
DATATALK_A2A_LOCAL_FALLBACK=true
```

回退结果带 `a2a_fallback.used=true` 和远程异常类型。默认禁止静默回退，防止调用方误以为数据来自已验证的远程链路。

## 4. 回滚到 Legacy

1. 设置 `DATATALK_WORKFLOW_ENGINE=legacy`。
2. 同时关闭 A2A 和 MCP Flag。
3. 重启应用，停止独立服务。
4. 运行现有业务冒烟、Feature Flag 和 E2 回退测试。

`tests/e3/test_e3_2_deployment.py` 已用独立进程验证默认 Legacy 不导入 A2A／LangGraph。E1 Feature Flag 和 E2 Rollback 用例与 E3 联合回归通过。

## 5. 数据与故障处置

- 回滚不删除 `datatalk_a2a_tasks`、`datatalk_a2a_operations` 或 E1 Checkpoint／业务表。
- 对未终态远程任务，先查询真实 Task 状态并核对 Artifact，不盲目重新提交不同请求。
- 同一操作重试必须保持幂等键、请求摘要和 Run；禁止以新操作键重复产生副作用。
- 进程内撤销／重放状态不是共享存储；多副本部署回滚或切换前必须替换为生产共享实现，并验证撤销策略连续性。

## 6. 验收限制

回滚机制不代表可以跳过生产身份、真实目标库或性能门禁。目标 Neon 元数据源当前未配置，企业 IdP 未实际接入；这些事项仍是生产启用前的未完成条件。
