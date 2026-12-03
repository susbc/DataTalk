# DataTalk E2 MCP 工具标准化架构

日期：2026-12-01  
状态：E2 已实现，默认关闭，等待验收；未进入 E3～E5。

## 1. 设计边界

E2 只标准化现有只读领域能力。MetadataService、Neo4j Repository、SQL Validator、Correctness、SQL AST、BM25、FAISS、Few-shot 与业务术语解析仍由原领域模块实现，MCP 层不建立平行实现。

本阶段不包含 Execution／Explain MCP、自主 Query Execution Agent、A2A Server、Kafka、Outbox 或 Inbox。

## 2. 调用链

```mermaid
flowchart LR
    U[用户请求] --> LG[LangGraph Metadata QA 节点]
    LG --> MA[现有 MetadataQAAgent]
    MA --> AD[MCPMetadataService 适配器]
    AD --> SC[SyncMCPClient 独立事件循环]
    SC -->|Stdio 或 Streamable HTTP| MS[DataTalkMCPServer]
    MS --> IR[服务端身份解析与授权发现]
    MS --> AG[AsyncToolGateway 超时与并发]
    AG --> G[ToolGateway Schema 鉴权与审计]
    G --> MD[现有 MetadataService]
    G --> SQL[现有 SQL Validator / AST]
    G --> RAG[现有 KnowledgeRetriever / SemanticTermResolver]
    MD --> N[(Neo4j / 元数据来源)]
    G --> OT[OpenTelemetry / 安全摘要审计]
```

`SyncMCPClient` 只负责同步 LangGraph 节点与异步 MCP SDK 的线程边界。每次调用执行真实 MCP initialize；当前 Stdio 客户端每次调用启动一个新服务进程，HTTP 模式可连接持续运行的服务进程。

### SQL Generation 可选主链路样例

除 Metadata QA 外，E2 还增加了不显式修改 SQLGenerator 的 SQL 主链路适配样例：

```mermaid
flowchart LR
    LG[LangGraph SQL Generation 节点] --> SA[现有 SQLGenerationAgent]
    SA --> GA[MCPGenerationAdapter]
    GA --> FS[Retrieval MCP: search_few_shot]
    GA --> BT[Retrieval MCP: search_business_terms]
    FS --> SG[原 SQLGenerator / SQLGenerationChain]
    BT --> SG
    SG --> VS[SQL MCP: validate_sql]
    VS --> QS[SQL MCP: check_query_scope]
    QS --> AR[AgentResponse / SQL Artifact]
```

该样例在 Stdio 和 HTTP 上均实际运行。它只代理 Few-shot／业务术语扩展点，其他知识检索、Schema、生成链、历史保存和内部治理逻辑仍由原 SQLGenerator 完成。SQL MCP 不可用时失败关闭，不返回未经验证的候选 SQL。

**此样例未接入默认 factory，默认 SQL Generation 仍为直连。** `compare_semantic_signature` 继续作为 Optimization 的可复用接口，不在没有候选 SQL 对比的生成流程中强行调用。

## 3. 统一协议

每个工具具有：

- 稳定的名称、领域、权限 scope 和只读 annotations。
- 版本化输入、输出 JSON Schema；磁盘契约带唯一 `$id`。
- 成功／失败统一信封：`tool`、`schema_version`、`trace_id`、`source_info`、`semantic_version`、`data` 或 `error`。
- 超时、最大结果字节数和最大并发限制。
- 稳定公共错误码，下游驱动异常文本不进入公共响应。

`source_info` 固定包含 `source`、`updated_at`、`is_complete`、`note`、`schema_version`、`snapshot_id`。图谱统计明确标注只覆盖 Neo4j 已导入子集，语义快照保留模型版本和内容摘要。

## 4. 工具清单

| 领域 | 工具 | Scope |
|---|---|---|
| Metadata | `list_databases` | `metadata:read` |
| Metadata | `list_tables` | `metadata:read` |
| Metadata | `get_table_schema` | `metadata:read` |
| Metadata | `search_columns` | `metadata:read` |
| Graph | `get_table_relations` | `graph:read` |
| Graph | `get_lineage` | `graph:read` |
| Graph | `get_graph_stats` | `graph:read` |
| Graph | `get_semantic_snapshot` | `graph:read` |
| SQL | `parse_sql` | `sql:validate` |
| SQL | `validate_sql` | `sql:validate` |
| SQL | `check_query_scope` | `sql:validate` |
| SQL | `compare_semantic_signature` | `sql:validate` |
| Retrieval | `search_few_shot` | `retrieval:read` |
| Retrieval | `search_business_terms` | `retrieval:read` |

完整输入输出定义见 `contracts/mcp/v1/manifest.json` 及 28 个工具 Schema 文件。

## 5. 安全与数据面

- 用户身份和服务身份必须同时具备 scope；数据库、表、数据源和全局图谱统计还有对象级限制。
- Stdio 测试令牌只从 JSON-RPC `_meta` 读取；HTTP 只从 Bearer 头读取。客户端自声明的租户、主体和权限被忽略。
- 身份不进入工具 JSON 参数；数据库密码、DSN、Authorization 等字段在客户端和服务端边界被拒绝。
- 分页游标绑定查询摘要，页大小为 1～50；字段搜索限制最大扫描窗口。
- 返回文本始终作为不可信数据，不得覆盖系统或授权指令；凭据字段、过深结构、不可序列化对象、NaN 和无穷数值失败关闭。
- SQL 语义签名一致只表示静态风险检查一致，`equivalence_proven` 永远为 `false`，不能替代目标库业务结果验证。

## 6. 装配与回滚

只有同时显式启用 LangGraph 和 `DATATALK_MCP_ENABLED=true` 时，才用 `MCPMetadataService` 替换 Metadata QA 的服务适配器。SQL Generation、Optimization、Dialect Conversion、Fallback 和其他 Agent 保持原实例。

默认 Legacy 不导入 MCP 或 LangGraph；关闭 MCP Flag 即恢复原 LangGraph 直连领域服务。详见 `docs/e2/rollback-plan.md`。
