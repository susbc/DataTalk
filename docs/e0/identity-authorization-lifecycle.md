# E0 身份、授权、委派与审批边界

## 1. 身份和租户

| 项目 | E0 冻结约束 |
|---|---|
| 用户身份 | 由企业 OIDC／SSO 或受信服务账号认证；`sub` 等已验证声明映射为内部 `user_id`，不能使用请求体自报身份 |
| 租户 | `tenant_id` 从已验证身份或服务端租户绑定获得；不接受客户端任意覆盖 |
| thread | 服务端生成或验证；读、写、枚举、恢复前查询 `workflow_thread` 并验证租户归属 |
| 会话上下文 | `conversation_context.version` 做乐观并发控制；任务创建时钉住版本，恢复时核对，禁止旧任务覆盖新上下文 |
| 凭据 | 访问令牌不进入 TaskEnvelope、Checkpoint、消息、事件或日志；契约 Schema 已用额外字段负例验证 |

RLS 是数据库纵深防御，不能替代服务层授权。应用数据库角色必须 `NOSUPERUSER NOBYPASSRLS`，连接池按事务设置并清理 tenant 上下文。

## 2. 数据库连接与数据权限

- 业务表只保存 `database_connection_id`，不保存数据库明文密码。密钥在未来由受控密钥系统管理，日志和 Agent 输入只能看到不透明引用。
- 连接必须绑定租户、环境、允许的数据库／Schema、数据分类和所有者。跨租户引用同一连接 ID 也必须重新授权。
- 表／列／指标权限由服务端 ABAC／RBAC 与元数据策略共同决定；Router 或 LLM 输出的表名不构成授权。
- MetadataService 的真实库元数据、Neo4j 图谱和 SQLite 缓存必须保留来源、更新时间和完整性；缓存或图谱可见不能扩大真实库权限。
- A2A Agent 只能获得完成任务所需的最小权限，MCP 工具发现与调用都要授权；RemoteAgentRegistry 的 Agent Card 可见性也不等于工具授权。

## 3. 身份委派

1. 主工作流保存用户、租户、原始认证方法和授权审计引用，不透传长期凭据。
2. 委派凭证必须缩小到目标 audience、指定工具／scope、tenant、task／run 和短有效期；下游不能自行扩大权限或替其他租户委派。
3. Metadata Node 调用远程 Metadata QA Agent 时使用该受限委派；远程 Agent 再通过 MCP 访问元数据／Neo4j。Registry 只返回发现信息，不转发凭证或 Artifact。
4. 恢复和重试必须重新检查授权、有效期和撤销状态。旧 Checkpoint 不能作为永久授权凭证。
5. E0 不实现令牌签发或委派服务；上述是 E2／E3 的协议和安全验收约束。

## 4. SQL 执行与审批

数据库安全不能只靠 Prompt。未来所有 UI、内部 Agent、MCP 和 A2A 执行路径必须汇聚到现有 SQL Validator、Correctness、Preflight 和数据库连接／执行逻辑组成的统一受控边界，不另造执行引擎。

- 数据库账号使用只读最小权限；数据库访问层执行 SQL 类型校验、行数／超时／并发和资源限制。
- SQL 执行审批绑定 `tenant_id + task_id + run_id + action_type + request_payload_sha256`。SQL、参数、目标连接、权限或上下文版本变化后必须重新审批。
- 审批人必须是已认证且被授权的主体；决定带 `decided_by/decided_at/expires_at`，pending 到期自动失效。
- 审批消费是单事务条件更新；消费后崩溃由幂等记录和外部回执恢复，不能重复审批或重复执行。
- E0 只交付审批表、约束和恢复模型；真实执行审批、权限撤销和绕过测试属于 E1／E5。

## 5. 保留与清理

会话、消息、任务、Checkpoint、审批、幂等和 Artifact 的配置化生命周期见 `docs/e0/postgresql-design.md` 的“数据生命周期”。特别约束：

- 幂等记录不得早于最大重试、崩溃恢复、A2A 延迟查询和对账窗口清理。
- `unknown` 外部操作会阻塞相关记录清理。
- 审计索引不随会话级联删除；访问令牌和数据库密码不得进入审计 payload。
- Artifact 过期必须同时处理对象存储引用、访问授权和哈希核对，不能只删数据库行。

## 6. E0 已验证与 E1 运行账号阻断门禁

E0 已实际验证身份令牌额外字段被 Schema 拒绝、跨租户数据库读写失败、全局线程碰撞失败、跨租户复合外键失败、重复 pending 审批被拒绝及审批恢复模型不重复消费。其中数据库负例使用临时 `NOLOGIN NOSUPERUSER NOBYPASSRLS` 验证角色，并通过 `SET LOCAL ROLE` 执行；它证明草案 DDL 和 FORCE RLS 在该角色下有效，**不代表 E1 的应用或 Checkpointer 实际连接账号已经通过验收**。

E1 必须交付并实际登录验证以下三类独立角色，不能用 Migration Role 或临时验证角色代替运行角色：

| 角色 | 职责与最小权限 | 明确禁止 |
|---|---|---|
| DDL Migration Role | 仅由迁移工具使用；建表、变更和业务／Checkpointer 初始化；可作为表所有者 | 不得作为应用或 Checkpointer 连接账号，其凭据不得部署到运行服务 |
| Application Runtime Role | 应用正常业务读写；仅授予必要 Schema、表和序列权限 | `NOSUPERUSER NOBYPASSRLS`；不得拥有业务表、执行 DDL 或获取迁移角色权限 |
| Checkpointer Runtime Role | 访问 LangGraph 内部表，并以最小权限读取 `workflow_thread` 完成归属检查 | `NOSUPERUSER NOBYPASSRLS`；不得拥有业务表或框架表、执行 DDL 或获取迁移角色权限 |

E1 关闭前必须用**运行配置中的实际账号和实际连接池**完成以下测试：

1. 在每条实际连接中核对 `current_user`，从 `pg_roles` 留证 `rolsuper=false`、`rolbypassrls=false`；同时核对表所有权和角色成员关系，运行角色不得拥有相关表，也不得能通过 `SET ROLE` 切换到 Migration、超级用户或 BYPASSRLS 角色。
2. 使用 Application Runtime Role 直接登录，分别设置租户 A、B 和无租户上下文，验证同租户读写成功、跨租户 SELECT 返回 0 行、跨租户 UPDATE／DELETE 影响 0 行、无租户默认拒绝；不能只检查 RLS Policy 是否存在。
3. 使用 Checkpointer Runtime Role 通过统一授权适配器验证同租户 get／list／resume 成功，跨租户 get／list／delete／resume 全部拒绝。框架 4 表没有 `tenant_id`，这里必须由 `workflow_thread` 前置授权形成防线，不能宣称框架表自身已被 RLS 隔离。
4. 复用并交错使用连接池，验证事务结束和连接归还后 tenant 设置被清理；运行角色 DDL、越权角色切换和跨租户连接引用必须失败。
5. 保存角色属性、所有权、实际连接身份、正反向 SQL／适配器结果和回归日志作为证据，不保存密码或完整连接串。

任何一项失败都阻断 E1 验收。尚未实施的企业 SSO、密钥系统、MCP／A2A 委派、数据库最小权限配置和真实审批服务不能宣称完成；它们分别保留在后续阶段的验收范围内。
