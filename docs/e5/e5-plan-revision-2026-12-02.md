# DataTalk E5 生产治理规划七项补充修改说明

日期：2026-12-02  
对应文档：`docs/e5/e5-implementation-plan.md`  
修订性质：在已通过评审的 E5 规划上做最小范围补充，不重新设计 E5.0～E5.4。

## 1. 修订范围

本次仅修订 E5 规划文档并新增本说明，未修改生产业务代码，未启动 E5.0，未改变 E5.0 → E5.1 → E5.2 → E5.3 → E5.4 的实施顺序，也未引入 Kafka、Outbox、Inbox、Topic、DLQ、Worker 或自主 Query Execution Agent。

## 2. 逐项修改

### P0-1：E5.1 Token 委派绑定粒度

**修改位置**：3.1 控制面与数据面、E5.1 实施与验收、6.2 分阶段 Schema 变更、7.3 PG-02 放行门禁。

**核心决策**：

- 委派 Token 以 `(issuer, jti)` 为唯一身份，绑定 `tenant_id、task_id、run_id、audience、scope、delegation_context_sha256`。
- MCP 工具调用独立绑定 `task_id、run_id、tool、request_sha256、权限范围摘要、trace_id`，用于单次授权、审计和按需幂等。
- JTI 绑定不保存单次 MCP 请求摘要；同一合法 Token 在同一 Task／Run 内可调用多个 Tool，各次请求摘要不同不构成 Token 重放。
- 跨 Task、跨 Run、跨租户以及 Audience、Scope 或委派上下文变化均拒绝。
- A2A 操作幂等摘要、Token 绑定和 MCP 调用绑定分别表达，不相互覆盖。

**同步修改**：`security_token_binding` 不再规划保存单次 MCP 请求摘要；MCP 调用绑定进入独立审计记录。验收新增“同一 Token 连续调用至少两个不同 Tool 且摘要不同均成功”的正例，以及跨 Task／Run／租户和越权 Tool 的负例。

### P0-2：E5.2 SQL 权限范围的权威来源

**修改位置**：3.1 架构图、E5.2 实施与验收、7.3 EX-01 放行门禁。

**核心决策**：

- 服务端根据已验证身份、租户、数据库连接及 RBAC／ABAC 策略计算权威授权范围。
- 客户端、LLM、Agent 提交的 `allowed_tables／allowed_schemas` 或 `requested_tables／requested_schemas` 均只是不可信请求提示。
- 最终有效范围为 `requested_scope ∩ server_authorized_scope`；请求范围省略或交集为空时失败关闭，SQL 实际对象必须属于有效范围。
- 在现有 Validator／Scope 能力上覆盖 CTE、递归 CTE、子查询、JOIN、View 和 Schema 限定对象；View 同时作为授权对象并按策略核对底层对象。
- 数据库只读 Runtime Role 与事务级只读共同构成最终防线，不另造第二套 SQL 解析器。

**同步修改**：验收增加伪造 allowed scope、部分相交、空交集及各类 AST 隐蔽访问测试；所有 UI、内部和可选 MCP 入口继续复用同一 Correctness／Validator／Preflight 治理链。

### P0-3：E5.3 跨 PostgreSQL／Neo4j Fencing

**修改位置**：E5.3 实施与验收、6.2 Schema 变更、7.3 E4.1-HA 放行门禁。

**核心决策**：

- `capture_generation` 只表示快照内容的新旧顺序，`fencing_token` 只表示投影执行者的写入资格；每次投影必须同时通过两类检查。
- Neo4j Projection Marker 在同一写事务内锁定、重读、比较并推进 fencing token；受管节点／关系、Marker 和提交前校验均处于该事务。
- PostgreSQL active 更新同时校验 candidate generation、lease owner、lease 有效期和精确 fencing token，以条件更新完成 Lease Token CAS。
- 明确处理“A 持 T1 进入 Neo4j 事务后暂停，B 接管取得 T2，A 恢复”的竞争窗口，并覆盖 A 在 Marker 锁前、锁后暂停两种时序。
- 若旧 Neo4j 写入因锁顺序已经提交，其 PostgreSQL active CAS 仍必须失败；随后以权威 active 快照、Hash、Marker 和 lease 对账恢复。
- PostgreSQL 与 Neo4j 不具有全局原子事务，不宣称跨库 exactly-once，不以 token 最大或对象数量较多作为完成证明。

**同步修改**：真实验收要求使用进程／事务屏障复现暂停、接管和恢复窗口；Neo4j 提交后、PostgreSQL 回执前崩溃及反向不可用均须证明可恢复且不产生不完整 active。

### P1-1：E5.0 数据库连接配置版本

**修改位置**：E5.0 实施与验收、E5.1 委派上下文、E5.2 审批、6.2 Schema 变更、7.3 PG-03／EX-01。

**核心决策**：

- 连接配置增加单调递增的 `connection_config_version`，授权策略增加独立的 `permission_policy_version`。
- 主机、库、Schema、方言、Secret／凭据变化推进配置版本；RBAC／ABAC 或资源授权变化推进策略版本。
- 执行前重新读取服务端当前版本；配置、凭据或授权变化后旧审批失效，不兼容的旧执行上下文必须重新生成和授权。
- 两个版本进入执行上下文、审批记录和适用的委派上下文摘要，客户端不能指定旧版本覆盖服务端当前值。

**同步修改**：采用 PostgreSQL 控制面时规划版本化 `database_connection_config`；本地文件配置使用等价版本化 envelope。两种形态均不保存或泄露明文密码。

### P1-2：E5.2 数据库执行安全

**修改位置**：3.1 架构图、E5.2 实施与验收、7.3 EX-01。

**补充内容**：

- 按方言启用事务级只读，并设置 statement、lock、事务空闲、行数／字节、并发和连接池限制；无法验证事务只读时失败关闭。
- AST 与驱动层共同限制单条只读语句，拒绝多语句；在现有 Validator／方言能力注册表上实施版本化函数白名单。
- 超时、取消和客户端断连调用目标驱动的真实取消能力，并核对数据库侧停止状态。
- 取消后回滚事务并清理会话状态；损坏或状态不明的连接直接丢弃，不带租户、超时或 statement 状态归还连接池。
- 结果无法确认时标记 `unknown`，禁止自动重试；保存操作关联并查询原操作／数据库执行记录，不伪造成功或失败。

### P1-3：E5.4 Trace 脱敏

**修改位置**：E5.4 实施与验收、7.2 统一交付、7.3 OPS-01。

**补充内容**：

- 自动埋点默认禁止采集 Authorization／Token、原始 Prompt、完整 SQL、数据库连接串、查询结果样本和敏感字段值。
- HTTP header 默认不采集，URL 去除用户信息和敏感查询参数；不得自动开启 LLM 内容、SQLAlchemy statement 或结果行属性。
- Span 和日志使用字段白名单，仅保留安全关联 ID、固定操作名、状态及经批准的摘要。
- 为六类敏感数据分别注入唯一 canary，自动化覆盖正常调用、嵌套 Span、异常、超时、重试和导出器序列化；检查原始值及常见编码形式不进入 Span、日志、异常附件或导出 Payload。
- 发现未知属性时失败关闭，而非仅记录告警。

### P1-4：E5.4 业务正确性指标

**修改位置**：E5.4 实施、指标表、错误分类、验收与灰度停止条件、7.2 统一交付、7.3 OPS-01。

**补充指标**：

- `datatalk_legacy_business_comparison_total`：Legacy 与新边界的稳定业务投影对照。
- `datatalk_execution_outcomes_total`：SQL 执行成功、业务错误、安全拒绝和基础设施错误。
- `datatalk_sql_schema_mismatch_total`：Schema 不匹配计数。
- `datatalk_sql_permission_denied_total`：权限与安全范围拒绝计数。
- `datatalk_artifact_validations_total`：Artifact 校验成功与完整性失败。
- `datatalk_degrades_total`：按固定低基数原因记录降级次数。

成功率及各类比率均明确分子、分母和逻辑请求口径，重试 attempt 不重复计为独立逻辑请求。错误统一分为业务错误、安全拒绝和基础设施错误；安全拒绝不得作为可重试基础设施故障。业务对照 mismatch 或 Artifact 完整性失败必须停止扩量。本规划不预设未获批准的指标阈值。

## 3. 全文一致性核对

- **架构图**：已同步服务端授权交集、AST Scope、配置／策略版本、事务只读、函数白名单、真实取消，以及 Token／MCP 调用两层绑定。
- **数据库迁移**：已同步版本化连接配置、Token 绑定字段、MCP 审计记录、审批版本字段、Neo4j Marker fencing 和 PostgreSQL active CAS；未新增平行 execution task 权威表。
- **阶段依赖**：E5.0～E5.4 顺序及原依赖图保持不变，仅补充各阶段验收证据。
- **生产门禁**：PG-01～PG-06、EX-01、E4.1-HA、OPS-01 已覆盖本次补充；任何单项门禁不得由其他测试抵消。
- **实现边界**：新增模块仍明确标注为规划中的逻辑模块，未描述为已经实现；未新增 SLO 数值、性能结果或生产环境配置。
- **复用约束**：继续复用现有 SQLGenerator、MetadataService、Neo4j Repository、GraphBuilder、Validator、Correctness、Preflight、RAG 和数据库连接能力。

## 4. 验证边界与停止条件

本轮是规划文档修订与全文一致性检查，没有修改业务代码，也没有重新运行业务测试、真实数据库测试或全量回归，因此不产生新的测试通过数或性能结论。

本次修订完成后停止，等待验收；不自动启动 E5.0。
