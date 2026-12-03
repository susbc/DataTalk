# DataTalk E5 生产治理实施前工程规划

日期：2026-12-02  
依据：V2.0 冻结改造方案、`docs/e4/production-gates.md`、E0～E3 实际交付物、`E4.1-2026-12-02` 冻结基线。  
状态：**最终规划已通过评审。DataTalk V2.0 架构设计阶段于 2026-12-03 正式结束，冻结基线转入 E5.0 实施。PG-03 待目标环境验收。**

## 1. 规划结论

E5 按 **E5.0 生产前置与真实目标库 → E5.1 企业身份、Audience 隔离与共享安全状态 → E5.2 统一受控 SQL 执行 → E5.3 多实例与并发恢复 → E5.4 性能、灰度与运营** 的默认顺序实施。

E5.0 的基础设施、IdP、测试数据和运维准备可以并行，但业务验收和生产流量切换不得跳过依赖。E4.1 新增的共享 SnapshotStore、投影 Lease／Fencing、多副本投影和指标聚合分别落入 E5.3、E5.4，不能只完成原六项 PG 门禁就宣称全部生产治理完成。

全阶段继续遵守：

- 不进入 E4.2、E4.3，不引入 Kafka、Outbox、Inbox、Topic、DLQ 或 Worker。
- 不拆分 SQL Generation、SQL Optimization、Dialect Conversion，不新增自主 Query Execution Agent。
- 不重写 MetadataService、Neo4j Repository、GraphBuilder、SQLGenerator、RAG、Validator、Correctness、Preflight 或数据库驱动。
- 不改变 E1～E3 已验收的 LangGraph、MCP、A2A 业务契约；必要的安全扩展必须版本化并做兼容测试。
- 默认生产路径保持 Legacy，所有新路径显式开启且可独立回退；禁止静默降级到测试令牌、内存共享状态或本地 Agent。

## 2. 现有工程事实与差距

以下结论来自本轮源码和交付文档核对，而不是仅根据架构图推测。

| 领域 | 当前真实实现 | E5 必须解决的差距 |
| --- | --- | --- |
| 工作流与流量 | `core/workflow/factory.py` 默认 `legacy`；LangGraph 需要独立 App／Checkpoint DSN 和服务端身份解析器；MCP／A2A 默认关闭 | 企业身份、运行配置、灰度核对与回滚尚未生产化 |
| Checkpoint | `core/workflow/postgres.py` 在每次 get／put／list／delete／resume 前验证 `workflow_thread`；框架内部 4 表由组件管理 | 不得给框架表伪造 tenant 列；升级和部署迁移仍需核对组件版本 |
| 元数据 | `core/metadata/service.py` 区分 LiveDB、Neo4j、SQLite；命名连接由 `live_config_provider` 解析 | E3 未证明目标业务 PostgreSQL 全链路；生产 data_source、连接身份和权限映射需固定 |
| 目标库基础 | 既有 Neon 报告已验证合成业务表、索引、JOIN、方言和并发查询 | 这些是合成数据及指定查询结果，不等于企业目标库、真实运行角色或 LangGraph→A2A→MCP 生产链路验收 |
| LiveDB 执行 | `core/live_db/manager.py` 缓存 SQLAlchemy Engine，`execute()` 逐次连接并限制返回行数 | 目标库超时、取消、连接资源、租户授权及运行账号最小权限要形成统一服务端策略 |
| SQL 执行 | `core/sql/generator.py::execute_sql` 复用 Correctness、Validator、Scope、Limit、SQLite／LiveDB 和历史治理；UI 在 `app/pages/chat.py` 直接调用 | 执行逻辑与生成器耦合，尚无统一服务／Execution MCP；不能另写平行执行引擎 |
| 执行预检 | `core/sql/preflight.py` 当前为 MySQL EXPLAIN 实现；Correctness 在执行授权时重取语义快照并执行 Preflight | PostgreSQL 目标适配必须复用同一 Preflight 接口和 Correctness Gate，不能绕过语义版本／内容摘要 |
| MCP | `core/mcp_tools/registry.py` 固定 14 个只读工具，无 Execution／Explain MCP；E3 提供持续 Streamable HTTP | 执行工具需独立权限、Schema、超时、资源限制和审计；生产不能依赖 E2 测试令牌 |
| A2A 身份 | `core/a2a_agents/security.py` 已有真实 JWT 签名、Issuer／Audience、Scope、Task／Run 和受限委派校验 | 当前只接本地测试提供器；`RevocationStore` 为进程内字典；JWKS 每次读取且无生产轮换／缓存验收 |
| A2A 任务 | `operations.py` 有 PostgreSQL 唯一操作映射和正式 SDK `DatabaseTaskStore`；server 用进程内 running／pending 集合判断活跃 | 唯一映射不是执行租约；旧副本可在接管后继续写；运行时 `create_table` 也需收敛到 Migration Role |
| 元数据快照 | E4.1 已有 generation 原子发号、SQLite active CAS、Neo4j marker generation 校验和对账恢复 | SQLite 不支持共享多实例；跨进程投影调度和 fencing 未完成 |
| 指标与 Trace | E4.1 有低基数进程内 Prometheus 文本；E2 有可选 OTel MCP span | 没有外部持久化、多副本聚合、生产告警和完整端到端 Trace 验收 |

## 3. 目标模块边界

### 3.1 控制面与数据面

```text
企业 IdP / Secret Manager / 部署平台 / PostgreSQL 控制面
                         │ 版本化配置、Secret 版本、身份、密钥与迁移
                         ▼
UI / API ──► 已验证身份上下文 ──► LangGraph
                                  │
                                  ├─ 内部 SQL Generation／Optimization／Dialect 节点
                                  ├─ Metadata Node
                                  │   └─ A2A（aud=Metadata QA Agent）─► Metadata QA Agent
                                  │       ├─ 通过受控 Token Exchange 取得独立短期 MCP Token
                                  │       └─ MCP（aud=MCP Server）─► MCP Server
                                  │           └─ MetadataService／LiveDB
                                  │
                                  └─ 确定性 Execution Node ─► 统一受控执行应用服务
                                                                │
                                                                ├─ 服务端 RBAC／ABAC ∩ 请求范围
                                                                ├─ Correctness／Validator／Preflight／AST Scope
                                                                ├─ 审批／幂等／审计／Artifact／配置／Secret／策略版本
                                                                ├─ View 底层权限／固定 search_path／函数白名单
                                                                ├─ 无写权限运行角色／事务只读／独立资源限制与真实取消
                                                                └─ 现有 SQLite／LiveDB 连接与执行（凭据轮换 drain）

企业 IdP ─► 已验证通知／Introspection／受控同步 ─► PostgreSQL 主库提交本地撤销
Token Exchange／MCP Tool 授权 ─► PostgreSQL 主库（自身 JTI、完整上游链及撤销同步状态）
受管 Snapshot 写入口 ─► Projection Coordination ─► Neo4j Marker 排他锁＋独立候选 revision
候选 revision 完整性回执 ─► PostgreSQL Active CAS（旧 Active／Lease／Fencing）─► 权威 Active
MetadataService／MCP／A2A／SQL Agent 的受管图读取
   └─ Projection Visibility Gate ─► PostgreSQL Active 选定 generation＋revision ─► Neo4j 读取对应版本
RemoteAgentRegistry 只提供发现，不转发 A2A 请求；Neo4j 只保存图谱投影，不保存工作流权威状态。
A2A Token 与 MCP Token 分资源服务器签发和验证，禁止原样透传；MCP 每次 Tool 调用独立绑定请求摘要与 Trace。
Neo4j 受管 Snapshot 子图的所有写入口必须经过 Projection Coordination，非受管区域与受管区域使用独立权限边界。
```

### 3.2 复用与建议新增模块

下表中的新增名称是**规划中的逻辑模块，当前尚未创建**。

| 建议模块 | 职责 | 必须复用／不得承担 |
| --- | --- | --- |
| `core/execution/` | 执行请求契约、授权上下文、应用服务、结果与错误适配 | 组合 `SQLGenerator.execute_sql` 及其现有领域依赖；不实现第二套 AST、驱动或结果状态机 |
| `services/query_execution/` | 需要独立部署时的协议、健康、安全和运维适配 | 只做薄适配；不成为自主 Agent，不复制业务校验 |
| `core/mcp_tools/execution*` | 版本化 Execution MCP 工具与最小权限 Scope | 调用同一执行应用服务；不接收 DSN、密码或任意连接串 |
| `core/a2a_agents/security_store*` | PostgreSQL 共享撤销、IdP 同步状态、JTI 原子绑定与逐次完整委派链校验 | 保留 OIDCVerifier 的 Claim／Scope／委派语义。权威状态不可确认时拒绝 |
| `core/a2a_agents/delegation*` | A2A／MCP 精确 Audience、受控 Token Exchange、委派链与 Scope 收缩 | 复用 OIDCVerifier 和共享撤销状态。上游撤销同时阻止新委派和已有后代调用 |
| `core/a2a_agents/lease*` | 数据库时间租约、心跳、单调 fencing、受保护写入 | 保留 operation 幂等映射、Task／Run 和 Artifact 契约；不以租约代替幂等 |
| `core/metadata/postgres_snapshot_store*` | 与 E4.1 SnapshotStore 等价的共享 PostgreSQL 实现，原子分配 `projection_revision` 并提供权威 Active Snapshot | 保持 snapshot 内容身份、generation、状态机、审计和 recovery 语义 |
| `core/graph_builder/projection_coordination*` | 所有受管子图写入口的统一适配、按需投影租约、fencing、revision 分配与跨库回执核对 | 复用 E4.1 GraphBuilder 投影；不新增常驻 Worker，不保留绕过 Fencing 的受管写凭据 |
| `core/observability/otel*` | OTel 导出、Trace 传播、资源属性和安全采样 | 保留 E4.1 指标名及低基数白名单；聚合由监控后端完成 |
| `migrations/e5/` | 版本化、可审计的 expand／migrate／contract 迁移 | 仅 Migration Role 执行；不手改 Checkpointer 内部表，不重复 SDK 状态 |

E5.2 先落地进程内执行应用服务并迁移 UI，再按实际远程调用需求开放服务／MCP 适配器。内部函数不必为了“统一”强制网络化，但必须调用同一应用服务。

## 4. 外部依赖与责任输入

| 依赖 | E5.0 开始前必须确认的输入 | 缺失时处理 |
| --- | --- | --- |
| 企业 IdP | 测试租户、Issuer、Audience、客户端、JWKS 轮换、允许的撤销同步方式、企业 IdP SLA 和安全责任人批准的最大同步延迟、身份／租户映射责任人 | 可继续目标库直连准备，不得验收 PG-01／PG-02 |
| 目标 PostgreSQL | 脱敏环境标识、network／TLS、Migration Role 与只读 Runtime Role、测试 Schema 和数据授权 | 不使用所有者或超级用户替代验收；PG-03 阻断 |
| 控制面 PostgreSQL | 独立数据库／Schema、PITR／备份、连接池预算、迁移窗口、App／Checkpoint／A2A／Security 角色 | 不启动共享状态和多副本验收 |
| Neo4j | 目标服务端 5.26.34 LTS，核对实际部署制品、Edition、隔离测试环境、备份、容量和恢复责任人 | 缺少目标版本的真实事务与故障证据时阻断 E4.1-HA |
| 部署平台 | 至少两个独立 A2A 副本、负载均衡、SSE、SIGKILL／滚动重启能力、TLS 与 Secret 注入 | 不用线程或单进程模拟 PG-05 |
| 可观测性后端 | OTel Collector、Prometheus／等价指标库、日志与告警负责人、保留策略 | 指标仍只是进程内基线，不验收多实例运营 |
| 业务治理 | 数据分级、执行审批矩阵、SLO、负载模型、灰度对象、观察窗口和回滚阈值 | E5.4 不虚构数值，不扩大流量 |
| 依赖供应链 | 从 E3 完整 lock 全新构建、漏洞／许可证审查、容器与运行平台兼容 | 不修改生产 requirements 冒险升级；先形成新候选锁 |

## 5. 分阶段实施计划

### E5.0：生产前置、控制面核对与真实目标库

**目标**：关闭 PG-03，建立后续共享数据库和企业身份的可运行基础，不切生产流量。

**实施切片**：

1. 从 E3 完整 lock 重建干净环境，核对 LangGraph／MCP／A2A SDK、Checkpointer 和数据库驱动版本；形成部署基线。
2. 盘点目标环境 E0／E1 业务表、E3 SDK TaskStore 表和 `datatalk_a2a_operations`，区分已存在、需迁移和仅需保留的 Schema。
3. 将目标库连接以 Secret 引用注入服务端，固定 `tenant + data_source_id + database_connection_id + dialect` 映射；客户端只能传服务端可解析的连接 ID。每份服务端连接配置增加单调递增的 `connection_config_version` 和独立的 `secret_version`，授权策略增加 `permission_policy_version`。主机、库、Schema、方言或 Secret 引用变化必须推进配置版本。Secret 内容变化或凭据轮换必须切换至新 Secret 版本。RBAC／ABAC 或资源授权变化必须推进策略版本。
4. 将配置、Secret 和策略版本写入版本化执行上下文和审批请求。执行前重新读取服务端当前版本：`connection_config_version` 或 `secret_version` 变化后，旧审批和绑定旧版本的不兼容执行上下文失效；授权策略变化同样使旧审批失效。重新生成和授权前不得执行，禁止只更换 Secret 后沿用旧审批或旧连接上下文。
5. **凭据轮换与连接池 drain**：各运行实例在借出连接时按连接身份核对当前服务端配置和 Secret 版本，版本切换与借出必须协调，防止校验后仍借出旧连接。`connection_config_version` 或 `secret_version` 变化后，旧 SQLAlchemy Engine 进入 drain 并立即停止借出连接，已排队但尚未借出连接的请求也不得进入旧池。按当前配置和 Secret 版本创建新 Engine，经连接和权限预检后承接新请求。旧 Engine 上已开始的请求按原 deadline 完成或被真实取消，旧连接归还时直接关闭，drain 结束后销毁旧 Engine，状态不明的连接直接丢弃。drain 必须有界并可审计，禁止连接池长期复用旧凭据。
6. 使用独立 Migration Role 创建测试对象，以独立只读 Runtime Role 运行；验证其非超级用户、非对象所有者、无 `BYPASSRLS`，数据库层拒绝写入和越权。
7. 复用 MetadataService／LiveDB，在隔离验收环境沿用 E3 身份测试路径打通 Direct、MCP HTTP 和 LangGraph→A2A→MCP 三条只读元数据链。E5.0 核验目标库与业务结果，E5.1 用生产候选身份链路复验同一路径。Stdio 只保留开发对照。
8. 对真实 Schema、字段、约束、索引、JOIN、数据分布、方言、执行计划、超时和并发进行对账；保留 `source／observed_at／is_complete／snapshot_id`，未知 `source_updated_at` 返回 null。
9. 核对 Legacy／LangGraph／MCP／A2A Feature Flag、健康检查、TLS、Secret 脱敏和快速回退。

**已有证据的边界**：既有 Neon 合成业务报告可作为查询样例与回归起点，但不能替代本阶段真实角色、企业目标和完整链路证据。

**验收**：

- PG-03 全部证据通过；直接领域调用与 MCP／A2A 结果按稳定投影一致。
- `connection_config_version`、`secret_version` 与 `permission_policy_version` 的变化审计可追踪；分别注入配置、Secret／凭据和授权策略变化后，旧审批及不兼容旧执行上下文均被拒绝，版本和 Secret 引用不泄露凭据。
- 分别以配置版本变化和 Secret 版本变化触发真实轮换，并覆盖并发借用及排队等待。旧 Engine 停止借出连接并进入 drain，已借连接归还即关闭，新 Engine 按当前配置与 Secret 版本建池。drain 后无旧池连接继续服役，旧审批与不兼容上下文仍被拒绝。
- Catalog 角色证据、写操作与跨租户负例、目标库故障和恢复日志真实存在；凭据不出现在报告和日志。
- Neo4j 子集和 SQLite 缓存计数不会冒充 LiveDB 完整统计。
- E0／E1／E3 数据库存量清单和迁移差距报告经 DBA／平台责任人确认。

**停止／回滚**：权限或来源不清即停止；关闭目标库配置及新链路 Flag，保持 Legacy，不删除已有审计或 Checkpoint。轮换失败时不得重新启用旧凭据池承接新请求。

### E5.1：企业 OIDC、Audience 隔离与共享撤销／重放状态

**目标**：关闭 PG-01、PG-02，为执行服务和多副本提供生产身份基础，隔离 A2A 与 MCP 资源服务器令牌。

**实施切片**：

1. 接入企业 Discovery／JWKS，实现有界缓存、超时、key 轮换、未知 `kid` 和失败关闭策略；禁止不可信重定向。A2A 与 MCP 是不同资源服务器，分别配置并固定 Issuer、资源服务器标识和精确 Audience。
2. 由已认证用户上下文签发短有效期受限 A2A 委派 Token，JWT 的 `aud` 精确指向 Metadata QA Agent。MCP Token 的 `aud` 精确指向目标 MCP Server。两个资源服务器各自只接受指向本资源的单一 Audience，拒绝其他 Audience 或包含额外 Audience 的 Token。
3. **禁止原样透传**：Metadata QA Agent 通过受控 Token Exchange／委派链取得具有独立 JTI 的短期 MCP Token，再以该 Token 调用目标 MCP Server。委派凭证和审计链保留用户 `sub`、服务 `act.sub`、`tenant_id`、`task_id`、`run_id`，并以受控引用和摘要关联原始授权上下文。下游 Scope 与资源范围不得超过上游授权范围，Audience 切换为目标 MCP Server。
4. **本地撤销与签发顺序**：Metadata QA Agent 到 MCP 的交换只接受已认证且获准委派的 Metadata QA Agent 调用。每一级交换均核对调用服务授权及上游过期、Task／Run、Audience、Scope 和委派上下文。Token Exchange 在 PostgreSQL 主库的同一事务中按从根到直接父的顺序获取完整上游链的绑定行锁，持锁后重读全链撤销状态并提交子绑定，确认提交后方可交付下游凭证。DataTalk 本地应用撤销时对同一绑定行加锁，并在释放锁前提交撤销。撤销先提交时拒绝签发。签发先提交时，已签发的后代也自本地撤销提交起失效。无法确认状态或事务结果时拒绝签发或交付。
5. **委派 Token 绑定**的不可变字段为 `issuer、jti、tenant_id、task_id、run_id、audience、scope、delegation_context_sha256`。上下文摘要覆盖用户 `sub`、服务 `act.sub`、原始授权上下文、委派链（含适用的上游 `(issuer, jti)`）、资源范围和适用的 `connection_config_version／secret_version／permission_policy_version`。
6. 用共享 PostgreSQL 安全状态替代进程内 RevocationStore；以 `(issuer, jti)` 原子建立唯一 Token 绑定并核对上述全部字段。JTI 绑定**不包含任何单次 MCP 工具请求摘要**，同一合法 Task／Run 可调用多个不同 Tool，也可发起请求摘要不同的多次调用。
7. **MCP 工具调用绑定**独立记录 `task_id、run_id、tool、request_sha256、权限范围摘要、trace_id`，用于每次工具授权、审计和按需幂等；它不得改写 Token 的 JTI 绑定。A2A 操作请求摘要仍保存在操作幂等映射中，不与 MCP 请求摘要混用。
8. **逐次校验全部祖先**：A2A 与 MCP 各自验签、校验本资源服务器 Audience 并重新授权。每次委派 Token 验证及每次 MCP 工具授权均从 PostgreSQL 主库新的读取快照检查自身 `(issuer, jti)`，沿 `(upstream_issuer, upstream_jti)` 逐级检查撤销状态直至可信根。任何祖先被撤销时，撤销一经提交，后续授权即拒绝所有后代，即使 Token 尚未过期或会话已经建立。绑定缺失、链路不完整或成环、存储异常及校验结果无法确认均失败关闭。既有会话、缓存和延迟副本不得替代权威校验。先验证 Tenant／Task／Run／Audience／Scope 和委派上下文，再核对 Tool 和请求范围。跨 Task、跨 Run、跨租户或授权上下文不符均拒绝。生产路径禁用 `DATATALK_MCP_TEST_TOKEN`，共享存储异常时禁止静态令牌和上游 Token 透传。
9. 建立 Secret／Token 脱敏、审计和保留策略；过期过滤与受控清理入口不引入常驻 Worker，若使用平台既有调度须单独审批。
10. 在两个以上独立服务进程验证撤销、重放、轮换、过期、时钟宽限、断连恢复和存储中断。
11. **企业 IdP 撤销同步**：通过经验证的通知、经认证的 Introspection 或受控同步进入 DataTalk 共享安全状态。通知按登记来源验证签名、Issuer、接收方 Audience、租户映射和事件类型，查询仅使用已登记的 IdP 端点及获准身份。按 `(issuer, event_id)` 去重，核对事件格式版本和来源认可的事件版本或游标。乱序时仍应用未处理的有效撤销，重复或旧状态不得解除已确认撤销或跨过未核对的游标缺口。分别记录企业 IdP 外部撤销生效时间、DataTalk 实际接收时间和 PostgreSQL 主库撤销事务提交时间。Introspection 只提供当前状态时另记查询确认时间，未知的 IdP 生效时间保留为未知。只有将撤销写入 PostgreSQL 主库的动作与 DataTalk 本地签发共享事务顺序。IdP 生效与 DataTalk 提交之间存在同步窗口，两个系统没有共同事务。 [RFC 8417 安全事件通知载荷](https://www.rfc-editor.org/rfc/rfc8417.html) · [RFC 7662 Token Introspection](https://www.rfc-editor.org/rfc/rfc7662.html)
12. **同步延迟与失败关闭**：以 IdP 撤销生效至 DataTalk 本地提交的时间差衡量同步延迟。最大允许延迟按企业 IdP SLA 由安全责任人批准，作为 PG-02 放行与运行时判定的配置值。通过已校验的游标、水位和权威对账确认同步范围及新鲜度。同步过期、通知缺失或游标有缺口未补齐、权威状态不可用时，敏感授权及相关委派失败关闭。生产高敏感操作可按批准策略在准入前实时 Introspection 上游 IdP 凭证，并继续校验共享状态新鲜度及本地完整委派链。实时确认失败或无法证明有效时拒绝授权。
13. **授权准入与在途调用线性化边界**：本地撤销以 PostgreSQL 主库事务提交为生效点。派发前必须基于主库的新一致性快照作出准入决定，快照建立时点即准入线性化点。该决定仅在本次派发的限定有效期内可用，禁止无限期缓存。排队、审批恢复、再次派发或准入决定过期时，须从主库重新授权。高敏感操作必须在实际派发前立即从主库作最终授权确认，同时满足适用的实时 Introspection 策略。撤销提交后作出的新授权决定必须拒绝受影响的 Token 及全部后代。撤销提交前已获准且进入派发或执行的在途调用，仍受原最大执行 deadline 约束。对支持取消的操作按 Task／Run 传播取消，复用 E5.2 的真实取消并核对数据库实际停止状态。执行结果无法确认时记为 `unknown`，禁止自动重试。本地授权、撤销与数据库开始或停止执行之间没有全局原子提交，Token 撤销不能原子终止已执行的数据库操作。

**验收**：

- 企业测试租户真实 Token 完成 LangGraph→A2A→受控委派→MCP；A2A 与 MCP 使用不同 JTI 和各自精确 Audience，用户 `sub`、服务 `act.sub`、Tenant、Task、Run 与原始授权上下文可连续审计。
- A2A Token 直接访问 MCP Server、MCP Token 直接访问 Metadata QA Agent 均被拒绝。仅含正确 Audience 的 Token 在对应端正常调用，含额外 Audience 的 Token 被拒绝。签名、算法、Issuer、Scope、Tenant、Task、Run、有效期或委派上下文摘要校验失败时拒绝请求。
- 下游 Scope 扩权、Audience 未切换、A2A Token 原样透传均失败关闭。使用两个独立实例并发撤销与 Token Exchange，复现两种事务提交顺序。撤销先提交时拒绝签发。签发先提交时，撤销提交后已签发的 MCP Token 在原会话或新会话调用工具均被拒绝，即使尚未过期。
- 构造含至少两级下游的真实委派链，分别撤销 MCP Token 自身、中间父 Token 和最上游 Token。最上游撤销后，所有已签发后代在所有实例均拒绝。注入上游绑定缺失及权威存储不可用，确认工具拒绝且未执行。
- 副本 A 撤销后副本 B 后续请求失败；同 JTI 不同 Tenant／Task／Run／Audience／Scope／委派上下文的并发绑定只有一个合法结果，跨 Task、跨 Run、跨租户重放全部拒绝。
- 同一 MCP Token 在同一 Task／Run 下连续调用至少两个不同 MCP Tool、且每次请求摘要不同，均按各自权限成功；这些调用不被计为 Token 重放，越权 Tool 调用仍拒绝。
- 合法同 Task／Run 断连恢复保持操作幂等；Token 不进入 Message、Checkpoint、Artifact、工具参数或日志，MCP 调用绑定不保存原始 Token。
- 实测 IdP 撤销通知重复、乱序和延迟，以及两个实例同时处理同一通知。核对来源验证、去重、事件版本、时间戳与本地提交顺序，确认已撤销状态不会被旧通知或旧查询结果覆盖。中断同步、制造通知缺口和超出批准延迟，验证敏感授权及委派失败关闭。高敏感操作配置实时 Introspection 时，验证查询失败或结果无法确认即拒绝。
- 将 IdP 上游撤销同步到主库后，验证所有已签发后代拒绝新授权。在撤销前将一组请求留在待派发队列，另一组进入远程执行。提交后前者重新授权时全部拒绝，后者按原 deadline 处理，支持取消时验证取消信号传播到执行边界。数据库实际停止及结果无法确认的场景在 E5.2／EX-01 验证。

**停止／回滚**：共享安全状态不可用，或故障切换后无法确认新主库保留已确认的撤销记录时，拒绝远程授权和新委派，关闭 A2A／MCP 新路径。不得通过关闭撤销检查、放宽 Audience 或恢复原样透传恢复可用性。

### E5.2：统一受控 SQL 执行边界

**目标**：完成 EX-01，将所有执行入口收敛到同一应用服务，复用现有治理链。

**实施切片**：

1. **契约先行**：定义版本化 ExecutionRequest／Result。ExecutionRequest 包含服务端身份和逻辑请求 ID、连接 ID、SQL、history／session、原问题、语义版本、内容摘要、幂等键、deadline、服务端绑定的 `connection_config_version／secret_version／permission_policy_version` 和可选的请求访问范围。ExecutionResult 带有同一逻辑请求 ID，统一返回非终态 `pending_approval`，或 E5.4 定义的互斥终态 `success`、`business_error`、`security_denied`、`infrastructure_error`、`cancelled`、`unknown`、`rate_limited`。重试和审批恢复沿用逻辑请求 ID，各 attempt 的 Run 可独立追踪。客户端传入的 `requested_tables／requested_schemas` 及现有生成 Artifact 中的 `allowed_tables／allowed_schemas` 仅作为不可信的请求提示。
2. **服务端权威授权**：服务端根据已验证身份、租户、数据库连接及 RBAC／ABAC 策略计算 `server_allowed_tables／server_allowed_schemas`。客户端、LLM 和 Agent 只能提出访问请求，不能自行声明或扩大授权范围；`effective_scope = requested_scope ∩ server_authorized_scope`，请求范围省略或交集为空均失败关闭，SQL 实际访问对象还必须是 effective scope 的子集。
3. **AST 与 View 全覆盖**：扩展现有 Validator／Scope 检查，覆盖 CTE、递归 CTE、子查询、JOIN、View 和 Schema 限定对象。PostgreSQL View 及其传递依赖的底层对象均须按服务端有效范围与数据库运行角色核对权限，适用于嵌套 View 和间接调用。无法解析依赖或确认权限时拒绝访问。在对象解析、授权、Preflight 与执行中使用相同的受控 `search_path`，禁止调用方改变搜索设置或使用不可信 Schema 替换对象。所有检查复用现有 Validator／方言能力注册表和 SQL 解析器。
4. **包装而非重写**：以 `SQLGenerator.execute_sql` 为现有领域适配起点，保持 Correctness `authorize_execution`、Validator、Scope、Preflight、Limit、历史治理和结果语义；将服务端计算的 effective scope 传给同一 Correctness Gate，逐步把编排／协议代码移出生成器。
5. **UI 收敛**：`app/pages/chat.py` 改调执行应用服务；内部同步入口继续本地调用。保留 Legacy adapter 做同输入对照，任何调用方都不能通过直接传 allowed scope 绕过服务端授权。
6. **目标适配与事务安全**：通过现有 Preflight 接口增加 PostgreSQL 计划检查。使用无写权限的数据库 Runtime Role，按方言启用可验证的事务只读，PostgreSQL 执行事务使用 `SET TRANSACTION READ ONLY`。只读事务不能替代函数白名单，两项检查均须通过。独立设置执行 deadline、`statement_timeout`、`lock_timeout`、事务空闲超时、行数／字节、并发和连接池限制。生产目标不能验证事务只读或运行角色无写权限时失败关闭。
7. **语句、函数与 Catalog 限制**：AST 和驱动层共同限制为单条只读语句，拒绝多语句及隐藏在 CTE／子查询／View 调用中的副作用。通过现有 Validator／方言能力注册表实施版本化函数白名单，`SECURITY DEFINER` 函数默认拒绝。具有写、文件、网络、锁、序列推进或其他副作用的函数一律拒绝。未获准或无法确认实际解析到的函数及间接调用安全时，在 Preflight／执行前拒绝。临时表创建／引用和系统 Catalog 访问默认拒绝。确有只读元数据需求时使用经独立评审的白名单接口。
8. **真实取消与连接清理**：超时、取消和客户端断连必须调用目标驱动的真实取消能力，并核对数据库侧执行已停止；取消后回滚事务，清除租户设置、statement 参数和会话状态，损坏或状态不明的连接直接丢弃，不得带状态归还连接池。配置或 Secret 版本变化后的旧连接按 E5.0 drain 规则在归还时关闭。
9. **审批与恢复**：复用 E0 `business_task／task_run／task_approval／idempotency_record／artifact_ref／audit_event_index`；审批绑定 SQL 摘要、目标、语义版本、用户、有效期、`connection_config_version`、`secret_version` 和 `permission_policy_version`。配置、Secret／凭据或授权变化使旧审批失效，不兼容的旧执行上下文必须重新授权。
10. **可选远程适配**：需要跨进程执行时增加 Execution MCP／query execution service，独立 Audience、Scope 和工具白名单；参数只含连接 ID，不含凭据，不得复用 A2A Token 访问该服务。
11. **故障窗口与 unknown**：对 SQL 已开始但客户端断连、结果未知、执行成功但历史／Checkpoint 提交失败、审批后崩溃和恢复重复触发进行真实故障注入。无法确认数据库是否开始或完成时标记 `unknown`，停止自动重试，保存操作关联并查询原操作／数据库执行记录核对；不得伪造成功、失败或重复执行。

**验收**：

- 现有 `tests/sql/test_generator_governance.py`、`test_live_db.py`、`test_sqlite_execution_security.py` 等执行测试在 Legacy 和新边界下通过；稳定结果投影一致。
- 伪造客户端／LLM／Agent allowed scope、请求范围与服务器范围部分相交及空交集测试通过；最终权限不大于服务端交集，且每次执行可审计配置、Secret／凭据和策略版本。
- CTE、子查询、JOIN、View、Schema 限定对象和多语句负例全部通过。覆盖嵌套 View 底层未授权对象或无法解析的依赖，以及直接或间接调用 `SECURITY DEFINER`、访问不可信 `search_path`、临时表、系统 Catalog、文件、网络和其他副作用函数的负例。批准的 View 和白名单只读接口仅能在有效权限范围内调用。
- 在隔离目标 PostgreSQL 分别验证 Runtime Role 无写权限和事务只读拒绝写入。启用事务只读仍须通过独立的函数白名单负例，包括 `SECURITY DEFINER`、文件、网络、锁、序列推进、未获准或安全性无法确认的函数和间接调用。以获准的只读查询独立验证资源和执行时限。配置、Secret／凭据或策略版本变化后旧审批与不兼容上下文被拒绝。
- 真实长查询验证取消到达数据库；普通连接归还后无遗留事务、租户、超时或 `search_path` 状态，轮换后的旧连接归还即关闭。审批绕过、SQL 替换、语义版本变化、目标切换、跨租户、Prompt／SQL 注入、超时和大结果测试通过。
- 对撤销提交前已开始的真实长查询验证原最大 deadline。支持取消时验证 E5.1 撤销触发的取消到达驱动并核对数据库实际停止。无法确认执行结果时记录 `unknown`，禁止自动重试。
- UI、内部和 MCP 入口均经过同一 Correctness／Validator／Preflight；真实 PostgreSQL 计划／执行、审计、Artifact、历史和 Checkpoint 可对账；unknown 不自动重放，无副作用重复执行。
- UI、内部和 MCP 的执行结果遵循同一 ExecutionResult 状态映射。审批恢复和重试保留逻辑请求 ID，E0 Task／Run 状态兼容既有调用方。
- 未新增第二套 SQL 解析、驱动、EXPLAIN 分析或执行状态机。

**停止／回滚**：关闭 Execution MCP／远程执行，UI 切回 Legacy adapter；保留 unknown 操作核对记录，不以重放“修复”未知状态。

### E5.3：A2A 多实例、共享快照与并发投影恢复

**目标**：关闭 PG-04、PG-05 及 E4.1-HA 补充门禁。

**实施切片**：

1. **Task Lease**：为可执行 Task 增加 `lease_owner`、数据库计算的 `lease_expires_at`、单调 `fencing_token`、心跳和最大执行期限；认领、续租、取消、完成、Artifact 和状态推进均做原子 fencing 校验。
2. **SDK 写路径核验**：核对 A2A SDK 1.4.0 TaskStore 的事务扩展点。只有在状态／Artifact 与 fencing 条件能原子提交时才使用包装器；否则先评审同协议的受控 TaskStore 实现，禁止“Python 先检查、SDK 再无覆盖写”的伪 fencing。
3. **多副本恢复**：至少两个独立进程／容器连接同一 PostgreSQL TaskStore 和共享安全状态，覆盖重复提交、同时接管、SIGKILL、SSE 重连、取消／完成竞争和旧连接恢复。
4. **共享 SnapshotStore**：以 PostgreSQL 实现 E4.1 相同接口和状态机，在事务内发号、导入、active CAS 和审计；保留 `snapshot_id` 内容身份与 generation 排序，不改写 Snapshot JSON 契约。
5. **快照版本、投影 revision 与写入资格**：`capture_generation` 表示快照内容的新旧顺序。每次投影尝试均由共享 PostgreSQL SnapshotStore 在同一数据库事务内原子分配并登记独立的 `projection_revision`，包括 E4.1 允许的同 generation、同 `snapshot_id` 显式重建。数据库在 `(data_source_id, capture_generation)` 范围内保证 revision 唯一，禁止各投影实例使用本地计数器生成 revision。`projection_revision` 标识投影版本空间，`fencing_token` 证明执行者当前的写入资格。三项分别校验。较高 token 不会使旧 generation 变新，revision 分配也不会取得写入或发布资格。
6. **Neo4j Marker 排他锁**：目标服务端为 **Neo4j 5.26.34 LTS**，E5.0 核对部署制品与 Edition，E5.3 使用同版本验证。每个 `data_source_id` 使用有唯一约束且预先创建的 Projection Marker。在显式写事务中先以 Cypher `SET` 写入 Marker 的专用临时属性，再 `REMOVE`。获锁后在同一事务内重读 Marker 的 `capture_generation、projection_revision、fencing_token`，校验写入资格与本次候选身份。节点排他写锁持续至提交或回滚。候选受管节点／关系、完整性校验和 Marker 更新均在该事务内完成，Marker 记录最近成功写入的候选身份与 token，读可见性仍由 PostgreSQL Active 决定。配置非零 `db.lock.acquisition.timeout` 和独立事务时限。超时或回滚时禁止提交候选或推进 Active，恢复时按租约重验。锁实现采用 Cypher 属性写入，无需 `SELECT FOR UPDATE` 或 APOC。 [Neo4j 5.26.34 发布说明](https://neo4j.com/release-notes/database/neo4j-5-26-34/) · [Neo4j 5 并发访问与锁](https://neo4j.com/docs/operations-manual/5/database-internals/concurrent-data-access/) · [Neo4j 5 锁等待配置](https://neo4j.com/docs/operations-manual/5/configuration/configuration-settings/#config_db.lock.acquisition.timeout)
7. **写入者统一 Fencing**：所有修改受管 Snapshot 子图的入口，包括节点／关系新增、修改、逻辑失效、物理删除、Tombstone 和 Marker 写入，都必须经过 Projection Coordination。继续复用 GraphBuilder 的领域投影逻辑。能修改生产受管对象的运行凭据仅供 Projection Coordination 使用，并结合入口白名单和审计控制访问。旧 GraphBuilder 直接入口、管理脚本和人工操作必须通过该边界才能修改受管对象。不支持 Fencing 的写入口只可用独立权限操作非受管区域，或在生产受管数据源上禁用。
8. **PostgreSQL Lease Token／Active CAS**：Neo4j 独立候选 revision 完成并提交完整性回执后，Active CAS 在同一 PostgreSQL 事务内核对候选及其回执、预期的旧 Active 完整绑定、当前 lease owner、未过期 lease 和精确 `fencing_token`。Active 原子绑定 `data_source_id、capture_generation、projection_revision、snapshot_id、content_hash`。新 generation 必须比旧 Active 更新。相同 generation 只有在显式重建且 `snapshot_id` 和 `content_hash` 与旧 Active 一致时，才允许切换到本次独立验证的新 revision。条件失败则回滚，原 Active 继续可读。Active CAS 提交是新 revision 的业务可见时点。Neo4j token 校验不能代替 PostgreSQL CAS，PostgreSQL CAS 也不能追溯撤销已提交的候选写入。
9. **指定竞争窗口**：旧投影者 A 以 token T1 已进入 Neo4j 事务后暂停；新投影者 B 在 PostgreSQL 完成接管并取得 T2（T2＞T1），随后以 T2 执行 Neo4j Marker 检查和投影。A 恢复时必须因 Marker 已为 T2 而整批回滚；若 A 已持有 Neo4j 写锁，则 B 等待并在锁释放后重新读取 token，A 的 PostgreSQL active CAS 仍须因 T1 失效而失败。最终只能由有效 lease 持有者推进或恢复 active。
10. **跨库恢复边界**：PostgreSQL 与 Neo4j **没有全局原子事务，不宣称跨库 exactly-once**。Neo4j 已提交而 PostgreSQL 回执失败时，比较权威 Active 绑定、候选 revision 的完整性回执、Marker 和 lease token。仅当原尝试仍具备发布资格时可核对并补交原回执，恢复者接管或重新构建时分配独立 revision。未发布候选保持不可见。最大 token、最大 revision 或对象数量均不能作为发布证明。
11. **对账**：Task、操作映射、Artifact、Checkpoint、Snapshot、Neo4j Marker、完整性回执和 Tombstone 可按关联 ID 及 generation／revision 核对。无重复领域副作用，最终图谱内容可追溯到权威快照。发现绕过 Coordination 的受管写入须告警、隔离并按权威快照恢复。
12. **Projection Visibility Gate**：PostgreSQL Active 是受管图的业务可见版本。MetadataService、MCP、A2A 和 SQL Agent 复用同一读边界。每次读取从主库选定并在该请求内固定 `data_source_id、capture_generation、projection_revision、snapshot_id、content_hash`，只读取 Neo4j 中与这五项完全匹配且有完整提交回执的投影。节点、关系遍历、聚合和缓存均按数据源、generation 和 revision 隔离。Active CAS 提交前，业务读取始终看不到候选 revision，包含同 generation、同快照的候选。最新 Marker、缓存和调用方指定版本不得替代 Active。两库状态无法核对时返回投影不可用，或在获准时显式返回已验证的旧 Active，并标明旧版状态与快照、generation、revision。
13. **独立版本空间与清理**：在 E5.3 验证容量、索引与性能。受管节点、关系、Tombstone 和完整性回执按 `(data_source_id, capture_generation, projection_revision)` 隔离。同快照重建必须在新 revision 内完成投影和完整性验证，禁止原地改写当前 Active revision。投影完成后数据保持不变，回执恢复只能核对原 revision。候选失败或被旧 `fencing_token` 拒绝时，旧 Active 始终可读。Active 切换后，将旧 revision 纳入安全观察期，确认没有固定旧版的在途读取或回滚依赖，再由 Projection Coordination 按完整版本键清理。
14. **按数据源读屏障**：保留读屏障供确需暂停图读的切换或异常恢复窗口使用。读准入与屏障关闭在 PostgreSQL 按 `data_source_id` 串行判定。屏障下仍须在独立 revision 写入验证，禁止覆盖 Active。同代重建期间继续开放旧 Active 读取，无法保留独立版本时停止该重建。图读不可用窗口从屏障关闭起，直到匹配的候选通过 Active CAS 或原 Active 核对通过后重开。期间仅按既有契约显式返回已验证的旧 Active 或投影不可用。进程退出、Lease 过期或等待超时后，屏障保持关闭直至协调恢复。

**验收**：

- A 正常持租约时 B 不执行；A 过期后 B 接管且 token 增大；A 恢复后的状态、Artifact 和完成回执全部失败关闭。
- 两个副本同时收到同一请求只产生同一 Task 和一次领域效果；崩溃后恢复得到相同 Artifact Schema／SHA-256。
- 多进程发号无重复，旧 generation 晚完成不能覆盖 active；同快照的旧 projection lease 也不能覆盖新投影者，较高 fencing token 同样不能激活旧 generation。
- 逐一测试 GraphBuilder 直接入口、管理脚本、人工操作和其他生产写入口。使用实际运行角色验证绕过 Projection Coordination 的写入被拒绝并留下审计，受管节点、关系、Tombstone 和 Marker 保持原状。复验同一操作经有效 Fencing 正常写入，以及非受管写入身份仅可修改其获授权的非受管对象。
- 使用真实进程／事务屏障复现“A 已进入 Neo4j 事务后暂停 → B 接管并取得更大 token → A 恢复提交”的窗口，覆盖 A 在 Marker 锁前、锁后暂停两种顺序。旧写整批拒绝或其 PostgreSQL 回执失败。核对 Marker 与其候选回执、Active 与实际可见 revision 各自一致，最终权威快照由有效投影者推进或恢复。
- 在目标 Neo4j 5.26.34 LTS 使用独立会话和真实并发写事务，证明同一 Marker 的写者串行。等待者获锁后读到持锁者刚提交的 `fencing_token`，持锁者回滚时只读到最后一次已提交值。复验锁等待超时、事务回滚、锁释放和下一事务恢复，失败事务无部分图写入或 Active 推进。
- 在真实 Neo4j 候选提交后、PostgreSQL Active CAS 前强制终止投影进程。以 MetadataService 和 MCP 查询验证只返回已验证的旧版或明确不可用，通过 A2A 和 SQL Agent 验证同一边界。恢复后，只有在 Active CAS 提交后取得新 Active 的读取才可见新版，已固定旧版的在途读取继续读取旧版。注入新版投影失败并验证旧版继续可读。复现旧投影者提交失败和 Neo4j 已提交但旧投影者 Active CAS 失败，验证两者都不能污染当前可见版本。
- **同 generation 真实故障测试**：以 `capture_generation=102、projection_revision=1` 为 Active，为同一个 `snapshot_id` 创建 `projection_revision=2`。在 revision 2 提交 Neo4j 后、Active CAS 前强制终止进程。通过 MetadataService 验证始终只读 revision 1，并经 MCP、A2A、SQL Agent 对照。使用仍有效的投影资格核对 revision 2 的完整性并完成 CAS，验证只有提交后才可读 revision 2。另行注入 revision 2 验证失败、旧 `fencing_token` 写入或发布被拒绝，确认 revision 1 始终可读。让两个同代重建者以同一个预期旧 Active 并发竞争，验证各用独立 revision，只有持有有效 Lease／Fencing 且通过 CAS 的投影者可切换 Active。
- 验证新版本激活后的安全观察期仍保留旧版，期满后按版本清理且不影响在途读取或回滚。若选用读屏障，实测受影响数据源的不可用窗口、进程崩溃后屏障持续、已验证旧快照返回和其他数据源持续可读，并分别验证成功激活及恢复旧 Active 后重开。
- Neo4j 提交后、PostgreSQL 回执前 SIGKILL 可从权威快照对账恢复；Neo4j 提交成功但 CAS 失败以及反向不可用场景均无不完整 active，不宣称两库全局原子提交。
- E4.1 原 52 项测试及真实 Neo4j 场景全部保留，新增 PostgreSQL／多进程测试不能用 mock 替代。

**停止／回滚**：禁止多副本流量并切回单副本／Legacy，停止新采集和投影认领，保留 PostgreSQL 权威记录。回滚中的受管读取仍受 Visibility Gate 约束。确需定向重建时，仅可经 Projection Coordination 按已核对的 Active 快照写入独立 revision，继续禁用不支持 Fencing 的受管写入口，禁止全图清理。

### E5.4：生产性能、可观测性、灰度与运营

**目标**：关闭 PG-06 和 OPS-01，完成生产放行与回滚演练。

**实施切片**：

1. 由业务先批准请求配比、数据规模、并发、持续时间、峰值、P50／P95／P99、错误率、吞吐和恢复 SLO；不在本规划中虚构阈值。
2. 在生产等价拓扑分别测 Direct、LangGraph 本地、A2A＋MCP、受控执行；冷／暖启动、MCP initialize／会话复用、长任务、取消和恢复分开统计。
3. 保留 E4.1 指标名和低基数标签，将进程内注册表接入 OTel／Prometheus 导出；由后端完成多实例聚合，记录实例资源属性但不把 tenant／task／SQL 等放入标签。
4. 贯通 W3C Traceparent、LangGraph thread／run、A2A task、MCP tool 和执行审计。**自动埋点默认不采集** Authorization／Token、原始 Prompt、完整 SQL、数据库连接串、查询结果样本和敏感字段值；HTTP header 采集默认关闭，URL 去除用户信息／敏感查询参数，LLM 内容、SQLAlchemy statement 和结果行属性不得自动开启。Span 与日志采用字段白名单，只保留安全关联 ID、固定操作名、状态及经安全批准的摘要。
5. 增加 Span 和日志脱敏自动化测试：为上述六类敏感数据分别注入唯一 canary，覆盖正常调用、嵌套 Span、异常、超时、重试和导出器序列化，断言原始值及其常见编码形式不进入 Span 属性／事件、日志、异常附件或导出 Payload；发现未知属性时失败关闭而非仅记录告警。
6. 建立 liveness／readiness 分离、限流、熔断、连接池与 DB 锁监控、告警和运行手册；readiness 检查共享安全状态／TaskStore，liveness 避免因下游短暂故障形成重启风暴。
7. 建立 Legacy 与新执行边界的业务结果对照及正确性指标。对照使用批准样本和同一稳定业务投影，不把运行期时间戳等无关字段差异计为业务不一致；实际执行对照仍只读且不重复产生副作用。所有执行入口使用同一逻辑请求 ID 和状态映射：`pending_approval` 是非终态，`success、business_error、security_denied、infrastructure_error、cancelled、unknown、rate_limited` 是互斥终态；重试 attempt 不得新建逻辑请求或重复计数。
8. 按“内部用户／单租户 → 批准的小比例 → 扩大 → 全量”灰度，每档有观察窗口、业务结果对账和停止条件；Legacy 只在正式批准后逐步退出。
9. 执行单副本故障、滚动升级、PostgreSQL／Neo4j／IdP 短暂不可用、备份恢复和回滚演练。

**业务正确性指标与分类**：

| 指标 | 计划指标与口径 |
| --- | --- |
| Legacy／新边界业务结果对照 | `datatalk_legacy_business_comparison_total{operation,result="match\|mismatch"}`，按逻辑请求比较 SQL、Artifacts、错误分类及批准的实际只读结果投影 |
| SQL 执行终态与成功率 | `datatalk_execution_outcomes_total{operation="sql",result="success\|business_error\|security_denied\|infrastructure_error\|cancelled\|unknown\|rate_limited"}`，每个逻辑请求最多记录一个终态。最终成功率＝同一统计窗口内的 `success` 逻辑请求数／七类终态逻辑请求总数 |
| 待审批状态 | `datatalk_execution_pending_approval{operation="sql"}` 为当前待审批逻辑请求数的 Gauge。逻辑请求处于 `pending_approval` 时暂不进入最终成功率分母 |
| Schema 不匹配率 | `datatalk_sql_schema_mismatch_total`／同期七类终态逻辑执行请求总数；另保留分子、分母原始计数 |
| 权限拒绝率 | `datatalk_sql_permission_denied_total`／同期七类终态逻辑执行请求总数；认证、租户、ABAC／RBAC、Scope 和 AST 越权均归入安全拒绝 |
| Artifact 完整性失败率 | `datatalk_artifact_validations_total{result="success\|integrity_failure"}` 中 integrity_failure／全部 Artifact 校验；Schema、SHA-256、Task／Run 或版本不一致均计入 |
| 降级次数 | `datatalk_degrades_total{operation,kind}`；`kind` 仅取固定批准的 Legacy／本地回退等原因，不记录用户输入 |

**状态与错误分类**

- 执行成功并取得可确认结果记为 `success`。语法、语义、业务约束和 Schema 不匹配归为 `business_error`。认证、授权、跨租户、范围拒绝和审批驳回归为 `security_denied`，不得作为可重试基础设施故障处理。数据库、Neo4j、IdP 或共享存储不可用、连接池耗尽及执行结论可确认的基础设施超时归为 `infrastructure_error`。
- 用户或系统取消且确认执行结果为取消时记为 `cancelled`。限流器拒绝且逻辑请求就此结束时记为 `rate_limited`。已提交或可能已提交到数据库的执行若无法确认是否开始、停止或完成，记为 `unknown`，禁止自动重试。后续对账关联原逻辑请求的审计，不重复记录或改记指标终态。
- `pending_approval` 表示等待审批。批准后沿用原逻辑请求继续执行，等最终结果确定才计入终态。驳回、取消或故障导致请求结束时按对应终态计数。
- 多入口和多实例以服务端逻辑请求 ID 及现有幂等与审计记录核对唯一终态。单次 attempt 的重试、审批恢复和对账不增加逻辑请求数。成功率按终态记录时间归入统计窗口，监控后端计算同窗分子和分母，逻辑请求 ID 只用于关联与去重。本规划不预设阈值。
- **比率与零分母**：每项比率同时输出 `numerator`、`denominator`、统计窗口起止和比率值。窗口数据完整且 `denominator = 0` 时标为无样本（执行成功率为无符合口径的终态请求），比率返回 `null`，界面显示 N/A。数据采集缺失或窗口不完整时标为指标缺失，未知计数和比率返回 `null`，不得补零。数据完整、分母大于零而分子为零时，才报告真实的 0%。零分母禁止显示 0% 或 100%。

**验收**：

- 原始样本、统计方法、拓扑、配置和依赖锁可复现；达到已批准 SLO，不能用关闭授权、Checkpoint、摘要或资源限制美化结果。
- PG-01～PG-06、EX-01、E4.1-HA、OPS-01 均有真实证据；无未解决高危安全或一致性问题。
- 指标后端能聚合两个以上实例，`datatalk_active_tasks` 不被解释为全局 backlog；敏感标签扫描通过。
- 六类敏感 canary 的 Span／日志自动化测试全部通过，覆盖异常与导出 Payload；原始 Prompt、完整 SQL、连接串、Token、结果样本和敏感字段值均无泄露。
- 分别注入七类终态和 `pending_approval`，验证分类与计数。待审批及批准后仍在运行的请求均不提前进入分母，实际终态只记一次。多实例重试与重复结果上报不增加逻辑请求数，`unknown` 不触发自动重试。Schema 不匹配、权限拒绝、Artifact 完整性失败和降级均能由实际测试观察，比率的分子和分母可复核。
- 对所有比率核对分子、分母和统计窗口。分别以窗口数据完整但无样本、预期指标缺失、分母大于零且分子为零进行验收，仪表盘与导出须区分 N/A 无样本、N/A 指标缺失和真实 0%。
- Legacy／新链路业务投影一致；对照 mismatch 或 Artifact 完整性失败会停止扩量。真实回滚演练成功，回滚后任务、执行和快照可对账。

**停止／回滚**：任一 SLO、安全或一致性门禁失败即停止扩量，按租户／Flag 回退；已提交权威业务状态不删除，通过前向核对处理回滚期间的新写入。

## 6. 数据库迁移规划

### 6.1 迁移原则

1. 使用 `migrations/e5/` 下的版本化迁移和迁移记录；目前目录尚未创建，不能宣称已有 E5 DDL。
2. 仅 Migration Role 执行 DDL／setup；App、Checkpoint、A2A、Security 和 Snapshot Runtime Role 分离且最小授权。生产 A2A OperationStore 使用 `create_table=False`。
3. 采用 expand → 数据迁移／双读核对 → 切换 → 观察 → 单独 contract 的顺序；回滚观察期内不删除旧列、旧表和审计。
4. Checkpointer 4 表继续由组件迁移；A2A SDK 内部表按锁定 SDK 能力初始化／升级。不得手改内部表或把其 JSON 当成第二份业务状态。
5. 所有迁移先在独立 Schema 做空库、存量副本和回滚预演，记录 PostgreSQL 版本、前后 Schema、约束、行数、Hash 和角色属性。

### 6.2 分阶段 Schema 变更

| 阶段 | 计划对象 | 关键约束与说明 |
| --- | --- | --- |
| E5.0 | 部署／核对 E0 11 张业务表、E1 审批消费列、E3 操作映射和 SDK TaskStore | 以实库 inventory 为准，不重复建表；列出存量差距，不伪造已迁移 |
| E5.0 | `database_connection_config`（采用 PostgreSQL 控制面时；本地文件配置使用等价版本化 envelope） | 持久化 `connection_config_version、secret_version、permission_policy_version、secret_ref` 和变更审计。配置版本单调递增，Secret 版本引用当前获准版本。客户端不能覆盖服务端版本，禁止保存明文密码。配置或 Secret 版本变化触发旧 Engine drain |
| E5.0 | `task_run.execution_context`、`task_approval.connection_binding` | 增量保存受管执行和审批的连接身份及三项版本。既有记录可保留空值，受管入口拒绝未绑定的数据。审批批准、消费和执行派发核对服务端当前版本 |
| E5.1 | `security_token_binding` | 以 `(issuer, jti)` 唯一绑定。保存 tenant／task／run、对应 JWT `aud` 的单值 `audience`、规范化 scope、`delegation_context_sha256`、`expires_at`。非根 Token 用不可变的 `(upstream_issuer, upstream_jti)` 复合引用父绑定，可信根的两列均为空。后代授权逐次读取完整父链。保留过期索引，禁止保存原 Token 或单次 MCP 请求摘要 |
| E5.1 | `security_token_revocation` 及共享安全状态中的 IdP 同步记录 | 撤销按被撤销 Token 的 `(issuer, jti)` 生效，与本地签发共享绑定行锁及提交顺序。验证后的 IdP 事件按来源 `(issuer, event_id)` 唯一处理，保存事件格式版本和来源版本或游标。分别保留 IdP 外部撤销生效时间、DataTalk 实际接收时间和主库撤销提交时间及其审计关联。查询确认时间单独记录，未知的 IdP 生效时间留空。按受信来源及租户保存已核验游标、水位和新鲜度，事件去重、撤销写入和同步进度在同一本地事务核对。来源事件身份与被撤销 Token 身份分别记录。禁止保存原 Token |
| E5.1 | 现有审计索引 `audit_event_index.metadata` | 独立记录 MCP 调用绑定的 Task、Run、Tool、请求摘要、权限范围摘要及 Trace。关联最终准入、撤销提交、同步异常和在途取消结果，沿用现有审计字段或 metadata |
| E5.2 | 复用 E0 任务、审批、幂等、Artifact 和审计表及 E5.0 版本绑定 | 执行结果由 E5.2 契约定义，逻辑请求与终态去重复用 E0 幂等及审计关联。已有 Task／Run 的 `pending_approval` 映射到 `waiting_for_input` 和审批 `pending`，`cancelled` 映射到 `canceled`。独立错误分类保留在执行结果与审计中，无需新增平行 execution task 表 |
| E5.3 | `a2a_task_lease`、`metadata_projection_lease`；PostgreSQL 版 capture generations、allocations、snapshots、投影 revision 记录、`metadata_active_snapshots`、snapshot audit | Task／data_source 唯一租约，fencing token 单调。快照仍按 `(data_source_id, capture_generation)` 唯一。共享 PostgreSQL SnapshotStore 原子分配并登记 revision，投影尝试受 `UNIQUE (data_source_id, capture_generation, projection_revision)` 约束，并绑定对应快照、分配时的 Lease／Fencing 和预期旧 Active。每个数据源的 Active 原子保存 `data_source_id、capture_generation、projection_revision、snapshot_id、content_hash`，引用已验证的投影尝试并与快照身份、Hash 一致。CAS 比较旧 Active 的完整绑定与当前 Lease Token，并审计切换和退役 revision。读屏障仍可按数据源持久化，不改变 revision 隔离 |
| E5.3 | Neo4j Projection Marker、每 revision 完整性回执和版本化投影属性 | Marker 按 `data_source_id` 唯一并作为排他锁节点，维护最近写入的 `capture_generation、projection_revision、fencing_token`，保留原有 snapshot_id、schema_version、Hash 与 coordination version。投影节点、关系、Tombstone 和回执按 `(data_source_id, capture_generation, projection_revision)` 隔离，回执记录 snapshot_id、schema_version、content_hash 及写入的 fencing_token，与该 revision 的受管写入同事务提交。业务可见性以 PostgreSQL Active 的完整绑定为准 |
| E5.4 | 无新的业务权威状态表 | 监控后端保存指标／Trace。执行结果标签固定为七类终态，`pending_approval` 使用独立 Gauge。全部比率的查询和导出包含分子、分母、统计窗口及数据状态。业务正确性指标沿用低基数标签，只增加经评审的 retention／审计索引 |

E5.1 安全表是否启用 RLS 由服务身份模型决定。访问由专用 Security Runtime Role、数据库约束和租户归属检查共同限制，Agent 只能使用本租户的 JTI／Task 绑定恢复。Token Exchange 和 MCP 调用均通过 `(upstream_issuer, upstream_jti)` 核对完整祖先链、原始授权上下文以及适用的 IdP 同步状态。IdP 撤销同步更新撤销与同步记录，保持 Token Binding 和单次 MCP 调用绑定各自独立。

### 6.3 SQLite SnapshotStore → PostgreSQL 数据迁移

1. 暂停新采集和投影认领，记录切换起点；只读 SQL 主链路可继续，不引入后台 Worker。
2. 对 SQLite 执行完整性／外键检查，备份文件并记录 SHA-256；导出每个 data source 的 allocations、snapshots、active 和 audit。
3. Migration Role 创建 PostgreSQL Schema 与角色；按 data source、generation 顺序导入，保留 snapshot_id、generation、canonical payload、content_hash、状态和时间。
4. 核对源／目标行数、唯一键、最大已分配 generation、active generation、每个 payload Hash 和审计序列；不完整或 late_superseded 状态不得被改成 active。
5. 进行 PostgreSQL 影子读和接口对照，按完整 Active 绑定核对 Neo4j 的 snapshot／generation／revision／Hash。旧投影缺少 revision 或无法对账时，仅针对该数据源从导入的权威快照经 Projection Coordination 生成独立初始 revision 并验证，保留旧路径供对照与回退。
6. 对账通过后在受控窗口切换唯一写方，确认初始 Active CAS 已绑定可核验的 revision，再开放经过 Visibility Gate 的受管读取。SQLite／PostgreSQL 不得无协调双写 Active。
7. 切换后若回滚，保留 PostgreSQL 为受管图的 Active 权威并停止新投影。需要使用 SQLite 时仅恢复只读对照，有新 generation 时先前向补齐对照数据。受管业务读取仍须遵守 Visibility Gate，无法继续遵守时关闭该读取入口，禁止用旧备份覆盖新状态。

### 6.4 数据生命周期

Token 撤销和父绑定至少保留至自身及全部后代有效期、时钟宽限和审计窗口之后。父 Token 自身过期时，若仍有需校验的后代则保留其链路和撤销记录。IdP 去重与同步记录覆盖来源允许的重放、对账和安全审计窗口。幂等记录覆盖最大重试、崩溃恢复、A2A 延迟查询和对账窗口。unknown 执行、活动租约、待恢复审批和未核对投影必须阻止相关清理。旧 projection_revision 仅在新 Active 提交、安全观察期结束且无在途读取或回滚依赖后按完整版本键清理。具体天数由合规与恢复目标批准。

## 7. 实施顺序、测试与交付门禁

### 7.1 依赖顺序

```text
E5.0 控制面 inventory／迁移预演／PG-03
   ├──────────────► E5.1 企业 OIDC → Audience 隔离／受控委派 → 共享撤销／重放（PG-01／02）
   │                                      │
   │                                      ├─► E5.2 受控执行（EX-01）
   │                                      │
   │                                      └─► E5.3 Lease／Fencing／多副本
   │                                                        ＋共享快照／投影 HA
   ▼                                                                        │
目标库、Neo4j 与部署环境准备                                                ▼
                                             E5.4 真实拓扑性能／多实例指标／灰度
```

默认串行业务验收。只有不修改同一契约的基础设施准备可并行；E5.3 与 E5.2 若并行开发，合并前必须完成身份、取消、幂等和副作用联合测试。

### 7.2 每个子阶段的统一交付

1. 实际代码和新增／修改文件清单，明确复用的现有类与函数。
2. 版本化契约／DDL、迁移和回滚记录；全新 lock 环境安装与依赖检查。
3. 单元、契约、集成、安全、真实故障和业务对照测试；所有数字来自实际运行。
4. Legacy／新路径对照、全量回归、Ruff、性能、Span／日志脱敏及业务指标分类报告。
5. Feature Flag 默认关闭证明、回滚演练和阶段验收报告。
6. 小步提交与阶段停止：未验收不得连续推进下一子阶段。

### 7.3 生产放行矩阵

| 门禁 | 责任阶段 | 放行证据摘要 |
| --- | --- | --- |
| PG-01 企业 OIDC | E5.1 | 企业 IdP、轮换、A2A／MCP 精确 Audience、受控 Token Exchange、Scope 收缩和完整委派审计 |
| PG-02 共享撤销／重放 | E5.1 | 原子 Token 绑定、完整祖先链、双实例本地撤销与签发顺序、本地提交后已签发后代和新授权拒绝。验证派发前准入有效期和高敏感最终确认、IdP 来源、撤销生效／实际接收／本地提交时间分别记录、事件去重／乱序／延迟／中断、双实例处理、已批准同步延迟与失败关闭、按策略实时 Introspection、在途 deadline 与取消边界。保留双向 Audience、过期、多 Tool 和跨 Task／Run／租户重放验证 |
| PG-03 真实目标库 | E5.0 | 真实全链路、来源、只读角色、配置／Secret／策略版本失效、新 Engine 建池、旧 Engine drain 与并发轮换结果对账 |
| EX-01 受控执行 | E5.2 | 服务端权威 Scope、View 底层权限、固定 search_path、无写权限角色、事务只读与独立函数白名单、SECURITY DEFINER 默认拒绝、临时表／Catalog／文件／网络／锁／序列推进限制、独立资源和时限、真实取消及撤销后在途数据库停止核对、审批版本、统一执行结果契约及 unknown 对账 |
| PG-04 Task Lease／Fencing | E5.3 | 数据库时间、接管、stale writer 和 Artifact 原子保护 |
| PG-05 A2A 多副本恢复 | E5.3 | 两副本竞争、SIGKILL、SSE、取消和唯一领域效果 |
| E4.1-HA 快照／投影 HA | E5.3 | 共享 PostgreSQL SnapshotStore 原子分配 revision、同数据源同 generation 的 revision 唯一约束、统一 Coordination 与绕过拒绝、Neo4j 5.26.34 LTS Marker 排他锁及三字段、独立 revision 验证、PostgreSQL 完整 Active／Lease CAS。真实验证候选提交后进程终止、同 generation 双重建竞争、旧写者和新 revision 失败时旧版仍可见、CAS 后切换及旧 revision 安全清理 |
| PG-06 生产性能 | E5.4 | 批准负载下的原始 P50／P95／P99、错误、资源与恢复 |
| OPS-01 运营就绪 | E5.4 | 多实例指标、七类终态、待审批排除、逻辑请求去重、unknown 禁止自动重试、比率分子与分母及统计窗口、零分母／指标缺失／真实 0% 区分、Trace／日志脱敏、业务正确性指标、告警、手册、灾备和真实回滚 |

**任何一项缺失都不得由其他测试通过抵消；六项原 PG 门禁通过也不能替代 EX-01、E4.1-HA 和 OPS-01。**

## 8. 评审前需确认的非代码输入

1. 企业 IdP 与目标业务 PostgreSQL 的测试环境、责任人和可用窗口。核对精确 Audience、受控 Token Exchange、短期下游 Token、可验证的撤销来源和适用的 Introspection。最大撤销同步延迟须依企业 IdP SLA 由安全责任人批准。
2. 控制面 PostgreSQL、目标 Neo4j 5.26.34 LTS 和部署平台的制品、拓扑、备份及多副本真实测试权限。
3. SQL 执行审批矩阵、数据分级、允许的目标库和默认资源预算。
4. 生产 SLO、代表性负载、灰度对象、观察窗口、回滚阈值和数据保留要求。
5. E5.3 若 SDK 写路径不能提供原子 fencing 扩展点，需要单独评审 TaskStore 适配决策，不得在实现中临时绕过。

以上输入不妨碍评审模块边界和迁移方案，但会阻断对应真实验收，不应以本地夹具代替。

**E5.0 已按冻结基线启动。实施证据与待验收项见 [E5.0 启动记录](e5-0-kickoff-2026-12-03.md)。**
