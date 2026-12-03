# DataTalk E2 MCP 工具标准化交付与验收申请

日期：2026-12-01  
状态：**E2.1～E2.4 已实现并完成本阶段验证，等待验收；未进入 E3。**

## 1. 交付结论

已交付真实可运行的统一 MCP Server／Client、Stdio／Streamable HTTP 双传输、14 个只读工具、版本化 JSON Schema、用户与服务双重授权、Trace、资源限制、安全消毒、LangGraph Metadata QA 集成和默认关闭的回滚路径。

现有 MetadataService、Neo4j 查询、SQL Validator、AST、RAG 与术语解析继续作为领域实现，没有被平行重写。Legacy Orchestrator 业务逻辑未修改。

## 2. 核心实测结论

- E2：**43 passed**。
- 全新环境全量：**1439 passed，33 skipped**。
- 14 个工具 × Stdio／HTTP：**28/28 数据及规范化信封与直连一致**。
- 14 套输入／输出 Schema：独立校验通过，带唯一 `$id`。
- 真实 LangGraph → Metadata QA → MCP Stdio → 领域服务链路通过，并核对审计 Trace。
- SQL Generation 可选主链路样例在 Stdio／HTTP 均通过：Retrieval MCP → 原 SQLGenerator → SQL MCP，校验不可用时不返回候选 SQL。
- 默认 Legacy 不导入 MCP／LangGraph；MCP 关闭即可恢复原直连，SQL Generation 默认仍为直连。
- 性能：轻量 `list_databases` median 为 Direct 0.085 ms、Stdio 668.545 ms、HTTP 22.670 ms；Stdio 包含每次新进程启动成本。

本轮未配置真实 E0／E1 PostgreSQL DSN，也未启用真实 Neo4j 集成，因此相关跳过项不计为通过。完整原因见 `docs/e2/verification-report.md`。

## 3. 十项交付要求索引

| 要求 | 交付物 |
|---|---|
| 1. MCP Server／Client 实际代码 | `core/mcp_tools/`、`scripts/e2/server.py` |
| 2. Metadata／Graph／SQL／Retrieval 工具清单 | `docs/e2/architecture.md`、`contracts/mcp/v1/manifest.json` |
| 3. 每个工具的 JSON Schema | `contracts/mcp/v1/` 下 28 个工具 Schema |
| 4. MCP 与原领域服务一致性 | `docs/e2/direct-mcp-comparison.json`、`docs/e2/comparison-performance-report.md` |
| 5. LangGraph + MCP 真实调用链 | `tests/e2/test_e2_4_langgraph_integration.py`、`tests/e2/test_e2_4_sql_generation_integration.py`、`docs/e2/architecture.md` |
| 6. 身份、授权、越权、注入测试 | `docs/e2/security-report.md`、`tests/e2/test_e2_4_security_reliability.py` |
| 7. 超时、分页、并发、异常恢复 | `tests/e2/test_e2_4_security_reliability.py`、`tests/e2/test_e2_4_runtime_boundaries.py` |
| 8. 全量回归 | `logs/e2/pytest-full-fresh.log`、`docs/e2/verification-report.md` |
| 9. 性能对比 | `docs/e2/performance-comparison.json`、`docs/e2/comparison-performance-report.md` |
| 10. 最终交付与回滚 | 本报告、`docs/e2/rollback-plan.md`、`docs/e2/test-summary.json` |

## 4. 新增和修改文件清单

### 新增 MCP 领域适配实现

- `core/mcp_tools/__init__.py`
- `core/mcp_tools/errors.py`
- `core/mcp_tools/security.py`
- `core/mcp_tools/spec.py`
- `core/mcp_tools/schemas.py`
- `core/mcp_tools/pagination.py`
- `core/mcp_tools/runtime.py`
- `core/mcp_tools/telemetry.py`
- `core/mcp_tools/server.py`
- `core/mcp_tools/client.py`
- `core/mcp_tools/services.py`
- `core/mcp_tools/registry.py`
- `core/mcp_tools/metadata.py`
- `core/mcp_tools/sql_tools.py`
- `core/mcp_tools/retrieval.py`
- `core/mcp_tools/metadata_client.py`
- `core/mcp_tools/generation_client.py`：显式可选的 Retrieval MCP → 原 SQLGenerator → SQL MCP 主链路适配样例，不修改默认装配。

### 新增 LangGraph 集成

- `core/workflow/mcp.py`：显式 MCP Feature Flag、Client 装配和 Metadata QA 注册表适配。

### 修改现有文件

- `core/workflow/factory.py`：仅在显式 LangGraph 且 MCP Flag 开启时接入 MCP；默认路径保持不变。

生产 `requirements.txt`、Legacy Orchestrator、SQLGenerator、RAG、Neo4j Repository、Validator、Correctness、Preflight 与数据库连接实现未修改。

### 新增可执行入口和验证脚本

- `scripts/e2/server.py`
- `scripts/e2/probe_server.py`
- `scripts/e2/test_domain_server.py`
- `scripts/e2/export_contracts.py`
- `scripts/e2/run_comparison.py`
- `scripts/e2/run_performance.py`

### 新增自动化测试

- `tests/e2/__init__.py`
- `tests/e2/helpers.py`
- `tests/e2/cases.py`
- `tests/e2/test_e2_1_framework.py`
- `tests/e2/test_e2_2_metadata_graph.py`
- `tests/e2/test_e2_3_sql_retrieval.py`
- `tests/e2/test_e2_4_security_reliability.py`
- `tests/e2/test_e2_4_langgraph_integration.py`
- `tests/e2/test_e2_4_contracts.py`
- `tests/e2/test_e2_4_consistency.py`
- `tests/e2/test_e2_4_rollback.py`
- `tests/e2/test_e2_4_runtime_boundaries.py`
- `tests/e2/test_e2_4_sql_generation_integration.py`

### 新增契约、报告与原始证据

- `contracts/mcp/v1/`：14 套输入／输出 Schema、manifest、source-info 和公共错误码 Schema。
- `docs/e2/review-response.md`：四项评审问题的处理结论与 E3 门禁。
- `docs/e2/architecture.md`
- `docs/e2/verification-report.md`
- `docs/e2/security-report.md`
- `docs/e2/comparison-performance-report.md`
- `docs/e2/rollback-plan.md`
- `docs/e2/test-summary.json`
- `docs/e2/direct-mcp-comparison.json`
- `docs/e2/performance-comparison.json`
- `docs/e2/e2-delivery-report.md`
- `logs/e2/`：E2、Feature Flag、契约、全量回归、一致性和性能原始日志。

## 5. 验收边界

1. 当前身份方案只用于测试，不是生产 OIDC 或身份委派。
2. MCP 默认关闭，尚未切换生产流量。
3. 未实现 Execution／Explain MCP、自主 Query Execution Agent、A2A、Kafka、Outbox、Inbox。
4. SQL 静态安全校验不能替代数据库层只读权限、资源限制和受控执行。
5. 语义签名一致不证明 SQL 结果等价。
6. 图谱统计与血缘只代表 Neo4j 已导入子集。
7. Stdio 每次新进程成本已实测暴露，生产部署前需评估持久会话／进程。
8. 本轮真实 PostgreSQL／Neo4j 测试未运行，相关历史结果不被冒充为本轮证据。

**E2 到此停止，等待验收，不自动进入 E3。**
