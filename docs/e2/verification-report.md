# E2 实际运行验证报告

日期：2026-12-01

## 1. 验证环境

统一使用 `.tmp/e1-fresh-venv/bin/python`，未修改生产 `requirements.txt`。

| 依赖 | 实测版本 |
|---|---|
| MCP | 1.26.0 |
| LangGraph | 0.6.11 |
| Pydantic | 2.12.5 |
| Starlette | 1.10.0 |
| HTTPX | 0.28.1 |
| AnyIO | 4.13.0 |
| Uvicorn | 0.55.0 |
| jsonschema | 4.26.0 |
| OpenTelemetry API／SDK | 1.45.2 |

## 2. 最终自动化结果

| 验证 | 结果 | 证据 |
|---|---|---|
| E2 全部测试 | **43 passed** | `logs/e2/pytest-e2-final.log` |
| 全新环境全量回归 | **1439 passed，33 skipped** | `logs/e2/pytest-full-fresh.log` |
| E2 + E1 Feature Flag 阶段检查 | 41 passed，1 skipped | `logs/e2/pytest-e2-and-feature-flag.log` |
| 14 工具 Stdio／HTTP 对照 | 28/28 数据与规范化信封一致 | `docs/e2/direct-mcp-comparison.json` |
| SQL Generation 主链路 | Stdio／HTTP 均通过 Retrieval → SQLGenerator → SQL MCP | `logs/e2/pytest-sql-generation-mcp.log` |
| 磁盘 JSON Schema | 14 套输入／输出全部独立校验 | `tests/e2/test_e2_4_contracts.py` |
| 性能 | Direct 30、Stdio 8、HTTP 20 个有效样本 | `docs/e2/performance-comparison.json` |

最终全量回归是在契约 `$id` 修复、运行时边界和 SQL Generation 主链路测试加入后重新执行的结果，不沿用早期通过数字。

## 3. 分阶段验证内容

### E2.1 基础框架

- 真实 Stdio 和 Streamable HTTP initialize、授权发现、结构化调用。
- 无效身份、Trace 传播、客户端超时、同步 Client 在已有事件循环中运行。
- 输入输出 Schema、稳定错误码、工具白名单和统一成功／失败信封。

### E2.2 Metadata／Graph

- 8 个工具调用现有 MetadataService／SemanticRegistry 接口。
- 数据库、表和数据源权限过滤；分页游标防篡改。
- `source`、`updated_at`、`is_complete`、`schema_version`、`snapshot_id` 完整保留。
- 图谱关系统计明确标注不是实际数据库全量。

### E2.3 SQL／Retrieval

- 真实 SQLFluff、sqlglot、FAISS、BM25 路径执行。
- 多语句、写操作、危险函数、系统 Schema、内部表和超范围查询被拦截。
- Few-shot 按租户、数据源、方言和治理身份过滤。
- 语义签名差异可检测；签名一致不被解释为结果等价。

### E2.4 安全、集成与可靠性

- 用户／服务双重授权、授权发现、凭据拒绝、异常文本消毒、Prompt Injection 数据化。
- 超时、并发、取消、超大结果、异常恢复、非有限数值和 OTel 异常边界。
- 真实 StateGraph → MetadataQAAgent → SyncMCPClient → Stdio Server → FakeMetadata 调用链成功，并产生含用户、服务、工具、Trace 的安全摘要审计。
- SQLGenerationAgent 可选样例在 Stdio／HTTP 上实际执行 Retrieval MCP、原 SQLGenerator 和 SQL MCP；审计确认四个工具依次进入主链路，SQL MCP 不可用时失败关闭。
- MCP 拒绝响应通过现有 Agent 转为安全失败响应。
- 默认 Legacy 独立进程不导入 MCP／LangGraph；MCP 关闭时恢复原直连注册表。

## 4. 跳过项与未验证范围

最终 33 个跳过项的原因已逐项记录在 `logs/e2/pytest-full-fresh.log`：

- 3 个既有 `is_safe_sql 未实现` 跳过。
- 3 个既有 LangChain 兼容性跳过。
- 3 个需要显式启用的真实 Neo4j 集成／装载测试跳过。
- 1 个 E0 真实 PostgreSQL DDL 测试因未配置 `E0_POSTGRESQL_DSN` 跳过。
- 23 个 E1 真实 PostgreSQL、Checkpoint、故障注入、对照或 Feature Flag 测试因未配置 `E1_POSTGRESQL_DSN` 跳过。

因此，本轮没有新增真实 PostgreSQL 或 Neo4j 集成通过结论。E1 历史真实数据库报告仍保留在 `docs/e1/`，但不作为本轮重新运行的证据。

## 5. 回归缺陷及处理

首轮全量回归发现 E2 导出的磁盘 Schema 缺少 E0 加载器要求的 `$id`，结果为 2 failed、1429 passed、33 skipped。随后为全部 E2 输入／输出及 source-info Schema 增加唯一 `$id`，没有修改或绕过 E0 校验器。最终重跑为 1439 passed、33 skipped。

## 6. 复现命令

```bash
.tmp/e1-fresh-venv/bin/python scripts/e2/export_contracts.py
.tmp/e1-fresh-venv/bin/python -m pytest -q tests/e2
.tmp/e1-fresh-venv/bin/python scripts/e2/run_comparison.py
.tmp/e1-fresh-venv/bin/python scripts/e2/run_performance.py
.tmp/e1-fresh-venv/bin/python -m pytest -q -rs
```

真实数据库复测必须显式提供测试 DSN；不得将跳过项改写为通过。
