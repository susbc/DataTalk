# E2 默认关闭与快速回滚方案

## 1. 默认状态

- `DATATALK_MCP_ENABLED` 默认值为 `false`。
- `DATATALK_WORKFLOW_ENGINE` 默认值仍为 `legacy`。
- 默认 Legacy 路径通过独立进程验证，不导入 MCP 或 LangGraph。
- 生产 `requirements.txt` 未修改；MCP 依赖仅使用 E0 候选兼容的全新环境验证。

## 2. 回滚步骤

### 仅回滚 MCP，保留 LangGraph

1. 设置 `DATATALK_MCP_ENABLED=false`，或删除该变量。
2. 重启对应应用实例。
3. 保留 E1 必需的 PostgreSQL、Checkpoint 和服务端身份配置。
4. Metadata QA 自动恢复原 `MetadataService` 直连；其他 Agent 从未替换。

### 回滚到 Legacy

1. 设置 `DATATALK_WORKFLOW_ENGINE=legacy`。
2. 设置 `DATATALK_MCP_ENABLED=false`。
3. 停止独立 MCP HTTP Server；Stdio 子进程随调用会话退出。
4. 重启应用并执行现有业务冒烟测试。

## 3. 数据与依赖回滚

- E2 没有数据库 DDL、Outbox、Inbox、Kafka 主题或业务状态迁移，无需数据回滚。
- 不删除 E1 Checkpoint 或业务表。
- 保留 `core/mcp_tools/` 文件不会影响默认 Legacy；无需为回滚删除代码。
- 若候选依赖环境不兼容，继续使用现有生产环境，不将候选 lock 强制写入生产 `requirements.txt`。

## 4. 回滚验证

- `tests/e2/test_e2_4_rollback.py` 验证默认 Legacy 不导入 MCP／LangGraph。
- `tests/e2/test_e2_4_langgraph_integration.py` 验证 MCP 与直连 Metadata QA 的字段结果一致，并可切回原注册表。
- `tests/e1/test_e1_4_feature_flag.py` 的非数据库用例通过；真实 PostgreSQL 装配用例本轮因未提供 DSN 跳过，历史结果不作为本轮新证据。
- 最终全量回归：**1439 passed，33 skipped**。

回滚后仍需按实际启用入口检查服务日志和响应中的 `workflow_engine`，不得仅凭配置文件假定流量已经切换。
