# E2 评审问题处理说明

日期：2026-12-01

## 问题 1：真实 PostgreSQL／Neo4j 尚未完成端到端验证

结论：**评审意见成立，E2 不补写或冒充真实数据库结论。**

当前证据仅证明 MCP 契约、权限、双传输及领域适配一致性。真实链路

```text
LangGraph → MCP Client → MCP Server → 真实 MetadataService
          → 真实 Neo4j／目标元数据源 → 真实业务结果
```

列为 **E3 联调入口门禁**。届时至少要求：

- 使用真实 Neo4j 和目标元数据源，不用确定性夹具替代。
- 核对数据库、表、字段、关系、血缘与图谱统计的来源、更新时间和完整性。
- 同时执行 Stdio／HTTP 联调，并保留审计 Trace 与真实来源快照。
- 明确目标库只读账号和最小权限；测试失败不得自动降级为夹具通过。

## 问题 2：SQL／Retrieval MCP 尚未证明进入 SQL Agent 主链路

结论：**已在 E2 增加显式可选的实际主链路样例，不重写 SQLGenerator。**

新增 `core/mcp_tools/generation_client.py` 和 `tests/e2/test_e2_4_sql_generation_integration.py`，实际链路为：

```text
LangGraph SQL Generation 节点
  → SQLGenerationAgent
  → MCPGenerationAdapter
  → Retrieval MCP：search_few_shot + search_business_terms
  → 原 SQLGenerator／原 SQLGenerationChain
  → SQL MCP：validate_sql + check_query_scope
  → AgentResponse／SQL Artifact
```

- Stdio 与 Streamable HTTP 两种传输均执行完整链路。
- 审计逐项核对四个工具确实被调用，而不是独立工具测试。
- Prompt 中的检索内容明确标为不可信参考数据。
- SQL MCP 不可用时不向 Agent 返回未经验证的候选 SQL。
- 原 SQLGenerator 及其检索器不被适配器原地修改。
- 默认 SQL Generation 仍保持直连；该适配器是集成样例，不代表已切换生产主链路。
- `compare_semantic_signature` 仍是 Optimization 可复用接口，不强行插入无候选对比的 SQL Generation 流程。

## 问题 3：Stdio 每次新进程开销过高

结论：**实测结论保留，部署方式明确分层；不为追求性能绕过 MCP。**

| 场景 | 建议 |
|---|---|
| 本地开发 | 保留 Stdio，接受当前每次调用启动进程的开发和调试成本 |
| 自动化集成 | Stdio 与 Streamable HTTP 都保留真实链路测试 |
| 生产远程服务 | 优先评估持续运行的 Streamable HTTP Server，并配置 HTTPS、生产身份和资源限制 |
| Stdio 优化 | 后续评估持久进程和会话复用，先验证 SDK 生命周期、取消和并发安全 |
| HTTP 优化 | 后续评估会话复用；当前每次调用仍 initialize，不宣称已经复用 |

当前 Stdio median 668.545 ms 和 HTTP median 22.670 ms 的原始样本完整保留。会话复用尚未实现，性能报告不作未实测的改善承诺。

## 问题 4：测试令牌不是生产认证

结论：**评审意见成立，列为 E3 安全门禁。**

E2 只证明用户／服务身份分离、授权发现和调用、客户端租户防伪及无权限拒绝。E3 必须设计并验证：

```text
已认证用户 → LangGraph → A2A Metadata Node
           → 受限身份委派 → Metadata Agent → MCP Server
```

最低要求：

- 企业 OIDC／JWT 的签发方、受众、签名、过期和撤销校验。
- A2A 服务身份与最终用户身份分离，远程 Agent 不自动继承用户全部权限。
- 委派令牌绑定目标 Agent、租户、scope、受众和短有效期。
- MCP Server 再次验证用户与服务身份及对象级权限。
- 跨租户、令牌重放、错误受众、权限放大、过期和撤销测试。
- 凭据不得进入工具 JSON、Prompt、日志或 LLM 上下文。

在上述能力实现前，E2 测试身份不得作为生产认证方案启用。
