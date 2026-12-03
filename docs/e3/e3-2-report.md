# E3.2 Metadata QA Agent 独立部署阶段报告

日期：2026-12-02

## 实际交付

- 新增独立 `scripts/e3/metadata_agent_server.py` 与 `scripts/e3/mcp_server.py`。
- LangGraph 的 Metadata Node 通过 `RemoteMetadataQAAgent` 和正式 A2A Client 调用独立 Agent。
- 远程 Agent 只调用现有 `MetadataQAAgent.execute`，再经 E2 MCP 工具访问原 `MetadataService`。
- RemoteAgentRegistry 仅发现 Agent Card，不参与业务数据转发。
- 原本地 Agent 保留；只有显式配置才允许回退，且响应带审计信息。
- A2A 与 MCP 均提供真实健康检查；独立服务停止后连接拒绝得到验证。
- 非本机独立 A2A 服务缺少 PostgreSQL TaskStore 时拒绝启动。

## 实测

`tests/e3/test_e3_2_deployment.py` 覆盖：

1. 真实 `LangGraph → A2A → Streamable HTTP MCP → MetadataService` 调用，和本地直连比较状态、内容、数据及 Artifacts。
2. 远程故障默认不切换路径；显式回退才调用本地 Agent。
3. 独立服务启动、健康检查、停止和故障隔离；默认 Legacy 进程不导入 A2A／LangGraph。
4. 两个独立服务入口的语法编译。

上述测试已包含在最新 E3＋Feature Flag 联合回归中；联合结果为 `24 passed, 2 skipped`，其中跳过项是未在该命令注入 DSN 的真实 PostgreSQL 用例。真实 PostgreSQL 恢复随后单独运行通过。

## 边界

- 本子阶段未服务化 SQL Generation、SQL Optimization 或 Dialect Conversion。
- 本机测试允许明文 loopback HTTP；非本机 Registry 强制 HTTPS。
- 独立入口可运行不等于生产 IdP、集群高可用或目标业务数据库已经验收。
