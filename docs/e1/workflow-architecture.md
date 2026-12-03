# DataTalk E1 LangGraph 工作流架构

日期：2026-12-01  
范围：仅 E1 进程内工作流；不包含 E2～E5。

## 1. 总体调用链

```mermaid
flowchart LR
    Caller[UI / API 调用方] --> Factory[Feature Flag 安全装配]
    Factory -->|默认或未设置| Legacy[DataTalkAgentService]
    Legacy --> LegacyOrchestrator[保留的 Legacy Orchestrator]
    LegacyOrchestrator --> Agents[现有本地 AgentRegistry]

    Factory -->|显式 langgraph + 完整配置| Identity[服务端已验证身份解析器]
    Identity --> LGService[VerifiedIdentityAgentService]
    LGService --> Router[LangGraph Router Node]
    Router -->|条件路由| AgentNode[现有 Agent 适配节点]
    AgentNode -->|剩余子任务，有限循环| AgentNode
    AgentNode --> Response[统一 Response Node]
    Router -->|clarify| Response
    Agents --> AgentNode
    Response --> AgentResponse[AgentResponse / Artifacts]

    LGService --> Saver[AuthorizedPostgresSaver]
    Saver --> Auth[每次操作验证 workflow_thread 归属]
    Auth --> BusinessPG[(PostgreSQL 业务表 + RLS)]
    Saver --> CheckpointPG[(LangGraph Checkpoint 4 表)]
```

默认路径不导入 LangGraph／PostgreSQL Checkpointer 可选依赖。`tenant_id` 只能由服务端身份解析器注入，当前 Streamlit 没有该身份上下文，因此不能通过 Feature Flag 隐式切换。

## 2. 主工作流节点

| 节点 | 实现 | 复用边界 |
|---|---|---|
| Router Node | 调用现有 `RouterAgent.route` | 保留置信度校准、规则兜底和澄清逻辑 |
| 条件路由 | `route_edge` | `clarify／need_clarification` 直接进入统一响应 |
| Agent Node | 调用现有 `AgentRegistry` 中 Agent | SQLGenerator、RAG、Neo4j、Validator、Correctness、Preflight 均未重写 |
| 子任务循环 | 顺序执行，传递上游 Artifacts | 调用次数、请求超时和 LangGraph recursion limit 有限 |
| Response Node | 构造现有 `AgentResponse` | 保持 intent、SQL、Artifacts、错误和上下文协议 |

每次新请求显式初始化新的 `run_id`，并清理上一轮的 response／route／子任务队列，避免同一 `thread_id` 的旧终态短路新请求。Checkpoint State 版本为 `e1.v1`。

## 3. 审批、取消、幂等与恢复工作流

主 Router 工作流之外，E1 提供真实外部副作用可靠性图，用于验证 Interrupt 审批与故障窗口：

```mermaid
flowchart LR
    Start([START]) --> Prepare[prepare：任务、run、幂等预留]
    Prepare -->|无需审批| External[external：查询原回执或有限执行]
    Prepare -->|需要审批| Interrupt{{真实 LangGraph interrupt}}
    Interrupt -->|数据库审批已提交 + Command resume| External
    Prepare -->|取消／拒绝| Respond
    External -->|成功回执| Commit[同事务提交业务终态、幂等和 Artifact]
    External -->|明确 503| Retry{未超过重试预算？}
    Retry -->|是| External
    Retry -->|否| Respond
    External -->|结果未知| Unknown[标记 unknown，仅允许查询原操作]
    Commit --> Respond[统一响应]
    Unknown --> Respond
    Respond --> End([END])
```

恢复优先级：先查询外部原操作回执，再核对请求摘要和结果摘要；`unknown` 不允许盲目重放。Artifact ID 稳定为 `artifact-{task_id}`，重复恢复不得新增或改变 Artifact。

## 4. 数据库角色与职责

| 角色 | 职责 | 禁止事项 |
|---|---|---|
| `datatalk_e1_migration` | 执行 E0 DDL、E1 additive migration、Checkpointer setup | 不作为应用运行账号 |
| `datatalk_e1_app` | 会话、任务、审批、幂等、Artifact DML | 无 DDL、无超级用户、无 BYPASSRLS |
| `datatalk_e1_checkpoint` | Checkpoint get／put／put_writes／list／delete 及线程归属查询 | 无 setup／DDL，不能读取业务任务表 |

三个角色均在真实 PostgreSQL 中设置为 `NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT`。

## 5. 测试专用外部服务边界

`external_operation_service.py` 是通用 HTTP 幂等副作用服务，仅用于 E1 故障窗口测试。它不是 A2A Server、MCP Server 或 SQL 执行服务。FW-03 的断连验证不能视为 E3 A2A 验收，真实 SQL 执行服务故障仍属于 E5。

## 6. 未实施项

未创建 MCP Server、A2A Server、Kafka、Outbox、Inbox；未删除 Legacy Orchestrator；未修改生产 `requirements.txt`；未进入 E2。
