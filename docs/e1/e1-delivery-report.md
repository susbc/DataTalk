# DataTalk E1 工程实施与最终验收申请报告

日期：2026-12-01  
状态：**E1.1～E1.4 已实现并完成验证，等待验收；未进入 E2。**

## 1. 交付结论

E1 已在不删除 Legacy Orchestrator、不重写现有领域能力的前提下，实现真实可运行的 LangGraph 工作流、PostgreSQL Checkpoint、租户归属授权、Interrupt 审批、取消、有限重试、幂等、Artifact 对账、真实进程崩溃恢复、业务对照和 Feature Flag 回滚。

默认应用仍为 Legacy。当前 Streamlit 没有已验证租户身份，因此未切换 UI 生产流量，也未伪造默认租户。

## 2. E1.1～E1.4 完成情况

| 子阶段 | 实际交付 | 验证结果 |
|---|---|---|
| E1.1 最小运行闭环 | 全新 lock 环境、StateGraph、真实 PostgreSQL Checkpointer、Router → Agent → Response | 新连接读取相同 Checkpoint；全量回归通过 |
| E1.2 现有 Agent 迁移 | Router 条件路由、五类现有 Agent、顺序子任务、Artifacts、Fallback、多轮上下文 | 领域 Agent 与组合回归通过 |
| E1.3 可靠性与安全 | 三运行角色、授权 Saver、线程归属、审批、取消、重试、幂等、Artifact、故障恢复 | 真实角色隔离通过；FW-01～FW-05 SIGKILL 测试 5/5 |
| E1.4 兼容与切换 | 隔离业务对照、Feature Flag、安全装配、显式 Legacy 回滚 | 8/8 业务投影对照；Feature Flag 7/7 |

## 3. 关键实测结果

- 全部 E1：**29 passed**。
- 全新环境全量：**1419 passed，10 skipped**。
- 主环境现有业务：**1390 passed，10 skipped**。
- 真实进程故障：**5/5**，所有故障 worker 均观察退出码 **-9**。
- 多租户：Application 跨租户读写拒绝；Checkpointer get／put／put_writes／list／delete／resume 跨租户拒绝。
- 业务对照：Metadata、SQL Generation、Optimization、Dialect Conversion、Fallback、Clarification、Missing Agent、顺序子任务全部一致。
- 性能：总体 80 样本／引擎，median 5.416 → 17.828 ms，p95 11.352 → 37.877 ms；不含 LLM 网络耗时。

完整机器可读摘要：`docs/e1/test-summary.json`。

## 4. 十项交付要求索引

| 要求 | 交付物 |
|---|---|
| 1. E1.1～E1.4 实际代码 | `core/workflow/`、`scripts/e1/`、`tests/e1/` |
| 2. 新增和修改文件清单 | 本报告第 6 节 |
| 3. LangGraph 工作流架构图 | `docs/e1/workflow-architecture.md` |
| 4. PostgreSQL Checkpoint 实际验证 | `docs/e1/verification-report.md`、真实故障 JSON |
| 5. 五类故障窗口真实测试报告 | `docs/e1/failure-window-report.md`、`docs/e1/failure-window-real-results.json` |
| 6. 多租户安全测试报告 | `docs/e1/verification-report.md` |
| 7. Legacy／LangGraph 业务对照 | `docs/e1/comparison-performance-report.md`、`docs/e1/legacy-langgraph-comparison.json` |
| 8. 全量回归结果 | `docs/e1/verification-report.md`、`logs/e1/pytest-e1-final-full.log` |
| 9. 性能与延迟变化 | `docs/e1/comparison-performance-report.md`、`docs/e1/performance-comparison.json` |
| 10. 回滚与最终验收申请 | `docs/e1/rollback-plan.md`、本报告 |

## 5. 可靠性与安全核心保证

1. `tenant_id` 由服务端身份解析器注入；客户端不能覆盖。
2. 每次 Checkpoint 操作前查询受 RLS 保护的 `workflow_thread`，不是只信任 State。
3. Application 与 Checkpointer 使用不同真实运行角色，均非超级用户、无 BYPASSRLS、无表所有权。
4. 审批存于 PostgreSQL，真实 LangGraph interrupt 恢复后单次消费。
5. 只有明确可重试错误进入有限重试；unknown 只能查询原 operation。
6. 外部回执、请求摘要、结果摘要和 Artifact 必须一致。
7. 业务成功、幂等终态和 Artifact 同事务提交；重复恢复保持同一 Artifact。
8. 所有测试强杀点均需测试环境显式开启，生产默认关闭。

## 6. 新增与修改文件清单

### 修改现有文件

- `core/app_context.py`：默认 Legacy 的 Feature Flag 装配入口；无可选依赖时主环境仍可运行。

### 新增工作流实现

- `core/workflow/__init__.py`
- `core/workflow/state.py`
- `core/workflow/minimal.py`
- `core/workflow/graph.py`
- `core/workflow/service.py`
- `core/workflow/postgres.py`
- `core/workflow/reliability.py`
- `core/workflow/operation_graph.py`
- `core/workflow/factory.py`
- `core/workflow/e1_migration.sql`

### 新增实际验证脚本

- `scripts/e1/external_operation_service.py`
- `scripts/e1/fault_worker.py`
- `scripts/e1/run_fault_injection.py`
- `scripts/e1/run_performance_comparison.py`

### 新增自动化测试

- `tests/e1/__init__.py`
- `tests/e1/test_e1_1.py`
- `tests/e1/test_e1_2.py`
- `tests/e1/test_e1_3_security.py`
- `tests/e1/test_e1_3_reliability.py`
- `tests/e1/test_e1_3_fault_injection.py`
- `tests/e1/test_e1_4_feature_flag.py`
- `tests/e1/test_e1_4_comparison.py`

### 新增交付报告与原始证据

- `docs/e1/workflow-architecture.md`
- `docs/e1/verification-report.md`
- `docs/e1/failure-window-report.md`
- `docs/e1/comparison-performance-report.md`
- `docs/e1/rollback-plan.md`
- `docs/e1/e1-delivery-report.md`
- `docs/e1/test-summary.json`
- `docs/e1/failure-window-real-results.json`
- `docs/e1/legacy-langgraph-comparison.json`
- `docs/e1/performance-comparison.json`
- `logs/e1/` 下安装、分阶段测试、故障 worker、全量回归和性能原始日志。

生产 `requirements.txt` 无变更。E0 已交付文件不在本清单中重复列出。

## 7. 复现命令

```bash
# 全新环境 E1 全量
E1_POSTGRESQL_DSN='postgresql://<migration-or-test-admin>@127.0.0.1:55432/datatalk_e1' \
  .tmp/e1-fresh-venv/bin/python -m pytest -q tests/e1

# 真实 SIGKILL 故障注入
E1_POSTGRESQL_DSN='postgresql://<migration-or-test-admin>@127.0.0.1:55432/datatalk_e1' \
  .tmp/e1-fresh-venv/bin/python scripts/e1/run_fault_injection.py

# 性能对照
E1_POSTGRESQL_DSN='postgresql://<migration-or-test-admin>@127.0.0.1:55432/datatalk_e1' \
  .tmp/e1-fresh-venv/bin/python scripts/e1/run_performance_comparison.py \
  --samples 20 --warmup 3

# 主环境现有业务回归
.venv/bin/python -m pytest -q --ignore=tests/e1
```

测试使用独立临时 Schema，结束后清理。报告不保存数据库密码。

## 8. 验收时需注意的边界

1. FW-03 是通用 HTTP 外部副作用断连恢复，不是 E3 A2A 验收。
2. 未实施真实 SQL 执行服务的 E5 故障注入。
3. 业务对照使用明确的可序列化投影，不排除业务字段，但排除运行期诊断、独立时间戳及 Legacy 循环聚合别名；不宣称原始字节一致。
4. LangGraph 小请求编排和 Checkpoint 开销已实测上升，生产启用前需按实际端到端延迟预算复核。
5. 当前 UI 默认 Legacy，只有未来接入已验证身份上下文后才可启用 LangGraph。
6. 未创建 MCP Server、A2A Server、Kafka、Outbox、Inbox；未进入 E2～E5。

**E1 到此停止，等待验收。**
