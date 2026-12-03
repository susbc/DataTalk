# E0 PostgreSQL 逻辑 ER、职责与迁移设计

## 1. 范围与事实边界

本文是业务控制面核心 Schema 草案，不是已执行的生产迁移。`docs/e0/postgresql-core-ddl.sql` 在本机 PostgreSQL 17.10 空 Schema 中实际执行并完成约束验证，最后回滚；现有 SQLite 和业务运行路径未切换。

LangGraph Checkpointer 的内部表由所选组件创建和迁移，不在本 DDL 中重定义。E0 对实际安装组件的核对记录见 `docs/e0/checkpoint-postgres-schema-inventory.json`；内部表只承担图执行与恢复，不能直接当作业务任务表查询或修改。

## 2. 完整逻辑 ER 图

```mermaid
erDiagram
    CONVERSATION ||--o| CONVERSATION_CONTEXT : has
    CONVERSATION ||--o{ CONVERSATION_MESSAGE : contains
    CONVERSATION ||--o{ WORKFLOW_THREAD : owns
    CONVERSATION ||--o{ BUSINESS_TASK : receives
    WORKFLOW_THREAD ||--o{ BUSINESS_TASK : groups
    WORKFLOW_THREAD ||--o{ TASK_RUN : resumes
    BUSINESS_TASK ||--o{ TASK_RUN : attempts
    BUSINESS_TASK ||--o{ TASK_APPROVAL : requires
    TASK_RUN ||--o{ TASK_APPROVAL : scopes
    BUSINESS_TASK ||--o{ IDEMPOTENCY_RECORD : protects
    BUSINESS_TASK ||--o{ ARTIFACT_REF : produces
    TASK_RUN o|--o{ ARTIFACT_REF : emits

    CONVERSATION {
        text conversation_id PK
        text tenant_id
        text title
        text database_connection_id
        text summary
        jsonb facts
        bigint message_count
        bigint row_version
        timestamptz created_at
        timestamptz updated_at
        timestamptz archived_at
    }
    CONVERSATION_CONTEXT {
        text conversation_id PK,FK
        text tenant_id
        bigint version
        jsonb state
        timestamptz created_at
        timestamptz updated_at
    }
    CONVERSATION_MESSAGE {
        text message_id PK
        text tenant_id
        text conversation_id FK
        bigint sequence_no
        text role
        text content
        text sql_text
        text status
        jsonb error
        text thinking
        bigint row_count
        bigint duration_ms
        smallint feedback
        jsonb metadata
        timestamptz created_at
    }
    WORKFLOW_THREAD {
        text thread_id PK
        text tenant_id
        text conversation_id FK
        timestamptz created_at
        timestamptz updated_at
        timestamptz archived_at
    }
    BUSINESS_TASK {
        text task_id PK
        text tenant_id
        text conversation_id FK
        text thread_id FK
        text request_id
        text task_type
        text intent
        text status
        text idempotency_key
        jsonb input_payload
        bigint row_version
        timestamptz deadline_at
        timestamptz started_at
        timestamptz finished_at
        timestamptz created_at
        timestamptz updated_at
    }
    TASK_RUN {
        text run_id PK
        text tenant_id
        text task_id FK
        text thread_id FK
        integer attempt_no
        text status
        text checkpoint_namespace
        text latest_checkpoint_id
        timestamptz started_at
        timestamptz finished_at
        timestamptz created_at
        timestamptz updated_at
    }
    TASK_APPROVAL {
        text approval_id PK
        text tenant_id
        text task_id FK
        text run_id FK
        text action_type
        text status
        text requested_by
        text decided_by
        text request_payload_sha256
        text decision_reason
        timestamptz requested_at
        timestamptz expires_at
        timestamptz decided_at
    }
    IDEMPOTENCY_RECORD {
        text tenant_id PK,FK
        text operation PK
        text idempotency_key PK
        text task_id FK
        text request_payload_sha256
        text state
        text external_operation_id
        text response_artifact_id
        text result_sha256
        timestamptz lease_expires_at
        timestamptz expires_at
        timestamptz created_at
        timestamptz updated_at
    }
    ARTIFACT_REF {
        text artifact_id PK
        text tenant_id
        text task_id FK
        text run_id FK
        text artifact_type
        text uri
        text sha256
        bigint size_bytes
        text content_type
        text schema_version
        jsonb metadata
        timestamptz created_at
        timestamptz expires_at
    }
    AUDIT_EVENT_INDEX {
        text event_id PK
        text tenant_id
        text event_type
        text aggregate_type
        text aggregate_id
        bigint aggregate_version
        text actor_id
        text trace_id
        timestamptz occurred_at
        text payload_sha256
        jsonb metadata
        timestamptz created_at
    }
    REMOTE_AGENT_REGISTRY {
        text tenant_id PK
        text agent_id PK
        text agent_version PK
        text endpoint
        text agent_card_url
        text agent_card_sha256
        jsonb capabilities
        text status
        timestamptz registered_at
        timestamptz updated_at
    }
```

`AUDIT_EVENT_INDEX` 保存可检索的审计索引和摘要，不强制外键约束被审计对象，避免归档任务后审计索引也被级联删除。`REMOTE_AGENT_REGISTRY` 是 E3 的控制面发现表，与运行时 A2A 业务数据传输解耦。

## 3. 引入阶段与表职责

| 实体 | 目标阶段 | 权威职责 | 明确不保存 |
|---|---|---|---|
| conversation | E1 PostgreSQL 切换 | 会话实体、标题、数据库连接引用、汇总与事实 | 图节点、pending writes、访问令牌、数据库明文凭据 |
| conversation_context | E1 | ContextManager 的会话实体状态与乐观版本 | LangGraph channel values、节点执行位置 |
| conversation_message | E1 | 用户／助手消息及 SQL、反馈、展示元数据 | 大结果正文、完整图 State |
| workflow_thread | E1 | 全局 thread ID 与租户／会话归属，是 Checkpoint 授权前置条件 | 业务任务状态、审批、外部回执 |
| business_task | E1 | 面向业务的任务生命周期、意图、输入和版本 | 图内部序列化值、节点 pending writes |
| task_run | E1 | 每次运行／重试及 thread、namespace、Checkpoint ID 关联 | 第二份业务任务状态；run 状态仅描述该次运行 |
| task_approval | E1 | 审批请求、决定、请求哈希、有效期和消费关联 | 可重复执行凭证、客户端伪造身份 |
| idempotency_record | E1 | 副作用预留、外部操作 ID、回执摘要和保留期限 | 以租约到期推断操作失败 |
| artifact_ref | E1 | Artifact 的受控 URI、哈希、大小、Schema 与生命周期 | 默认把大正文放进 Checkpoint 或事件 |
| audit_event_index | E1 基础索引 | 同步审计检索、Trace 和 payload 摘要 | E4 Outbox、事件投递状态或 Kafka offset |
| remote_agent_registry | E3 | Agent Card／Endpoint／能力／版本发现 | 本地 Python Agent 实例、A2A 请求转发 |

E4 若启用异步事件，再单独评审 Outbox／Inbox、Relay、DLQ 和 Kafka offset 设计。E0／E1 核心 DDL 不创建这些表。

## 4. Checkpoint 与业务表字段级职责矩阵

| 数据 | 唯一权威来源 | Checkpoint 中允许的内容 | 业务表中的关联／投影 | 更新方向 |
|---|---|---|---|---|
| 当前图节点、channel values、版本、pending writes、interrupt | LangGraph 内部 Schema | 框架按自身格式完整管理 | 不复制；业务表只保存 `thread_id + checkpoint_namespace + latest_checkpoint_id` | Checkpointer → 恢复入口 |
| 会话标题、汇总、事实、数据库连接引用 | `conversation` | 仅允许执行所需快照或引用 | 完整业务字段 | Conversation service → 图输入快照 |
| 多轮会话实体上下文及 `version` | `conversation_context` | 可保存本次运行钉住的 `context_version` 和必要快照 | 完整 ContextManager 状态 | ContextManager → 图；冲突时 fail-closed |
| 消息正文和反馈 | `conversation_message` | 只保留构造当前节点所需的消息引用／快照 | 完整消息 | Message service → 图输入 |
| 业务任务状态、意图、deadline、业务版本 | `business_task` | 只保存 `task_id` 和最近已核对的 `row_version`，用于对账 | 完整业务状态 | Task service → 图进度对账 |
| 单次 run 执行状态 | `task_run` | 保存 `run_id` 作为关联 | run 自身状态和 Checkpoint 指针；不与 task 状态混用 | Run service ↔ 图适配器 |
| 审批请求、决定和消费 | `task_approval` | 保存 `approval_id`、interrupt 所需引用 | 完整审批事实 | Approval service → 恢复判断 |
| 外部操作回执与幂等状态 | `idempotency_record` + 外部系统回执 | 只保存幂等键／操作 ID 引用 | 回执、结果哈希和保留期 | Execution boundary → 业务事务 → 图对账 |
| Artifact 内容 | 受控 Artifact 存储 | 只保存 Artifact ID／引用 | `artifact_ref` 保存元数据和哈希 | Artifact store → artifact_ref → 图 |
| 远程 Agent 能力和 Endpoint | `remote_agent_registry`／已验证 Agent Card | 保存本次使用的 Agent ID／版本引用 | Registry 控制面记录 | Registry → 调用前发现 |
| 审计检索 | `audit_event_index`（E4 后原始事件可由事件存储保留） | 仅 trace／event ID | 索引和摘要，不存第二份图 State | 审计写入方 → 查询 |

禁止把 `business_task.status` 作为图 channel 的第二权威副本，也禁止直接更新框架内部表来“修复”业务状态。确需图内缓存时，它只是一次运行的快照，必须带业务版本并在恢复时核对。

## 5. 多租户与 Checkpoint 隔离

1. `thread_id` 在 `workflow_thread` 中是全局主键，跨租户使用相同 ID 会冲突，不能靠 `(tenant_id, thread_id)` 复合主键掩盖碰撞。
2. `tenant_id` 从 OIDC／服务账号等已验证身份上下文获得；服务端生成或验证 `thread_id`，不能信任请求体自报租户。
3. 每次 Checkpoint get／put／list／delete／恢复前，统一适配器先查询 `workflow_thread` 并验证 tenant、conversation 和权限。LangGraph 内部表不能被假定含有 `tenant_id`，授权由该前置边界负责。
4. 所有业务表启用并 FORCE RLS。E1 必须分离 DDL Migration Role、Application Runtime Role 和 Checkpointer Runtime Role；后两者必须是 `NOSUPERUSER NOBYPASSRLS`、不得拥有相关表，并须用实际运行连接执行跨租户负例。连接池每次借出时在事务内设置 `datatalk.tenant_id`，归还时重置，禁止跨请求遗留设置。角色属性、所有权和实际运行账号验证门禁见 `docs/e0/identity-authorization-lifecycle.md` 第 6 节。
5. 子表使用 `(tenant_id, ...)` 复合外键和查询索引，阻止合法全局 ID 被错误拼接到另一租户。Artifact URI 还必须校验租户命名空间和服务端授权。
6. 撤权后恢复必须重新授权，不能因为旧 Checkpoint 已存在就放行。列表和枚举也走同一授权边界，避免只保护单条读取。

## 6. 数据生命周期

具体天数由业务合规配置和最大恢复窗口计算，E0 不虚构固定生产保留天数。清理任务必须可审计、分批执行，并先处理无活动引用的数据。

| 数据 | 创建／更新 | 归档与过期 | 清理前置条件 | 恢复 |
|---|---|---|---|---|
| 会话／消息／上下文 | 会话创建时建立；消息追加；上下文版本条件更新 | 用户归档或达到 `conversation_retention`；归档不直接删除 | 无活动 task／run；审批和审计保留要求已满足；Artifact 引用先处理 | 备份恢复或归档读取；恢复后重验租户和上下文版本 |
| 业务任务／run | 请求接收即创建；状态单调迁移并递增版本 | 终态后进入 `task_retention` | 关联审批、幂等和 Artifact 已按策略处理；仍需审计则只脱敏／归档 | 从归档重建业务视图，不反推旧图节点 |
| Checkpoint | 每次图进度提交由 Checkpointer 管理 | 达到 `checkpoint_retention` 且业务已终态 | 没有待恢复 interrupt、unknown 外部操作或活动 run；不早于业务恢复窗口 | 只能由相同组件兼容版本读取；过期后从业务状态新建受控运行，不伪造旧 Checkpoint |
| 审批 | 执行前创建；决定带身份、时间和请求哈希 | pending 到期即 expired；终态按 `approval_retention` | 任务终态且不再允许恢复执行；审计保留已满足 | 从审批记录恢复到 interrupt，但过期／哈希变化必须重新审批 |
| 幂等记录 | 外部操作前预留；回执后更新 | `expires_at >= 最大重试窗口 + 崩溃恢复窗口 + A2A 延迟查询窗口 + 对账宽限期` | 非 unknown；任务已终态；超过所有可能重试与对账窗口；外部幂等约束仍满足 | 窗口内从记录恢复原结果；清理后不得再自动重放旧任务 |
| Artifact 引用 | 结果写入受控存储后登记哈希和大小 | 按 `artifact_retention` 或用户策略过期 | 无活动引用；对象存储版本／删除已完成；法定保留已检查 | 从对象存储版本或备份恢复并重新校验 SHA-256；元数据丢失不能猜内容 |
| 审计索引 | 业务事务内写关键审计索引 | 按 `audit_retention` 脱敏／归档 | 不级联随会话删除；满足安全合规要求 | 从审计归档按 event ID、Trace 和聚合版本核对 |

任何处于 `unknown` 的外部副作用都会阻塞相关幂等、Checkpoint、审批和 Artifact 的自动清理。

## 7. SQLite 实际盘点与映射

只读盘点得到 17 张表，机器可读 DDL 和行数见 `logs/e0/sqlite-schema-inventory.json`。`schema.sql` 只描述其中一部分历史／元数据表，因此迁移以实际 SQLite `sqlite_master` 为准。

| SQLite 表 | 实测行数 | PostgreSQL 目标／处置 |
|---|---:|---|
| conversations | 5 | `conversation`；保留原 `id` |
| chat_messages | 6 | `conversation_message`；保留原整数 ID 的字符串形式并另存序列号 |
| conversation_contexts | 0 | `conversation_context`；保留 `version`，state 解析为 JSONB |
| sql_generation_history | 53 | 不直接塞入 Checkpoint；迁移为历史 SQL Artifact／历史检索数据，关联原 session／conversation，保留原 ID 和来源 |
| user_feedback | 0 | 关联已迁移历史记录的反馈存储；先验证 history ID 映射 |
| table_schema、column_schema、knowledge_metadata、retrieval_terms | 均为 0 | 元数据／检索领域数据，由现有 MetadataService／RAG 迁移或重建；不进入业务任务／Checkpoint 表 |
| account_freeze_log、daily_account_check、fee_rate_config、risk_blacklist、transaction_record、user_account | 分别为 0、0、0、3、8、6 | 业务样例／目标库数据，不属于平台控制面；原库备份保留，按目标库迁移项目单独处理 |
| prediction_results、users | 1、12 | 分析样例数据，不进入平台控制面；保留来源和字段语义 |

### 字段转换要点

- `conversations.id → conversation.conversation_id`，`database_id → database_connection_id`，`summary/facts/message_count` 同义映射；REAL Unix 秒使用 `to_timestamp()` 转为 TIMESTAMPTZ。
- `chat_messages.id → message_id` 的字符串保留映射，`conversation_id/role/content/sql/status/error/thinking/row_count/duration_ms/feedback/meta/created_at` 对应迁移；`sequence_no` 按会话内 `created_at, id` 稳定编号。
- SQLite `meta`、facts 和 context state 先验证 JSON；非法 JSON 进入隔离错误表，不得静默改成空对象。错误文本转为结构化 error 时保留原文。
- `tenant_id` 必须从经过核验的所有权映射回填。生产迁移禁止统一猜成 `default`；无所有者的数据进入隔离区等待确认。
- 新建服务端 `thread_id`、`task_id`、`run_id` 映射表；旧会话 ID 保留，但旧上下文版本不能冒充 LangGraph Checkpoint ID。

## 8. 迁移、校验、双读和回滚

1. **冻结与备份**：停止 SQLite 写入或记录一致性位点，复制原文件并做 SHA-256；以 SQLite `PRAGMA integrity_check` 和外键检查确认源可用。
2. **空库预演**：在独立 PostgreSQL Schema 执行版本化 DDL／迁移，应用非特权角色和 RLS；先跑小样本和负例，不连接生产写路径。
3. **迁移顺序**：所有权／租户映射 → conversations → contexts → messages → 历史 SQL／反馈 → 元数据与检索数据 → thread 归属映射。业务样例数据不与控制面迁移混跑。
4. **ID 与内容校验**：逐表比较源／目标行数、原 ID 唯一性、NULL 和默认值、时间范围、JSON 有效性；对规范化 JSON 和关键文本计算内容摘要。全部 17 表都给出“迁移、重建、仅保留或隔离”的明确处置。
5. **关联校验**：会话／消息／上下文一一归属；历史 SQL 与反馈引用可解析；所有目标行有已验证 tenant；thread 全局唯一；无跨租户复合外键。
6. **双读**：先 SQLite 写、PostgreSQL 影子读并比对；稳定后切 PostgreSQL 写并保留 SQLite 只读对照。双读失败时 fail-closed 或回退，不自动覆盖不一致数据。
7. **切换门禁**：现有 SQLGenerator、RAG、Neo4j、Validator、Correctness、Preflight 的领域行为做对照回归；迁移脚本不得重实现这些能力。
8. **回滚**：在切写前直接恢复 SQLite 只读备份；切写后通过增量审计／变更日志反向补齐 SQLite，再切换连接。不得用旧备份覆盖切换后的新写入。

E0 未执行真实 SQLite→PostgreSQL 数据迁移，只完成实测盘点、映射和可执行核心 DDL；迁移器和双读适配属于 E1。

## 9. DDL 实库验证

```bash
.venv/bin/python scripts/e0/validate_postgresql_ddl.py
```

实际结果：11 张核心业务表全部创建，15 项检查通过、0 项失败，事务回滚后无 Schema 残留。覆盖关键索引、外键、RLS／FORCE RLS、跨租户读写拒绝、全局线程 ID 冲突、跨租户外键、重复 pending 审批、审批字段一致性及幂等成功记录必须有外部操作 ID。

详见 `docs/e0/postgresql-ddl-validation-results.json` 和 `logs/e0/postgresql-ddl-validation.log`。这只是草案验证，不代表生产数据库已经迁移。
