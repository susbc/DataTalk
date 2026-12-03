# E3 Metadata QA Agent 服务化架构与契约

日期：2026-12-02

## 1. 范围

本阶段只将 Metadata QA Agent 服务化。SQL Generation、SQL Optimization、Dialect Conversion 仍保留原部署形态；未建设 Kafka、Outbox、Inbox，也未新增自主执行 Agent。

协议版本：

- `a2a-sdk[http-server,postgresql] 1.4.0`，A2A Protocol 1.0，JSON-RPC＋SSE。
- MCP 1.26.0，支持 Stdio 与持续运行的 Streamable HTTP。
- 生产 `requirements.txt` 未修改；候选依赖见 `docs/e3/e3-candidate-requirements.txt` 和完整安装锁。

## 2. 真实调用链

```text
Client
  │
  ▼
LangGraph Metadata Node
  │  复用 RemoteMetadataQAAgent 适配器
  ▼
A2A Client ────────► RemoteAgentRegistry
  │                    仅查询 Agent Card／Endpoint／版本／能力
  │                    不转发业务请求
  │ JSON-RPC + SSE + 受限 OIDC Bearer Token
  ▼
独立 Metadata QA A2A Server
  │  复用现有 MetadataQAAgent.execute
  ▼
MCPMetadataService
  │
  ▼
MCP Client ────────► 独立 MCP Server
                      │  重新验签、用户／服务双身份、Scope 与资源授权
                      ▼
                    现有 MetadataService
                      │
                      ├──── 真实 Neo4j
                      └──── 其他已配置元数据源
```

`Metadata Node` 是 LangGraph 内部节点，`Metadata QA A2A Server` 是独立远程服务；二者不是两套并行领域实现。本地 Metadata Agent 只在显式开启 `DATATALK_A2A_LOCAL_FALLBACK=true` 时作为回退，响应带审计标记。

## 3. Agent Card 与 Skills

公开 Card：`GET /.well-known/agent-card.json`。Card 不是授权凭证，所有 `/rpc` 请求必须独立认证。

| Skill | 能力 | 边界 |
|---|---|---|
| `metadata.schema` | 数据库、表、字段、字段搜索 | 只读；保留来源、更新时间与完整性 |
| `metadata.graph` | 表关系、血缘、图谱统计 | 只读；Neo4j 子集不冒充真实数据库全量 |

Card 声明 `metadata_qa_agent`、版本 `1.0.0`、JSONRPC、Protocol 1.0.0、流式能力和 OIDC Discovery 地址。Registry 会核对名称、版本、Skills、流式能力与 JSONRPC 接口；非本机 Endpoint 强制 HTTPS。

## 4. Message、Task 与 Artifact 契约

### 4.1 请求

- 请求只含一个 DataPart：`{"agent_input": ...}`。
- `Message.message_id`、`Message.context_id` 与 AgentInput 对应字段一致。
- 禁止在消息体携带租户、Bearer Token、DSN、密码等身份或凭据字段。
- Metadata 包含契约版本、请求 SHA-256 和幂等键。
- 客户端幂等键由会话与消息稳定派生；服务端真实 Task ID 由已验证租户与操作键经 SHA-256 派生，客户端不能指定其他租户 Task。

### 4.2 任务与幂等

- `datatalk_a2a_operations` 以 `(tenant_id, operation_id)` 原子认领操作，并保存真实 Task ID、请求摘要和 Run。
- 正式 SDK `DatabaseTaskStore` 持久化 Task、状态、Message 和 Artifact。
- 重复提交返回原 Task 和原 Artifact；请求摘要或 Run 变化拒绝。
- 活跃任务重复提交只返回快照；进程重启后的非终态任务由相同请求接管。
- Task 查询、取消、列表恢复均校验租户归属及 Task／Run 委派约束；恢复列表不能枚举其他操作。

### 4.3 响应 Artifact

- 唯一 Artifact 名称：`datatalk.agent-response`。
- Schema：`datatalk.agent-response.v1`；契约版本：`1.0.0`。
- DataPart 包含完整 AgentResponse、Schema 和 SHA-256；Artifact Metadata 同步携带摘要与版本。
- 客户端核对 Task ID、终态、唯一 Artifact、Schema、单个 DataPart 和摘要。
- 数字先按 Protobuf JSON 的实际 double 语义规范化，再计算 SHA-256，避免真实浮点更新时间经过 Protobuf 往返后产生文本精度差。此规范化不跳过或放宽篡改校验。
- 取消且无 Artifact 时返回明确 `A2A_TASK_CANCELED`；其他缺 Artifact、摘要不一致和未知 Schema 均失败关闭。

## 5. 身份与令牌边界

- A2A 与 MCP 服务端分别验证 RS256／ES256 签名、Issuer、Audience、有效期和必需声明。
- `sub` 表示用户，`act.sub` 表示调用服务，二者不合并。
- Scope、Tenant、Task、Run、JTI、数据库／表／数据源范围和全局图谱统计权限均受约束。
- 同一 JTI＋同一 Task／Run 允许断连恢复；跨 Task／Run 重放拒绝。
- 令牌仅通过当前请求 ContextVar 传递；同步 MCP Client 将调用方上下文绑定到每次 Task，不把用户令牌保存到共享 Client 字段。
- 令牌不进入 Message、Task、Checkpoint、Artifact 或工具 JSON 参数。

本地测试 OIDC 使用真实 RSA 签名，但不是企业 IdP。撤销／重放 Store 是进程内实现，不是多副本共享生产撤销系统。

## 6. Feature Flag 与默认流量

| 配置 | 默认 | 说明 |
|---|---|---|
| `DATATALK_WORKFLOW_ENGINE` | `legacy` | 生产默认仍为 Legacy |
| `DATATALK_A2A_ENABLED` | `false` | 仅在 LangGraph 下显式启用远程 Metadata QA |
| `DATATALK_A2A_LOCAL_FALLBACK` | `false` | 禁止静默本地回退 |
| `DATATALK_MCP_ENABLED` | `false` | 不得与 A2A 同时启用同一 Metadata Node |
| `DATATALK_A2A_METADATA_URL` | 空 | A2A 启用时必填 |
| `DATATALK_A2A_TIMEOUT_SECONDS` | `10` | 限定 0.1～60 秒 |

A2A 显式启用还必须提供服务端身份解析器和受限委派令牌工厂。当前 Streamlit 不提供默认租户身份，不能绕过该安全要求。

## 7. 独立服务配置

- `scripts/e3/mcp_server.py`：持续 Streamable HTTP MCP Server，复用真实 ApplicationContext。
- `scripts/e3/metadata_agent_server.py`：独立 Metadata QA A2A Server。
- `DATATALK_OIDC_ISSUER`、`DATATALK_OIDC_AUDIENCE`：两个服务均必须配置。
- `DATATALK_A2A_MCP_URL`：A2A Server 的 MCP Endpoint。
- `DATATALK_A2A_POSTGRESQL_DSN`、`DATATALK_A2A_POSTGRESQL_SCHEMA`：Task 与幂等映射持久化。

非本机 A2A 服务未配置 PostgreSQL 时拒绝以内存 TaskStore 启动。凭据只从服务端环境读取，不进入代码、工具参数或报告。
