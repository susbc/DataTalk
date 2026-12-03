# E2 直连／MCP 一致性与性能报告

日期：2026-12-01

## 1. 14 工具一致性

对 14 个工具分别执行统一直连、真实 Stdio 和真实 Streamable HTTP 调用，共形成 **28 组 MCP／直连对照**。

结果：

- **28/28 `data` 精确一致**。
- **28/28 统一信封一致**，仅排除每次独立产生的 `trace_id` 和 `source_info.updated_at`。
- `source`、`is_complete`、`schema_version`、`snapshot_id`、`semantic_version`、错误结构均参与比较。
- 所有 14 个成功输出另用磁盘上的版本化 JSON Schema 独立验证通过。

证据范围：MCP 1.26 双传输、ToolGateway、SQLFluff、sqlglot、FAISS 和 BM25 为真实实现；Metadata、Neo4j 与 Embedding 使用确定性测试夹具。这是协议适配一致性验证，不是外部数据库集成验收。

原始结果：`docs/e2/direct-mcp-comparison.json`。  
运行日志：`logs/e2/direct-mcp-comparison.log`。

## 2. 性能测量方法

测量工具：`list_databases`，使用确定性 Metadata 领域夹具，隔离协议和网关开销。

- 每条路径先预热 2 次。
- Direct：30 个样本。
- Stdio：8 个样本；当前实现**每次调用都启动新 Python 进程**。
- Streamable HTTP：20 个样本；服务进程预热后持续运行，每次调用仍新建会话并 initialize。
- p95 使用 nearest-rank；保留全部原始样本。
- 不包含 LLM、真实数据库网络、Neo4j 网络或 Checkpoint 写入。

## 3. 实测结果

单位：ms。

| 路径 | 样本数 | Median | p95 | Mean | Min | Max |
|---|---:|---:|---:|---:|---:|---:|
| Direct | 30 | 0.085 | 0.099 | 0.087 | 0.082 | 0.118 |
| Stdio（每次新进程） | 8 | 668.545 | 725.585 | 677.303 | 649.572 | 725.585 |
| Streamable HTTP（持久服务） | 20 | 22.670 | 23.941 | 24.496 | 22.105 | 56.775 |

相对 Direct：

- Stdio median 增加 **668.460 ms**，p95 增加 **725.486 ms**。主要反映新进程启动、导入、initialize 和关闭成本。
- HTTP median 增加 **22.585 ms**，p95 增加 **23.842 ms**。

这些数字只代表本机轻量夹具请求，不能外推为完整 Text2SQL 端到端延迟。部署前还需用真实领域数据与目标延迟预算复测。

部署建议：

- 本地开发保留 Stdio；当前每次调用新进程，开销已量化。
- 集成测试同时保留 Stdio 与 HTTP，SQL Generation 主链路样例已在两种传输执行。
- 生产远程服务优先评估持续运行的 Streamable HTTP Server，并先满足 HTTPS、生产身份和资源限制。
- 持久 Stdio 进程、Stdio／HTTP 会话复用尚未实现；优化前必须验证 MCP SDK 生命周期、取消和并发安全，不为性能绕过 MCP。

原始样本：`docs/e2/performance-comparison.json`。  
运行日志：`logs/e2/performance-comparison.log`。
