# Legacy／LangGraph 业务对照与性能报告

日期：2026-12-01

## 1. 业务结果对照

结果：**8/8 场景通过可序列化业务投影对照。**

| 场景 | 意图 | SQL | Artifacts | 错误 | ConversationContext |
|---|---|---|---|---|---|
| Metadata QA | 一致 | 无 SQL，一致 | 一致 | 一致 | 一致 |
| SQL Generation | 一致 | 一致 | 一致 | 一致 | 一致 |
| SQL Optimization | 一致 | 一致 | 一致 | 一致 | 一致 |
| Dialect Conversion | 一致 | 一致 | 一致 | 一致 | 一致 |
| Fallback | 一致 | 无 SQL，一致 | 一致 | 一致 | 一致 |
| Clarification | 一致 | 无 SQL，一致 | 一致 | 一致 | 一致 |
| Missing Agent 错误 | 一致 | 无 SQL，一致 | 一致 | 一致 | 一致 |
| 顺序子任务 | 一致 | 一致 | 一致 | 一致 | 一致 |

每个引擎使用独立会话 ID、SQLite ContextManager、Agent 实例和确定性 SQLGenerator Mock；不在生产链路双写。

对照投影明确排除：

- `run_id`、thread ID、耗时和引擎名等运行期诊断。
- 独立执行产生的 `source_info.updated_at`。
- 编排诊断 `route／agent_calls` 的存在形式差异。
- Legacy 已有 `all_artifacts` 循环别名；顶层 Artifacts、SQL 和 `completed_tasks` 仍完整比较。

因此本报告不宣称原始响应字节完全相同。对照过程中发现并修复了 LangGraph 在 Missing Agent 路径上额外替换 Legacy 错误响应内容的问题。

原始逐字段结果：`docs/e1/legacy-langgraph-comparison.json`。  
测试日志：`logs/e1/pytest-e1-4-comparison.log`。

## 2. 性能测量方法

- 场景：Metadata QA、SQL Generation、SQL Optimization、Dialect Conversion。
- 每个场景、每个引擎：3 次预热 + **20 个计时样本**；总体每引擎 **80 个样本**。
- 奇偶样本交替 Legacy／LangGraph 执行顺序。
- 使用现有真实领域 Agent；SQLGenerator 使用确定性 Mock，隔离外部 LLM／网络耗时。
- LangGraph 使用真实 PostgreSQL、`AuthorizedPostgresSaver`、独立运行角色和每次 tenant 归属查询。

## 3. 实际延迟结果

单位：ms。

| 场景 | Legacy median | LangGraph median | Legacy p95 | LangGraph p95 |
|---|---:|---:|---:|---:|
| Metadata QA | 0.490 | 10.401 | 0.588 | 11.118 |
| SQL Generation | 0.590 | 10.809 | 0.677 | 11.799 |
| SQL Optimization | 10.696 | 24.484 | 11.269 | 40.171 |
| Dialect Conversion | 10.489 | 23.833 | 11.488 | 37.877 |
| **总体合并样本** | **5.416** | **17.828** | **11.352** | **37.877** |

总体变化：

- median：**+12.412 ms，+229.18%**。
- p95：**+26.526 ms，+233.67%**。
- mean：5.966 ms → 18.559 ms，**+12.593 ms**。

相对百分比较高的原因是 Legacy 的 Metadata／SQL Mock 基线低于 1 ms。该结果反映本机小请求中的编排、RLS 归属校验和 Checkpoint 写入开销，不能外推为包含 LLM 与真实数据库查询的端到端请求同比例退化。E1 未预设性能验收阈值；若部署延迟预算不足，应保持 Legacy 并按回滚方案切换。

原始样本和逐场景变化：`docs/e1/performance-comparison.json`。  
运行日志：`logs/e1/performance-comparison.log`。
